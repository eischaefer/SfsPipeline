#!/usr/bin/env python3
# Query the PDS Geosciences Node ODE REST API for Lunar Reconnaissance Orbiter (LRO)
# Narrow Angle Camera (NAC) images over a geographic bounding box or DEM extent.
#
# Emits clean product ID lists (for prepare_lro_nac.py, fetch_lro_nac.sh, or paired
# camera lists) and direct .IMG download URLs (for download_all.sh).
#
# Integration in the SfS Workflow:
#   1. Query candidate images intersecting a site or reference DEM:
#        query_lro.py --dem ref_dem.tif --margin-km 1.0 \
#          --min-incidence 70 --max-incidence 90 \
#          --max-resolution 1.5 \
#          --output-urls lists/urls.txt \
#          --output-products lists/products.txt
#   2. Download raw EDR images (.IMG) in bulk:
#        download_all.sh lists/urls.txt
#   3. Process / calibrate via prepare_lro_nac.py (or batch_prepare_lro.sh).
#
# Arguments and Options:
#   --lat-lon MINLAT MAXLAT WESTLON EASTLON
#       Geographic bounding box in degrees (lat [-90, 90], lon [-180, 180] or [0, 360]).
#   --dem DEM.tif
#       Extract the bounding box directly from a georeferenced DEM GeoTIFF.
#   --margin-km MARGIN_KM
#       Expand DEM geographic bounding box by this margin in km (default: 0.0).
#   --pt PT
#       PDS product type: default EDRNAC4 (raw EDR .IMG); CDRNAC4 for calibrated.
#   --min-incidence DEG, --max-incidence DEG
#       Filter by solar incidence angle in degrees (e.g. 70 to 90 for grazing sun).
#   --min-emission DEG, --max-emission DEG
#       Filter by camera emission angle in degrees.
#   --max-resolution METERS
#       Filter by maximum ground sampling distance in meters/pixel (e.g. 1.5).
#   --start-time UTC, --stop-time UTC
#       Filter by observation time range (e.g. 2018-01-01).
#   --limit N
#       ODE pagination limit per request (default: 100).
#   --max-products N
#       Cap total number of retrieved products (default: 0 = unlimited).
#   --polar-ring-deg DEG
#       When the whole area lies poleward of 80 degrees, query a full ring of latitude
#       from the pole to DEG degrees equatorward of the area, and keep the products
#       whose polar stereographic footprint overlaps the area (default: 4.0). ODE's
#       plain box search misses most products near a pole.
#   --no-polar-search
#       Use ODE's plain box search even near a pole.
#   --output-urls FILE
#       Path to write direct .IMG download URLs (1 per line, for download_all.sh).
#   --output-products FILE
#       Path to write unique product IDs (1 per line, e.g. M109041171LE).
#   --output-table FILE
#       Path to write whitespace-separated table with metadata (ID, time, angles, GSD, URL).
#
# Examples:
#   # Query by lat/lon box, save URLs for download_all.sh and IDs for processing:
#   query_lro.py --lat-lon -84.95 -84.45 20.7 27.0 \
#     --output-urls urls.txt --output-products products.txt
#
#   # Query using a reference DEM bounding box with 1 km margin and low-sun filter:
#   query_lro.py --dem ref/ref_dem_1mpp.tif --margin-km 1.0 \
#     --min-incidence 70 --max-incidence 90 \
#     --output-urls urls.txt --output-products products.txt
#
#   # Download all discovered images:
#   download_all.sh urls.txt


import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ODE_URL = "https://oderest.rsl.wustl.edu/live2/"
USER_AGENT = "NASA-SfS-Analysis/1.0"
MOON_RADIUS_METERS = 1737400.0

def get_dem_bounds(dem_path, margin_km=0.0):
  """Extract lat/lon bounding box from a georeferenced DEM file."""
  cmd = ["gdalinfo", "-json", dem_path]
  res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
  if res.returncode != 0:
    raise RuntimeError(f"gdalinfo failed on {dem_path}: {res.stderr}")

  info = json.loads(res.stdout)
  corners = info.get("cornerCoordinates", {})
  if not corners:
    raise RuntimeError(f"No cornerCoordinates found in gdalinfo output for {dem_path}")

  srs = info.get("coordinateSystem", {}).get("wkt", "")
  if not srs:
    raise RuntimeError(f"No coordinateSystem found for {dem_path}")

  # Points: upperLeft, lowerLeft, upperRight, lowerRight, center
  pts = [
    corners.get("upperLeft"),
    corners.get("lowerLeft"),
    corners.get("upperRight"),
    corners.get("lowerRight"),
    corners.get("center")
  ]
  pts = [p for p in pts if p is not None]

  # Transform native DEM coordinates to lat/lon on lunar sphere
  pts_str = "\n".join(f"{p[0]} {p[1]}" for p in pts)
  trans_cmd = [
    "gdaltransform",
    "-s_srs", srs,
    "-t_srs", f"+proj=latlong +R={MOON_RADIUS_METERS} +no_defs"
  ]
  t_res = subprocess.run(trans_cmd, input=pts_str, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, universal_newlines=True)
  if t_res.returncode != 0:
    raise RuntimeError(f"gdaltransform failed: {t_res.stderr}")

  lats = []
  lons = []
  for line in t_res.stdout.strip().splitlines():
    tokens = line.split()
    if len(tokens) >= 2:
      lon = float(tokens[0])
      lat = float(tokens[1])
      # Normalize lon to [-180, 180] or [0, 360]
      lons.append(lon)
      lats.append(lat)

  if not lats or not lons:
    raise RuntimeError("Failed to transform DEM corner coordinates.")

  minlat = min(lats)
  maxlat = max(lats)
  westlon = min(lons)
  eastlon = max(lons)

  if margin_km > 0.0:
    # Degree margin approximation
    deg_per_km_lat = 180.0 / (math.pi * (MOON_RADIUS_METERS / 1000.0))
    lat_margin = margin_km * deg_per_km_lat
    mid_lat_rad = math.radians(0.5 * (minlat + maxlat))
    cos_lat = max(0.01, math.cos(mid_lat_rad))
    lon_margin = lat_margin / cos_lat

    minlat = max(-90.0, minlat - lat_margin)
    maxlat = min(90.0, maxlat + lat_margin)
    westlon = westlon - lon_margin
    eastlon = eastlon + lon_margin

  return minlat, maxlat, westlon, eastlon

def dem_boundary_lonlat(dem_path, per_edge=16):
  """(lon, lat) points along the four edges of a DEM's extent, on the lunar
  sphere, for drawing the extent in a polar projection."""
  res = subprocess.run(["gdalinfo", "-json", dem_path], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
  if res.returncode != 0:
    raise RuntimeError(f"gdalinfo failed on {dem_path}: {res.stderr}")
  info = json.loads(res.stdout)
  gt = info["geoTransform"]
  w, h = info["size"]
  srs = info.get("coordinateSystem", {}).get("wkt", "")
  pix = []
  for i in range(per_edge + 1):
    f = i / per_edge
    pix += [(f * w, 0), (f * w, h), (0, f * h), (w, f * h)]
  native = [(gt[0] + c * gt[1] + r * gt[2], gt[3] + c * gt[4] + r * gt[5]) for c, r in pix]
  t_res = subprocess.run(
    ["gdaltransform", "-s_srs", srs, "-t_srs", f"+proj=latlong +R={MOON_RADIUS_METERS} +no_defs"],
    input="\n".join(f"{x} {y}" for x, y in native), stdout=subprocess.PIPE,
    stderr=subprocess.PIPE, universal_newlines=True)
  if t_res.returncode != 0:
    raise RuntimeError(f"gdaltransform failed: {t_res.stderr}")
  pts = []
  for line in t_res.stdout.strip().splitlines():
    tokens = line.split()
    if len(tokens) >= 2:
      pts.append((float(tokens[0]), float(tokens[1])))
  return pts

def polar_xy(lat, lon, south):
  """Spherical polar stereographic x, y in meters (true scale at the pole,
  central meridian 0), the projection of ODE's Footprint_SP_geometry and
  Footprint_NP_geometry, i.e. +proj=stere +lat_0=-90 (or 90) +lon_0=0
  +R=1737400.

  >>> x, y = polar_xy(-90.0, 0.0, True)
  >>> round(x, 6), round(y, 6)
  (0.0, 0.0)
  >>> x, y = polar_xy(-89.0, 90.0, True)
  >>> round(x), round(y)
  (30324, 0)
  >>> x, y = polar_xy(89.0, 180.0, False)
  >>> round(x), round(y)
  (0, 30324)
  """
  phi = math.radians(lat)
  lam = math.radians(lon)
  if south:
    rho = 2.0 * MOON_RADIUS_METERS * math.tan(math.pi / 4.0 + phi / 2.0)
    return rho * math.sin(lam), rho * math.cos(lam)
  rho = 2.0 * MOON_RADIUS_METERS * math.tan(math.pi / 4.0 - phi / 2.0)
  return rho * math.sin(lam), -rho * math.cos(lam)

def polar_box(lonlat_points, south, margin_km=0.0):
  """Bounding box (xmin, xmax, ymin, ymax) in polar stereographic meters of
  points given as (lon, lat), grown by margin_km on each side."""
  xy = [polar_xy(lat, lon, south) for lon, lat in lonlat_points]
  m = margin_km * 1000.0
  return (min(x for x, _ in xy) - m, max(x for x, _ in xy) + m,
          min(y for _, y in xy) - m, max(y for _, y in xy) + m)

def wkt_rings(wkt):
  """Each ring of a WKT POLYGON or MULTIPOLYGON as a list of (x, y).

  >>> wkt_rings("POLYGON ((0 0, 2 0, 2 2, 0 0))")
  [[(0.0, 0.0), (2.0, 0.0), (2.0, 2.0), (0.0, 0.0)]]
  >>> len(wkt_rings("MULTIPOLYGON (((0 0, 1 0, 1 1, 0 0)), ((5 5, 6 5, 6 6, 5 5)))"))
  2
  """
  rings = []
  for body in re.findall(r"\(([^()]+)\)", wkt or ""):
    pts = []
    for pair in body.split(","):
      tokens = pair.split()
      if len(tokens) >= 2:
        pts.append((float(tokens[0]), float(tokens[1])))
    if len(pts) >= 3:
      rings.append(pts)
  return rings

def _segments_cross(a, b, c, d):
  """True if the closed segments ab and cd intersect."""
  def orient(p, q, r):
    v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return (v > 0) - (v < 0)
  def on_seg(p, q, r):
    return (min(p[0], r[0]) <= q[0] <= max(p[0], r[0]) and
            min(p[1], r[1]) <= q[1] <= max(p[1], r[1]))
  o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
  if o1 != o2 and o3 != o4:
    return True
  return ((o1 == 0 and on_seg(a, c, b)) or (o2 == 0 and on_seg(a, d, b)) or
          (o3 == 0 and on_seg(c, a, d)) or (o4 == 0 and on_seg(c, b, d)))

def _inside(pt, ring):
  """Ray-casting point-in-polygon test."""
  x, y = pt
  inside = False
  for i in range(len(ring)):
    (x1, y1), (x2, y2) = ring[i], ring[i - 1]
    if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
      inside = not inside
  return inside

def ring_meets_box(ring, box):
  """True if the polygon ring and the box (xmin, xmax, ymin, ymax) overlap.

  >>> sq = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
  >>> ring_meets_box(sq, (2, 3, 2, 3)), ring_meets_box(sq, (5, 20, 5, 20))
  (True, True)
  >>> ring_meets_box(sq, (-5, 15, -5, 15)), ring_meets_box(sq, (11, 12, 0, 10))
  (True, False)
  """
  xmin, xmax, ymin, ymax = box
  if (max(x for x, _ in ring) < xmin or min(x for x, _ in ring) > xmax or
      max(y for _, y in ring) < ymin or min(y for _, y in ring) > ymax):
    return False
  if any(xmin <= x <= xmax and ymin <= y <= ymax for x, y in ring):
    return True
  corners = [(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax)]
  if any(_inside(c, ring) for c in corners):
    return True
  edges = list(zip(corners, corners[1:] + corners[:1]))
  return any(_segments_cross(ring[i - 1], ring[i], c, d)
             for i in range(1, len(ring)) for c, d in edges)

def query_ode_products(minlat, maxlat, westlon, eastlon,
                       pt="EDRNAC4",
                       min_inc=None, max_inc=None,
                       min_em=None, max_em=None,
                       max_res=None,
                       start_time=None, stop_time=None,
                       limit=100, max_products=0):
  """Query ODE REST API with pagination and optional filters."""
  offset = 0
  all_products = []
  seen_pids = set()

  print(f"Querying ODE: lat [{minlat:.4f}, {maxlat:.4f}], lon [{westlon:.4f}, {eastlon:.4f}], pt={pt}...")

  while True:
    params = {
      "query": "product",
      "output": "JSON",
      "target": "moon",
      "ihid": "LRO",
      "iid": "LROC",
      "pt": pt,
      "minlat": f"{minlat:.6f}",
      "maxlat": f"{maxlat:.6f}",
      "westlon": f"{westlon:.6f}",
      "eastlon": f"{eastlon:.6f}",
      "results": "pmdf",
      "limit": str(limit),
      "offset": str(offset)
    }

    # Parameter names from ODE's REST manual (V2.1.6, Table 7). ODE silently
    # ignores names it does not know, so a misspelled filter returns everything.
    if min_inc is not None:
      params["mininangle"] = str(min_inc)
    if max_inc is not None:
      params["maxinangle"] = str(max_inc)
    if min_em is not None:
      params["minemangle"] = str(min_em)
    if max_em is not None:
      params["maxemangle"] = str(max_em)
    if start_time is not None:
      params["minobtime"] = str(start_time)
    if stop_time is not None:
      params["maxobtime"] = str(stop_time)

    url = f"{ODE_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    data = None
    for attempt in range(5):
      try:
        with urllib.request.urlopen(req, timeout=30) as resp:
          data = json.loads(resp.read().decode("utf-8"))
        break
      except Exception as e:
        wait_sec = 2 ** attempt
        print(f"  Attempt {attempt + 1} failed: {e}. Retrying in {wait_sec}s...")
        time.sleep(wait_sec)

    if not data:
      print("  Failed to retrieve page from ODE after 5 attempts.")
      break

    ode = data.get("ODEResults", {})
    status = ode.get("Status")
    if status != "Success":
      print(f"  ODE status message: {status}")
      break

    prods_block = ode.get("Products")
    # ODE returns Products as an empty or non-empty string (not a dict) on an
    # empty or trailing page, e.g. once the offset passes the available count.
    # Treat any non-dict Products as end-of-results and stop paginating.
    if not prods_block or not isinstance(prods_block, dict):
      break
    prods = prods_block.get("Product", [])
    if isinstance(prods, dict):
      prods = [prods]
    if not prods:
      break

    page_added = 0
    for p in prods:
      lbl_name = p.get("LabelFileName", "")
      pid = p.get("pdsid", "")
      prod_id = lbl_name.replace(".xml", "").replace(".XML", "").upper()
      if not prod_id and pid:
        prod_id = pid.replace("nac.", "").upper()
      if not prod_id or prod_id in seen_pids:
        continue

      # Extract GSD / Map resolution
      res_str = p.get("Map_resolution", "")
      try:
        gsd = float(res_str) if res_str else None
      except ValueError:
        gsd = None

      if max_res is not None and gsd is not None and gsd > max_res:
        continue

      # Find .IMG URL
      img_url = ""
      files_block = p.get("Product_files", {}).get("Product_file", [])
      if isinstance(files_block, dict):
        files_block = [files_block]
      for f in files_block:
        u = f.get("URL", "")
        if u.upper().endswith(".IMG"):
          img_url = u
          break

      item = {
        "footprint_sp": p.get("Footprint_SP_geometry", ""),
        "footprint_np": p.get("Footprint_NP_geometry", ""),
        "product_id": prod_id,
        "pdsid": pid,
        "url": img_url,
        "time": p.get("Observation_time", ""),
        "incidence": p.get("Incidence_angle", ""),
        "emission": p.get("Emission_angle", ""),
        "phase": p.get("Phase_angle", ""),
        "resolution": str(gsd) if gsd is not None else "",
        "center_lat": p.get("Center_latitude", ""),
        "center_lon": p.get("Center_longitude", "")
      }
      seen_pids.add(prod_id)
      all_products.append(item)
      page_added += 1

      if max_products > 0 and len(all_products) >= max_products:
        break

    print(f"  Offset {offset}: added {page_added} items ({len(all_products)} total so far)...")
    if max_products > 0 and len(all_products) >= max_products:
      print(f"Reached max requested products ({max_products}).")
      break
    if len(prods) < limit:
      break
    offset += limit
    time.sleep(0.3)

  return all_products

def main():
  parser = argparse.ArgumentParser(
    description="Query PDS ODE REST API for LRO NAC products by lat/lon or DEM bounds."
  )
  group = parser.add_mutually_exclusive_group(required=True)
  group.add_argument(
    "--lat-lon", nargs=4, type=float, metavar=("MINLAT", "MAXLAT", "WESTLON", "EASTLON"),
    help="Geographic bounding box in degrees (lat [-90, 90], lon [-180, 180] or [0, 360])."
  )
  group.add_argument(
    "--dem", type=str, metavar="DEM.tif",
    help="Reference DEM file to derive geographic bounding box from."
  )

  parser.add_argument("--margin-km", type=float, default=0.0,
                      help="Expand DEM bounding box by this margin in km (default: 0.0).")
  parser.add_argument("--pt", type=str, default="EDRNAC4",
                      help="ODE product type (default: EDRNAC4 for raw EDR; CDRNAC4 for calibrated).")
  parser.add_argument("--min-incidence", type=float, default=None,
                      help="Minimum solar incidence angle in degrees (e.g. 70).")
  parser.add_argument("--max-incidence", type=float, default=None,
                      help="Maximum solar incidence angle in degrees (e.g. 90).")
  parser.add_argument("--min-emission", type=float, default=None,
                      help="Minimum emission angle in degrees.")
  parser.add_argument("--max-emission", type=float, default=None,
                      help="Maximum emission angle in degrees.")
  parser.add_argument("--max-resolution", type=float, default=None,
                      help="Maximum ground resolution in meters/pixel (e.g. 1.5).")
  parser.add_argument("--start-time", type=str, default=None,
                      help="Observation start time (UTC, e.g. 2020-01-01).")
  parser.add_argument("--stop-time", type=str, default=None,
                      help="Observation stop time (UTC, e.g. 2024-01-01).")
  parser.add_argument("--limit", type=int, default=100,
                      help="Query page size (default: 100).")
  parser.add_argument("--max-products", type=int, default=0,
                      help="Maximum products to retrieve (default: 0 for all).")
  parser.add_argument("--polar-ring-deg", type=float, default=4.0,
                      help="Near a pole (the whole area poleward of 80 degrees), query ODE for a "
                           "full ring from the pole to this many degrees equatorward of the area, "
                           "then keep the products whose polar footprint overlaps the area "
                           "(default: 4.0; about 120 km, longer than a NAC image).")
  parser.add_argument("--no-polar-search", action="store_true",
                      help="Use ODE's plain box search even near a pole.")

  parser.add_argument("--output-urls", type=str, default=None,
                      help="Output file for direct .IMG download URLs (feeds into download_all.sh).")
  parser.add_argument("--output-products", type=str, default=None,
                      help="Output file for product IDs (feeds into prepare_lro_nac.py / lists).")
  parser.add_argument("--output-table", type=str, default=None,
                      help="Output file for detailed metadata table.")

  args = parser.parse_args()

  if args.dem:
    if not os.path.isfile(args.dem):
      sys.exit(f"Error: DEM file does not exist: {args.dem}")
    minlat, maxlat, westlon, eastlon = get_dem_bounds(args.dem, margin_km=args.margin_km)
    print(f"Extracted bounds from DEM {args.dem} (margin {args.margin_km} km):")
    print(f"  Lat: [{minlat:.4f}, {maxlat:.4f}] deg, Lon: [{westlon:.4f}, {eastlon:.4f}] deg")
  else:
    minlat, maxlat, westlon, eastlon = args.lat_lon

  south = maxlat < -80.0
  north = minlat > 80.0
  filters = dict(pt=args.pt,
                 min_inc=args.min_incidence, max_inc=args.max_incidence,
                 min_em=args.min_emission, max_em=args.max_emission,
                 max_res=args.max_resolution,
                 start_time=args.start_time, stop_time=args.stop_time)

  if (south or north) and not args.no_polar_search:
    # Near a pole, ODE's box search tests each product's footprint drawn with
    # straight edges in longitude and latitude, which can lie far from the real
    # footprint and miss most products that cover the area. A full ring of
    # latitude from the pole is drawn exactly in longitude and latitude, so a
    # ring wide enough to hold a whole image returns every product that covers
    # the area; the products' polar footprints then select those that do.
    if args.dem:
      pts = dem_boundary_lonlat(args.dem)
      box = polar_box(pts, south, margin_km=args.margin_km)
    else:
      lat0, lat1, lon0, lon1 = args.lat_lon
      n = 16
      pts = []
      for i in range(n + 1):
        f = i / n
        lon = lon0 + f * (lon1 - lon0)
        lat = lat0 + f * (lat1 - lat0)
        pts += [(lon, lat0), (lon, lat1), (lon0, lat), (lon1, lat)]
      box = polar_box(pts, south)
    if south:
      qmin, qmax = -90.0, min(0.0, maxlat + args.polar_ring_deg)
    else:
      qmin, qmax = max(0.0, minlat - args.polar_ring_deg), 90.0
    print(f"Polar search: ring lat [{qmin:.4f}, {qmax:.4f}], all longitudes; keeping products whose "
          f"{'south' if south else 'north'} polar footprint overlaps "
          f"x [{box[0]:.1f}, {box[1]:.1f}] m, y [{box[2]:.1f}, {box[3]:.1f}] m")
    ring = query_ode_products(minlat=qmin, maxlat=qmax, westlon=0.0, eastlon=360.0,
                              limit=max(args.limit, 1000), max_products=0, **filters)
    key = "footprint_sp" if south else "footprint_np"
    products = []
    no_footprint = 0
    for p in ring:
      rings = wkt_rings(p[key])
      if not rings:
        no_footprint += 1
        continue
      if any(ring_meets_box(r, box) for r in rings):
        products.append(p)
    print(f"Polar search: {len(products)} of {len(ring)} ring products overlap the area"
          + (f"; {no_footprint} had no polar footprint and were skipped" if no_footprint else ""))
    if args.max_products > 0:
      products = products[:args.max_products]
  else:
    products = query_ode_products(
      minlat=minlat, maxlat=maxlat, westlon=westlon, eastlon=eastlon,
      limit=args.limit, max_products=args.max_products, **filters
    )

  # Sort by product ID
  products.sort(key=lambda x: x["product_id"])

  print(f"\nTotal unique products retrieved: {len(products)}")

  if args.output_urls:
    os.makedirs(os.path.dirname(os.path.abspath(args.output_urls)), exist_ok=True)
    urls = [p["url"] for p in products if p["url"]]
    with open(args.output_urls, "w") as f:
      for u in urls:
        f.write(f"{u}\n")
    print(f"Wrote {len(urls)} download URLs to {args.output_urls}")

  if args.output_products:
    os.makedirs(os.path.dirname(os.path.abspath(args.output_products)), exist_ok=True)
    with open(args.output_products, "w") as f:
      for p in products:
        f.write(f"{p['product_id']}\n")
    print(f"Wrote {len(products)} product IDs to {args.output_products}")

  if args.output_table:
    os.makedirs(os.path.dirname(os.path.abspath(args.output_table)), exist_ok=True)
    with open(args.output_table, "w") as f:
      f.write("# product_id utc_time incidence emission phase resolution_m url\n")
      for p in products:
        f.write(f"{p['product_id']} {p['time']} {p['incidence']} {p['emission']} {p['phase']} {p['resolution']} {p['url']}\n")
    print(f"Wrote metadata table to {args.output_table}")

  if not args.output_urls and not args.output_products and not args.output_table:
    print("\nSample retrieved products (first 10):")
    for p in products[:10]:
      print(f"  {p['product_id']}: inc={p['incidence']} em={p['emission']} gsd={p['resolution']} url={p['url']}")

if __name__ == "__main__":
  main()
