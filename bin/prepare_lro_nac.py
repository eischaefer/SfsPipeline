#!/usr/bin/env python3
# Fetch and prepare LRO NAC images: radiometric calibration, echo correction,
# linear ephemeris reduction, and CSM model state generation.
#
# Follows ASP documentation (examples/lronac.rst):
#   fetch .IMG -> lronac2isis -> spiceinit -> lronaccal -> lronacecho -> isd_generate
# Wipes intermediate files (.IMG, .lbl, raw .cub, .cal.cub), keeping only final
# .cal.echo.cub, .cal.echo.json, and .ode.json.
#
# spiceinit uses standard mission kernels by default.
# Pass --usgs-polar to use the USGS South Pole custom polar kernels (2009-2013).
#
# Usage:
#   prepare_lro_nac.py [--list image_list.txt] [--outdir DIR] [--usgs-polar] [PRODUCT_ID ...]

import argparse
import json
import os
import shutil
import subprocess
import sys

# Environment. Set ASPROOT, ISISROOT, and ISISDATA per machine in your .bashrc
# (see README step 6). No hardcoded fallback to a personal layout: validate_env()
# checks these are set and exist before any work runs, matching bin/sfs_env.sh.
ISISROOT = os.environ.get("ISISROOT") or os.environ.get("CONDA_PREFIX")
ISISDATA = os.environ.get("ISISDATA")
SP = os.environ.get("ASPROOT")
SPK_MK = None  # set by validate_env() once ISISDATA is confirmed
CK_MK = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def validate_env():
  """Confirm ASPROOT, ISISROOT, ISISDATA are set and point at real dirs, else exit."""
  global SPK_MK, CK_MK
  for name, val in (("ISISROOT", ISISROOT), ("ISISDATA", ISISDATA), ("ASPROOT", SP)):
    if not val:
      sys.exit(f"prepare_lro_nac.py: {name} is not set. Set ASPROOT, ISISROOT, and "
               f"ISISDATA in your .bashrc (see README step 6).")
    if not os.path.isdir(val):
      sys.exit(f"prepare_lro_nac.py: {name}={val} does not exist. Fix it in your "
               f".bashrc (see README step 6).")
  # Prefer the USGS-only meta-kernel as both spk= and ck= (see
  # lro_south/usgs_polar_only.mk); fall back to the pair if it is absent.
  only = f"{ISISDATA}/lro_south/usgs_polar_only.mk"
  if os.path.isfile(only):
    SPK_MK = CK_MK = only
  else:
    SPK_MK = f"{ISISDATA}/lro_south/usgs_polar_spk.mk"
    CK_MK = f"{ISISDATA}/lro_south/usgs_polar_ck.mk"

def run_cmd(cmd, env=None, cwd=None):
  print(f"Running: {cmd}")
  res = subprocess.run(cmd, shell=True, env=env, cwd=cwd,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True)
  if res.returncode != 0:
    print(res.stdout)
    raise RuntimeError(f"Command failed with returncode {res.returncode}: {cmd}")
  return res.stdout

def fix_distortion_coeff(json_path):
  with open(json_path, "r") as f:
    d = json.load(f)
  od = d.get("optical_distortion", {})
  lro = od.get("lrolrocnac", {})
  coeff = lro.get("coefficients")
  if isinstance(coeff, (int, float)):
    lro["coefficients"] = [coeff]
    with open(json_path, "w") as f:
      json.dump(d, f, indent=2)
    print(f"Patched scalar coefficient {coeff} -> [{coeff}] in {os.path.basename(json_path)}")

def find_tool(tool_name, prefer_dirs=None):
  if prefer_dirs:
    for d in prefer_dirs:
      if not d:
        continue
      cand = os.path.join(d, "bin", tool_name)
      if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
      cand = os.path.join(d, tool_name)
      if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
  which_tool = shutil.which(tool_name)
  if which_tool:
    return which_tool
  if prefer_dirs and prefer_dirs[0]:
    return os.path.join(prefer_dirs[0], "bin", tool_name)
  return tool_name

def find_fetch_tool():
  # Prefer the sibling fetch_lro_nac.sh in this script's dir.
  cand1 = os.path.join(SCRIPT_DIR, "fetch_lro_nac.sh")
  if os.path.exists(cand1) and os.access(cand1, os.X_OK):
    return cand1
  # Fall back to PATH
  which_tool = shutil.which("fetch_lro_nac.sh")
  if which_tool:
    return which_tool
  return cand1

def process_product(pid, out_dir, use_polar=False):
  pid = pid.strip().upper()
  if not pid:
    return

  final_cub = os.path.join(out_dir, f"{pid}.cal.echo.cub")
  final_json = os.path.join(out_dir, f"{pid}.cal.echo.json")
  raw_cub = os.path.join(out_dir, f"{pid}.raw.cub")
  cal_cub = os.path.join(out_dir, f"{pid}.cal.cub")
  old_cub = os.path.join(out_dir, f"{pid}.cub")
  old_json = os.path.join(out_dir, f"{pid}.json")
  img_path = os.path.join(out_dir, f"{pid}.IMG")
  lbl_path = os.path.join(out_dir, f"{pid}.LBL")
  lbl_lower = os.path.join(out_dir, f"{pid}.lbl")

  print(f"\n=======================================================")
  print(f"Processing LRO NAC image: {pid}")
  print(f"=======================================================")

  # If already fully prepared as final cal.echo product, clean any residual raw files and exit
  if os.path.exists(final_cub) and os.path.exists(final_json) and os.path.getsize(final_json) > 1000:
    print(f"Already prepared final product: {final_cub} and {final_json}")
    for residual in [img_path, lbl_path, lbl_lower, raw_cub, cal_cub, old_cub, old_json]:
      if os.path.exists(residual):
        os.remove(residual)
        print(f"Removed residual intermediate file {os.path.basename(residual)}.")
    return

  # Environment for ISIS tools
  env_isis = os.environ.copy()
  if ISISROOT:
    env_isis["ISISROOT"] = ISISROOT
    env_isis["PATH"] = f"{ISISROOT}/bin:{env_isis.get('PATH', '')}"
    if os.path.isdir(os.path.join(ISISROOT, "lib")):
      env_isis["LD_LIBRARY_PATH"] = f"{ISISROOT}/lib:{env_isis.get('LD_LIBRARY_PATH', '')}"
  env_isis["ISISDATA"] = ISISDATA
  env_isis["ALESPICEROOT"] = ISISDATA

  # Step 1: If pre-existing uncalibrated .cub exists, rename it to raw.cub
  if os.path.exists(old_cub) and not os.path.exists(raw_cub):
    os.rename(old_cub, raw_cub)

  # Fetch and ingest if raw_cub does not exist
  if not os.path.exists(raw_cub):
    if not os.path.exists(img_path):
      fetch_script = find_fetch_tool()
      cmd_fetch = f"{fetch_script} {pid} {out_dir}"
      # Fetch with the caller's environment, not env_isis: with $ISISROOT/lib
      # on LD_LIBRARY_PATH, the system curl loads the ISIS environment's
      # libcurl and fails with "curl: (4) A requested feature, protocol or
      # option was not found built-in in this libcurl".
      run_cmd(cmd_fetch, env=os.environ.copy())

    # Ingest with lronac2isis
    tool_ingest = find_tool("lronac2isis", prefer_dirs=[ISISROOT])
    cmd_ingest = f"{tool_ingest} from={img_path} to={raw_cub}"
    run_cmd(cmd_ingest, env=env_isis)

  # Step 2: spiceinit on raw_cub. Vanilla (standard mission kernels) by default;
  # USGS South Pole custom polar kernels only when explicitly requested.
  tool_spice = find_tool("spiceinit", prefer_dirs=[ISISROOT])
  if use_polar:
    cmd_spice = (
      f"{tool_spice} from={raw_cub} "
      f"spk={SPK_MK} ck={CK_MK} web=false"
    )
  else:
    cmd_spice = f"{tool_spice} from={raw_cub} web=false"
  run_cmd(cmd_spice, env=env_isis)
  print("spiceinit attached kernels successfully.")

  # Step 3: lronaccal (radiometric calibration)
  tool_cal = find_tool("lronaccal", prefer_dirs=[ISISROOT])
  cmd_cal = f"{tool_cal} from={raw_cub} to={cal_cub}"
  run_cmd(cmd_cal, env=env_isis)
  print(f"Radiometric calibration complete: {cal_cub}")

  # Step 4: lronacecho (echo correction)
  tool_echo = find_tool("lronacecho", prefer_dirs=[ISISROOT])
  cmd_echo = f"{tool_echo} from={cal_cub} to={final_cub}"
  run_cmd(cmd_echo, env=env_isis)
  print(f"Echo correction complete: {final_cub}")

  # Step 5: isd_generate from final cal.echo.cub with linear reduction
  tool_isd = find_tool("isd_generate", prefer_dirs=[ISISROOT, SP])
  cmd_isd = f"{tool_isd} -k {final_cub} {final_cub} --reduction linear -o {final_json}"
  run_cmd(cmd_isd, env=env_isis)
  print(f"Generated raw ISD JSON: {final_json}")

  # Step 6: Patch distortion coefficient for USGSCSM compatibility
  fix_distortion_coeff(final_json)

  # Step 7: Validate with cam_test
  env_asp = os.environ.copy()
  env_asp["PATH"] = f"{SP}/bin:{SP}/libexec:{env_asp.get('PATH', '')}"
  isis_asp = os.environ.get("ISIS_ASP", ISISROOT)
  env_asp["ISISROOT"] = isis_asp
  ld_paths = []
  if isis_asp and os.path.isdir(os.path.join(isis_asp, "lib")):
    ld_paths.append(os.path.join(isis_asp, "lib"))
  if os.path.isdir(os.path.join(SP, "lib")):
    ld_paths.append(os.path.join(SP, "lib"))
  csm_p = os.path.join(SP, "lib", "csmplugins")
  if os.path.isdir(csm_p):
    ld_paths.append(csm_p)
  if env_asp.get("LD_LIBRARY_PATH"):
    ld_paths.append(env_asp["LD_LIBRARY_PATH"])
  env_asp["LD_LIBRARY_PATH"] = ":".join(ld_paths)
  env_asp["GDAL_DATA"] = f"{SP}/share/gdal"
  env_asp["PROJ_DATA"] = f"{SP}/share/proj"
  env_asp["ISISDATA"] = ISISDATA

  # cam_test is a sanity check only; non-fatal
  tool_camtest = find_tool("cam_test", prefer_dirs=[SP])
  cmd_camtest = f"{tool_camtest} --image {final_cub} --cam1 {final_cub} --cam2 {final_json} --sample-rate 5000"
  try:
    out_test = run_cmd(cmd_camtest, env=env_asp)
    for line in out_test.splitlines():
      if "pixel diff" in line or "diff norm" in line or "diff (meters)" in line or "Median:" in line:
        print(f"  {line}")
  except Exception as e:
    print(f"Warning: cam_test validation failed for {pid} (non-fatal): {e}")

  # Step 8: Clean up intermediate files, keeping only final cal.echo products
  for intermediate in [img_path, lbl_path, lbl_lower, raw_cub, cal_cub, old_cub, old_json]:
    if os.path.exists(intermediate):
      os.remove(intermediate)
      print(f"Removed intermediate file {os.path.basename(intermediate)} to save storage.")

  print(f"Successfully finished {pid}! Final product: {final_cub}")

def main():
  parser = argparse.ArgumentParser(
    description="Fetch and prepare LRO NAC images with radiometric calibration, "
                "echo correction, linear ephemeris reduction, and CSM camera modeling."
  )
  parser.add_argument("products", nargs="*", help="Product IDs (e.g. M135007317RE)")
  parser.add_argument("--list", help="File with list of product IDs")
  parser.add_argument("--outdir", default=".",
                      help="Output directory (default: current directory)")
  parser.add_argument("--usgs-polar", dest="usgs_polar", action="store_true", default=False,
                      help="Use the USGS South Pole custom polar SPICE kernels in "
                           "spiceinit (valid only for 2009-2013 controlled images).")
  parser.add_argument("--no-usgs-polar", dest="usgs_polar", action="store_false",
                      help="Use standard mission kernels in spiceinit (default).")
  args = parser.parse_args()

  pids = list(args.products)
  if args.list and os.path.exists(args.list):
    with open(args.list) as f:
      for line in f:
        line = line.strip()
        if line and not line.startswith("#"):
          pids.append(line.split()[0])

  if not pids:
    sys.exit("No product IDs specified.")

  validate_env()
  os.makedirs(args.outdir, exist_ok=True)
  failed = []
  for pid in pids:
    try:
      process_product(pid, args.outdir, use_polar=args.usgs_polar)
    except Exception as e:
      print(f"Error processing {pid}: {e}")
      failed.append(pid)

  # Keep going past a failed product, but exit nonzero so callers notice
  if failed:
    sys.exit(f"prepare_lro_nac.py: {len(failed)} of {len(pids)} products failed: "
             + " ".join(failed))

if __name__ == "__main__":
  main()
