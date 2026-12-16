# End-to-end SfS workflow

This is the practical, runnable sequence for producing a large-scale
Shape-from-Shading (SfS) DEM with the Ames Stereo Pipeline, from terrain
preparation through bundle adjustment, SfS, re-registration to LOLA, and
blending. It follows the large-scale section of the
[ASP SfS guide](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html)
and drives the scripts in `bin/`.

## Conventions

- Every heavy step runs on a compute node through `qsub`. The head node is used
  only for trivial list-building and inspection. Do not run multi-thread work on
  a front-end node.
- Worker scripts are plain `.sh` (or `.py`). They do the work and take the
  project work directory as their last positional argument, always passed as
  `$(pwd)`. There are no self-submitting `.pbs` scripts.
- Workers thread to the PBS-provided core count (`$NCPUS`), not `nproc` (which
  can report 1 inside a PBS job). Set `NCPUS`/`MODEL` where a step takes them.
- Set the PBS allocation once as an environment variable, the group_list for your
  project, and pass it to every `qsub`. Nothing hardcodes an allocation.

```bash
export groupName=your_allocation
```

- Create the two directories that are populated by shell redirects and
  `gdalwarp` rather than by a script (every worker script makes its own output
  directory, but `lists/` and `ref/` are written into directly):

```bash
mkdir -p lists ref
```

- The canonical submission form is:

```bash
qsub -V -m n -r n -N <name> -q normal \
  -W group_list=$groupName -j oe -S /bin/bash \
  -l select=<N>:ncpus=<C>:model=<model> -l walltime=<HH:MM:SS> \
  -- <script>.sh <args...> $(pwd)
```

  Node models and core counts (`bro_ele` 28, `cas_ait` 40, `rom_ait` 128) and the
  suggested walltimes below are starting points. Tune them to your site size.
  The `rom_ait` and Athena nodes are much more expensive per node-hour and are
  best avoided. On a non-interactive ssh, `qsub` may not be on PATH. Use
  `/PBS/bin/qsub` (Pleiades) or `/opt/pbs/bin/qsub` (Athena front end).

- Activate the environment first (`source init_asp.sh`), which puts `bin/` plus
  the ASP and ISIS tools on PATH and sets `ASPROOT`, `ISISROOT`, `ISISDATA`.
- Always pass `-V` to `qsub` (as shown in the canonical submission form above).
  A `qsub` job starts with a fresh environment by default, so without `-V` the
  submitting shell's `ASPROOT`/`ISISROOT`/`ISISDATA`/`ALESPICEROOT` do not reach
  the compute node, causing workers to fall back to hardcoded default paths and
  fail. Submitter scripts that fan out per-chunk jobs (`batch_mapproject.sh`,
  `launch_sfs_tiles.sh`) forward these variables automatically.
- In a `-v` list, every named variable must be set in the submitting shell.
  `qsub` rejects the whole job if even one is unset. It prints a banner, emits no
  job id, and nothing shows up in `qstat`. A single unset name silently breaks
  every submission built from that list, so define all of them, or build the `-v`
  list from only the variables that are set.
- Start each stage only after the previous PBS job reaches `job_state=F`, never when
  an output file appears (a product shows up while still half-written). Inspect each
  product (hillshade, geodiff, overlay) before moving on, not ten steps later.

## 1. Reference terrain preparation

Regrid a LOLA source DEM (e.g. the Barker et al. 2023 `LDEM_83S_10MPP_ADJ.TIF`)
to the target projection, resolution, and a half-integer extent. See the
[terrain preparation section](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-initial-terrain)
in the [reference documentation](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html),
including [ensuring extents are offset by 0.5 pixels](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#terrain-bounds)
so pixel centers are integer multiples of the grid (required by `sfs_blend`).
`make_ref_dem.sh` wraps `gdalwarp` (cubic spline, 256-block tiling). Its work is a
single-thread `gdalwarp` (`GDAL_NUM_THREADS=1`), and the optional spike blur is a
single-thread `dem_mosaic`, so it is head-node safe and finishes in one to two
minutes even for a large output. Run it directly on the head node, as shown below.
A `devel`-queue `qsub` works too. A normal-queue `qsub` for this trivial regrid is
wasteful and can land on a stuck node while the head-node run would already be done
(the same point is made in section 10 for the padded anchor DEM).

Two conventions matter here:
- **Pad the extent beyond the delivery box** (footprints spill past the ROI).
  The padded DEM is the one used for mapprojection and as the `--heights-from-dem`
  constraint. It is a genuine LOLA regrid over a larger area, not a fabricated
  pad.
- **Do not blur.** A small-sigma blur is a no-op on km-scale relief and only adds
  bias, so the height constraint is the honest, unblurred DEM. If you ever do
  blur (pass a non-zero last argument), `make_ref_dem.sh` writes a separate
  `_blur.tif`. Use that only for mapprojection, never as the height constraint,
  and let the name say so.

```bash
make_ref_dem.sh src_lola.tif ref/lola_1mpp.tif \
  "71240.5 162789.5 90731.5 178256.5" 1 $(pwd) \
  "+proj=stere +lat_0=-90 +lon_0=0 +R=1737400 +units=m +no_defs"
```

Confirm 100% valid and a half-integer origin with `gdalinfo -stats`.

## 2. Fetch and calibrate LRO NAC images

Query candidate NAC observations for the ROI, download the EDRs, and calibrate
each to a `.cal.echo.cub` plus a CSM `.json` camera.

Discovery finds the NAC observations covering the ROI and their ids and URLs.
`query_lro.sh` queries the PDS Orbital Data Explorer by DEM extent (`--dem`,
optional `--margin-km`) or `--lat-lon` box, optionally filtering by incidence, and
writes the `.IMG` URLs (`--output-urls`, for download) and the product ids
(`--output-products`, for ingest):

```bash
query_lro.sh --dem ref/lola_1mpp.tif --margin-km 1.0 \
  --min-incidence 70 --max-incidence 90 \
  --output-urls lists/urls.txt --output-products lists/products.txt
```

Download the EDRs on a front end (compute nodes have no network). A site is roughly
600 GB and fetching it serially can take the better part of a day or more.

Fetch serially, one cube at a time, which is gentlest on the server:

```bash
download_all.sh lists/urls.txt
```

To speed this up, split `lists/urls.txt` into two or three sublists and launch
one instance on each of a few NAS head nodes. More than three instances is not
recommended, and never run parallel fetches against the ODE service
(`oderest.rsl.wustl.edu`) or the ASU PDS node (`pds.lroc.asu.edu`), the primary
archive.

Batch ingest turns each id into a calibrated cube and CSM camera. Per id,
`batch_prepare_lro.sh` runs: fetch the EDR `.IMG` (`fetch_lro_nac.sh`: ODE query
then one download), `lronac2isis`, `spiceinit`, `lronaccal`, `lronacecho`, and
`isd_generate --reduction linear` (the CSM `.json`, reduced linearly to about a
tenth the size with sub-mm `cam_test` agreement, and these cameras ship at
delivery). The runner is serial (one id, one process, one thread, `SLEEP_SECONDS`
default 10 between) and resumable (skips finished ids).

Run it under qsub. To go faster, split the id list the same way as above (two or
three serial runners on separate front ends, no more), each writing `img/`. Walltime
2:00:00 per runner:

```bash
split -n l/3 -d --additional-suffix=.txt lists/products.txt lists/part
qsub -V -m n -r n -N calib -q normal \
  -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=40:model=cas_ait -l walltime=2:00:00 \
  -- batch_prepare_lro.sh lists/part00.txt img $(pwd)
```

### 2a. USGS-registered (controlled) south-polar images

For the Lunar South Pole a large set of NAC images has USGS-provided, well-registered
camera geometry (bundle-adjusted and controlled to LOLA). Holding these fixed in the
first bundle adjustment (section 5b) registers the rest of the cameras to the LOLA frame
without a separate alignment step.

The list of registered images ships in this repo:
`data/updated_SPole_2023_ImageGCPAdd_root.txt` (18323 NAC root ids, LE and RE, acquired
July 2009 to August 2013). Find the registered subset for a site by intersecting it with
the site's NAC candidate list:

```bash
M=data/updated_SPole_2023_ImageGCPAdd_root.txt
grep -Fxf "$M" lists/products.txt | sort -u > lists/usgs_registered.txt
```

Build the registered CSM cameras by running `spiceinit` with the USGS polar SPICE
kernels and regenerating the camera. The registered ids are a subset of the candidate
set, so their calibrated `.cal.echo.cub` files are already in `img/` from the section-2
ingest. `redo_spiceinit_usgs.sh` reads those (its second argument, the source dir
`img`), copies each into the output dir `usgs_south/`, and re-registers the copy there
with the polar kernels, so the vanilla cub in `img/` is left intact for the
non-registered path. No re-fetch and no re-calibration, since `spiceinit` rewrites only
the SPICE geometry and the radiometry baked into the cub is preserved. It also records
the ids whose registered camera actually built in `usgs_south/usgs_built_*.txt`:

```bash
redo_spiceinit_usgs.sh lists/usgs_registered.txt img usgs_south $(pwd)
```

If the section-2 ingest wrote the cubs somewhere other than `img/`, pass that dir as
the second argument instead. The registered cubs and cameras land in `usgs_south/` as
`<id>.cal.echo.cub` and `<id>.cal.echo.json`.

A few registered ids can fail the polar spiceinit even though they are in-window, so
not every id on the list gets a registered camera, and `usgs_built_*.txt` is the
authoritative list of the ones that did. The fixed-camera list in section 5b is
assembled from it, so the first bundle adjustment cannot be set up without this step.

The matching polar SPICE kernels (CK `.bc` + SPK `.bsp`) are referenced by the
`usgs_polar_ck.mk` / `usgs_polar_spk.mk` meta-kernels under
`$ISISDATA/lro_south` can be downloaded from the [USGS data release (south pole
item)](https://www.sciencebase.gov/catalog/item/688a51d7d4be02367c9c1271). The
release delivers the per-year, per-sensor kernels named
`LRONAC_SPole_{LE,RE}_{2009..2013}_ck.bc` (pointing) and files ending in
`_spk.bsp` (ephemeris). Once downloaded, place all the `.bc` and `.bsp` files in
`$ISISDATA/lro_south/kernels/`, and put the two meta-kernels one level up, as
`$ISISDATA/lro_south/usgs_polar_ck.mk` and
`$ISISDATA/lro_south/usgs_polar_spk.mk`.

Sample meta-kernels are shipped with this repository in the `lro_south`
subdirectory. Copy them to `$ISISDATA/lro_south` and edit the `PATH_VALUES` in
each (replace the `/path/to/isisdata` placeholder with your own `$ISISDATA`).
The custom USGS polar kernels must be listed last in `KERNELS_TO_LOAD`, so that
they override the standard mission kernels where they apply.

A third meta-kernel, `usgs_polar_only.mk`, lists the same files as the pair minus
the mission's spacecraft orientation (`moc42r`) and position (`fdf29r`,
`LRO_*_GRGM900C_L600.BSP`) kernels, plus the leapseconds and lunar radii kernels.
With it, the spacecraft's orientation and position can come only from USGS's
solution, so an image that USGS's kernels do not cover fails to get a registered
camera instead of silently getting one from the mission's kernels. Where it is in
`$ISISDATA/lro_south`, `redo_spiceinit_usgs.sh` (and `prepare_lro_nac.py
--usgs-polar`) invoke `spiceinit` with `ck=usgs_polar_only.mk spk=usgs_polar_only.mk
web=false`; otherwise they use `ck=usgs_polar_ck.mk spk=usgs_polar_spk.mk web=false`,
reading the local polar kernels either way.

Data release citation: Weller, L.A., et al., 2025, Improved camera pointing and
spacecraft ephemeris data for Lunar Reconnaissance Orbiter Camera (LROC) Narrow
Angle Camera (NAC) images of the lunar poles: [U.S. Geological Survey data
release](https://doi.org/10.5066/P1OASYRV). See [data/README.md](data/README.md)
for the full citation. The registered-camera workflow is described in the ASP
documentation under [Incorporation of well-registered
images](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#usgs-reg).

## 3. Image selection and sorting by illumination

Get each camera's Sun azimuth and sort the list by it, so that the later
`--overlap-limit` in bundle adjustment pairs images of similar illumination
(matched shadows). Low-signal and non-intersecting frames are filtered out after
mapprojection (section 4), once each frame has a mapprojected footprint and a max
value to judge it by.

First build the unsorted image and camera lists from the calibrated cubes in
`img/`, one camera per image. Then `sfs_query.sh <dem> <imageList> <cameraList>
<outDir>` reads the Sun geometry from each camera and writes
`<outDir>/azimuth_table.txt` with columns image, raw azimuth, 0-360 azimuth, and
elevation. Sort that table by the 0-360 azimuth column into `lists/azimuth.txt`,
then split off the azimuth-ordered image and camera lists.

```bash
ls img/*.cal.echo.cub > lists/all_images.txt
sed 's/\.cub$/.json/' lists/all_images.txt > lists/all_cameras.txt

sfs_query.sh ref/lola_1mpp.tif lists/all_images.txt lists/all_cameras.txt sfs_query

sort -k3,3 -n sfs_query/azimuth_table.txt > lists/azimuth.txt
awk '{print $1}' lists/azimuth.txt > lists/azimuth_images.txt
sed 's/\.cub$/.json/' lists/azimuth_images.txt > lists/azimuth_cameras.txt
```

`sfs_query.sh` loads one camera per image to read its Sun position, so run it
from the work dir where the cubes and cameras are. It is single-process by
default, which is head-node-safe.

`lists/azimuth_cameras.txt` holds the plain CSM cameras, one per line matching
`lists/azimuth_images.txt`. These are what mapprojection (section 4) and the match
harvest (section 5a) use. The registered USGS cameras enter only at the 5b fixed
stage. Keep every `lists/*.txt` in azimuth order and 1-to-1 between images and
cameras.

Visualize the azimuth distribution as a polar rose with `plot_sfs_azimuth.py`
(point it at `lists/azimuth.txt`) to judge how the illumination clusters and
whether coverage is representative. At the poles the low Sun is usually strongly
clustered, often bimodal with near-empty gaps, which matters later when forming
subset groups.

## 4. Mapprojection

Mapproject every image onto the reference DEM. `batch_mapproject.sh` slices the
list into chunks and submits one node per chunk. `mapproject_chunk.sh` is the
per-node worker it `qsub`s (so you run `batch_mapproject.sh` on the head node and
it submits the chunks). Control the grid and extent through environment
variables. Chunks finish in a few hours at most.

Leave `TR` unset so mapproject uses `--tr 1` and names outputs
`<id>.cal.echo.map.tr1.tif`, which is what `bundle_adjust.sh` expects (setting
`TR=1` names them `.map.tif` and bundle adjust then finds none).

A chunk skips any output that already exists and is non-empty, so re-running into
the same directory resumes an interrupted mapprojection and fills only the gaps.
The flip side: when the cameras or the input list change, point it at a fresh
output directory, or stale tiles from the old run are silently kept.

```bash
export QSUB_BIN=/PBS/bin/qsub
export PROJWIN="71240.5 162789.5 90731.5 178256.5"
export NO_MOSAIC=1 CHUNK_SIZE=121 MODEL=bro_ele WALLTIME=4:00:00
batch_mapproject.sh ref/lola_1mpp.tif \
  lists/azimuth_images.txt ignored maps $(pwd) lists/azimuth_cameras.txt
```

### Filter out bad images

Two kinds of images must be filtered out before bundle adjustment: any image that
failed to mapproject (its footprint misses the DEM, so no file is written) and any
image that mapprojected with no valid data (all-nodata, from an image that barely
overlaps with the DEM).

An all-nodata mapprojected image will result in failure of bundle adjustment, so
it should be taken out ahead of time. Build the mapprojected list in Sun azimuth
order, then filter with `filter_by_max.sh`, which drops any mapprojected image
that is missing or whose maximum is below the lit-vs-shadow cutoff (0.005 for
calibrated LRO NAC, the same value as the SfS shadow threshold).
It also eliminates images with less than 0.2% valid pixels.

`filter_by_max.sh` runs many parallel `gdalinfo` workers (`PROCS` of them), so on a
multi-process-limited head node submit it as a short job. The job itself is quick,
usually a few minutes even for a large list, so it returns almost immediately. On a
small site it can instead be run inline with `PROCS=1`, which stays within the
head-node single-process limit.

The kept images are recorded in `lists/filtered_map.txt`, in Sun azimuth order.

```bash
cat lists/azimuth_images.txt                                             \
  | perl -p -e "s#^.*?(M\d+[LR]E).*?\n#maps/\$1.cal.echo.map.tr1.tif\n#" \
  > lists/azimuth_map.txt

qsub -V -m n -r n -N filter_max -q normal \
  -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=00:30:00 \
  -v "PROCS=28" \
  -- filter_by_max.sh lists/azimuth_map.txt lists/filtered_map.txt $(pwd) 0.005 0.2
```

`filter_by_max.sh` keeps mapprojected tif paths. Derive the matching cub and
camera lists from it, so all three stay in the same azimuth order and 1-to-1.
These `lists/filtered_images.txt` and `lists/filtered_cameras.txt` are the image
and camera lists the refine chain (section 5b) and the GSD query (section 6) read.

```bash
cat lists/filtered_map.txt                                      \
  | perl -p -e "s#^.*?(M\d+[LR]E).*?\n#img/\$1.cal.echo.cub\n#" \
  > lists/filtered_images.txt
sed 's/\.cub$/.json/' lists/filtered_images.txt > lists/filtered_cameras.txt
```

## 5. Bundle adjustment

### 5a. Matches-only harvest

Ensure we make use of all available images that are relevant for this site,
and that they are sorted by illumination.

`lists/filtered_map.txt` is the filtered, azimuth-sorted mapprojected list built
in section 4 (any image that did not mapproject and any with no valid data
already removed). It is the input here.

Harvest interest-point matches with `NUM_ITERATIONS=0` (no drift-prone free
solve yet). We use our own IP detection (`--ip-detect-method 0`, OBALoG, which
beats SIFT on these shadowed cross-illumination scenes, `--match-first-to-last`)
and `--overlap-limit` over the azimuth-sorted list. The raw `.match` files are
the reusable deliverable of this step. Suggested walltime up to a day on 8-16
nodes (matching parallelizes well, often finishes in a few hours).

```bash
qsub -V -m n -r n -N ba_match -q normal \
  -W group_list=$groupName -j oe -S /bin/bash \
  -l select=10:ncpus=28:model=bro_ele -l walltime=8:00:00 \
  -v "IMG_DIR=img,OVERLAP_LIMIT=100,NUM_ITERATIONS=0,PROCESSES=10,THREADS=8" \
  -- bundle_adjust.sh lists/filtered_map.txt ref/lola_1mpp.tif maps ba/run $(pwd)
```

### 5b. Controlled refine chain (fixed -> free -> heights-from-dem)

`bundle_adjust_refine.sh` reuses the harvested matches and runs one stage per
call, from most-constrained to least and back to the ground. Run each as its own
single-node job. Each waits for the previous. Suggested walltime 8:00:00 each
(`bro_ele` rejects more than 8 hours). The three stages are:

- **Stage 1, fixed.** A set of well-registered cameras is held fixed and pulls
  the rest into their frame. On the Moon these are the USGS South-Pole controlled
  cameras.
- **Stage 2, free.** All cameras are relaxed with no external constraint, reusing
  stage 1's clean matches so the network settles. It feeds on `ba_fix`.
- **Stage 3, heights-from-dem.** A final tighten to the reference terrain. It
  feeds on `ba_free` and reuses stage 1's clean matches.

Stage 1 holds the registered cameras fixed. Build `lists/usgs_fixed_images.txt`
from the registered cameras that actually built, which `redo_spiceinit_usgs.sh`
recorded in `usgs_south/usgs_built_*.txt`, keeping only those also present in the
filtered image list so every fixed image is in the solve. The handful that failed
the polar spiceinit are absent here and stay in as free images with their plain
cameras.

```bash
cat usgs_south/usgs_built_*.txt | sort -u > lists/usgs_built_ids.txt
grep -F -f lists/usgs_built_ids.txt lists/filtered_images.txt \
  > lists/usgs_fixed_images.txt
```

The fixed images must also use the registered cameras. `lists/filtered_cameras.txt`
holds the plain cameras, so build a stage-1 camera list with the `usgs_south/`
camera swapped in for each fixed image. Every other image keeps its plain camera,
and the list stays 1-to-1 with `lists/filtered_images.txt`.

```bash
while read -r img; do
  id=$(basename $img .cal.echo.cub)
  if grep -qx "$id" lists/usgs_built_ids.txt; then
    echo usgs_south/$id.cal.echo.json
  else
    echo ${img%.cub}.json
  fi
done < lists/filtered_images.txt > lists/fix_cameras.txt

# Both counts must agree
grep -c usgs_south lists/fix_cameras.txt
wc -l < lists/usgs_fixed_images.txt
```

If the fixed images keep their plain cameras, the solve holds the plain SPICE poses
rigid. Those disagree with each other by tens to hundreds of pixels, so the free
cameras get pulled into a compromise frame, the first-pass outlier filter discards a
large share of the matches, and the later stages inherit both problems.

Whenever the image list is filtered again (for example to a `filtered_images2.txt`),
rebuild `lists/usgs_fixed_images.txt` and `lists/fix_cameras.txt` from the new list.
A fixed image missing from the image list stops `bundle_adjust` with
`Could not find image ... read via --fixed-image-list among the input images`.

```bash
qsub -V -m n -r n -N ba_fix -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=8:00:00 \
  -v "FIXED_LIST=lists/usgs_fixed_images.txt" \
  -- bundle_adjust_refine.sh lists/filtered_images.txt lists/fix_cameras.txt \
     ba/run ba_fix $(pwd)

qsub -V -m n -r n -N ba_free -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=8:00:00 \
  -v "USE_CLEAN=1" \
  -- bundle_adjust_refine.sh ba_fix/run-image_list.txt ba_fix/run-camera_list.txt \
     ba_fix/run ba_free $(pwd)

qsub -V -m n -r n -N ba_htdem -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=8:00:00 \
  -v "USE_CLEAN=1,REF_DEM=ref/lola_1mpp.tif" \
  -- bundle_adjust_refine.sh ba_free/run-image_list.txt ba_free/run-camera_list.txt \
     ba_fix/run ba_htdem $(pwd)
```

Stage 1 uses the raw harvested matches (the `NUM_ITERATIONS=0` clean matches are
filtered too aggressively against un-optimized cameras). Stages 2 and 3 reuse
stage 1's clean matches, which were filtered against a real registered solve. The
final cameras are `ba_htdem/run-...-adjusted_state.json`.

Each stage names its output cameras after its input cameras, so the `run-` prefix
grows by one per stage (`ba_free/run-run-<id>...`, and so on). This is expected.
Always pass the previous stage's `run-camera_list.txt` rather than building camera
names by hand.

Validate each stage: the median reprojection error per camera in
`<outDir>/run-final_residuals_stats.txt` should fall to about 1-2 px. For the fixed
stage, also compare the fixed cameras with the free ones:

```bash
ba_fixed_check.py ba_fix/run
```

Both groups should end at about 1 px median, with at most a few outliers. If the
free cameras fit but many fixed cameras are left at 5 px or more, the fixed cameras
disagree with each other. Check that `lists/fix_cameras.txt` points to the
`usgs_south/` cameras for the fixed images, then rerun the stage. Then check the
camera graph with `verify-ba`, which uses the match-offset and residual stats to
report the largest connected component. Iterate `--min_match_count` to see how it
changes:

```bash
verify-ba ba_htdem/run --min_match_count=10 --max_residual_error=2.0 | jq '.component_sizes'
verify-ba ba_htdem/run --min_match_count=10 --max_residual_error=2.0 > ba_htdem_comps.json
```

## 6. Compute native image GSD

Query each image's native ground sample distance. `query_gsd.sh` loads one camera
per image in a serial loop, so it is single-process (head-node legal) but slow on a
large list and ties the head node up for a long time. Submit it rather than running
it inline.

```bash
qsub -V -m n -r n -N query_gsd -q normal \
  -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=2:00:00 \
  -- query_gsd.sh lists/filtered_images.txt lists/filtered_cameras.txt \
     ref/lola_1mpp.tif lists/gsd 1.75 $(pwd)
```

This writes `lists/gsd_all.txt` (id and GSD) and a keep-list
`lists/gsd_lt1.75.txt` of the frames finer than the cutoff.

All images stay in bundle adjustment (section 5), where the large footprints of
the coarse frames help tie the control network together. But the coarse frames
(GSD at or above 1.75 m) tend to introduce misregistration, so they are left out
of the registration-validation max-lit (section 7) and the SfS set (section 8),
never out of the bundle solve.

## 7. Post-bundle evaluation and camera prune

Before SfS, confirm the cameras co-register and remove the misaligned ones, meaning
images with large outliers or an insufficient match count in
`run-mapproj_match_offset_stats.txt`. This is the go/no-go check. The ASP manual
discusses this validation at length in its
[registration validation section](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-reg-valid).

Mapproject the survivors with the final `ba_htdem` cameras, then build a max-lit
mosaic of each azimuth half and overlay the two in `stereo_gui`, toggling between
them. Coincident terrain means the cameras co-register. A uniform offset of whole
crater outlines is a real misregistration, while a difference only on opposite
crater walls is just an illumination effect and is fine. Then rank the per-camera
bundle-adjust stats and prune.

Small misregistration is hard to spot at full view. Zoom to a few hundred meters and
toggle against a reference (the other azimuth half, or a prior max-lit of the site)
at a dozen spread locations. Double or ghost crater rims mean an image is off. A
soft but single-image look is usually a coarser or blurrier frame that won the max,
not misregistration. To find the image behind a ghost, compare the per-chunk max-lit
mosaics (about 100 images each), then the images of that chunk. Do not rerun bundle
adjustment after dropping such images. It weakens the match network and does not
improve the others. Keep them in bundle adjustment, list them as bad, and keep them
out of the SfS set. Residual small misregistration is measured and corrected after
SfS (section 10).

Mapproject into a fresh `map_htdem` directory with the `ba_htdem` cameras. Pass
`NO_MOSAIC=0` here, not `1`. That is what makes `mapproject_chunk.sh` write the
per-chunk `map_list_<beg>_<end>.txt` files (and a per-chunk max-lit), which
`sfs_prune_and_remosaic.sh` later prunes and re-mosaics per chunk and per azimuth
half. A `NO_MOSAIC=1` run writes no chunk lists, and the prune step then has nothing
to split into halves.

The cameras are found by the `ba_htdem/run` prefix. Existing maps are skipped, so
use a new output directory each time.

```bash
export QSUB_BIN=/PBS/bin/qsub
export PROJWIN="71240.5 162789.5 90731.5 178256.5"
export NO_MOSAIC=0 CHUNK_SIZE=121 MODEL=bro_ele WALLTIME=4:00:00
batch_mapproject.sh ref/lola_1mpp.tif lists/filtered_images.txt ba_htdem/run \
  map_htdem $(pwd)
```

Build these inspection max-lit mosaics from the finer-GSD frames only (the
`lists/gsd_lt1.75.txt` keep-list from section 6), excluding the coarse ones. All
images were kept in the bundle solve for connectivity, but a coarse frame blurs
the max-lit and can mask or mimic a misregistration, and it is out of the SfS set
anyway. The manual's registration-validation procedure then applies: sort the
survivors by their 85th-percentile mapproject offset from
`run-mapproj_match_offset_stats.txt`, build a few candidate max-lit sets at offset
cutoffs around 1.25 to 1.75 m (an offset in meters, a different quantity from
GSD), overlay them in `stereo_gui`, and keep the set that holds coverage with the
least ghosting.

Partial (per-chunk) max-lit mosaics localize a blur. Order the kept frames by a
quality key (small GSD and small mapproject offset) and split them into chunks of
about 100, so a thousand frames become ten partial mosaics. `batch_mapproject.sh`
already writes a `dem_mosaic --max` per chunk when `NO_MOSAIC=0`, and
`sfs_prune_and_remosaic.sh` likewise writes per-chunk mosaics, so these come for
free. When the full max-lit shows a blur or ghost, find the partial mosaic that
carries it to narrow the suspects from the whole site to about 100 frames, then to
the single offending frame.

Flag the misaligned cameras from the `ba_htdem` per-camera stats. The file
`run-mapproj_match_offset_stats.txt` (meters off consensus) is the primary
detector: a high error percentile or a low match count there marks a misaligned
image. The file `run-camera_offsets.txt` plus a low match count catches cameras
that drifted. The reprojection stats in `run-final_residuals_stats.txt` are blind
to a self-consistent-but-wrong pose. The defaults flag a camera when its offset
p95 exceeds 5 m, its median reprojection error exceeds 0.75 px, it moved more than
1000 m, or it has fewer than 50 matches.

```bash
sfs_flag_bad_cameras.py ba_htdem/run -o lists/removed_ids.txt
```

That flagger keys on geometry (match count, mapproject offset, residual) and is BLIND to a
RADIOMETRIC defect - a detector/readout stripe or a saturated band - whose frame has fine
geometry yet pollutes the max-lit and the SfS solve. Screen for it directly on the orthos
with `sfs_flag_striped_frames.py` (run in the `geo` env): it flags a frame whose
99.9-percentile brightness is a set outlier or whose high-passed FFT carries a sharp
off-axis periodic-stripe peak. Merge its ids into the removal list before remosaicking.

```bash
ls map_htdem/*.map.tr1.tif > lists/ortho_list.txt
sfs_flag_striped_frames.py lists/ortho_list.txt -o lists/striped_ids.txt
sort -u lists/removed_ids.txt lists/striped_ids.txt -o lists/removed_ids.txt
```

Rebuild the max-lit mosaic without re-mapprojecting, since the per-image
`*.map.tr1.tif` survive. The removed ids are dropped from each chunk list, then
`dem_mosaic --max` is re-run per chunk, per half, and for the total. It re-runs
`dem_mosaic` multi-threaded over many chunks, so submit it rather than running it
inline on the head node.

```bash
qsub -V -m n -r n -N remosaic -q normal \
  -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=2:00:00 \
  -- sfs_prune_and_remosaic.sh map_htdem lists/removed_ids.txt $(pwd) 500 28
```

On occasion, images with similar enough illumination register well with each other
but not with other groups of images of similar illumination. Fixing this can
require quite some complex work. See also the ASP documentation on [handling
failure](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-fail).

Jitter-solving, which is an advanced feature discussed below, can introduce its
own issues. Especially with a loose orientation guard or finer orientation
knots, also screen for cameras with a catastrophic pose change using `cam_test`.
Compare the pre-jitter camera against the jitter camera per image and drop any
in the SfS set with a max pixel difference over about 250 px (severe over 1000
px). Such poses still fit their own tie points, so reprojection and
mapproj-offset stay flat and the bundle-stats prune above misses them, but they
smear their own localized footprint in the max-lit. They are a handful, and
redundant frames cover the gap, so pruning loses no coverage. Confirm by
differencing the pruned max-lit against the full one. The difference should be a
tiny fraction of pixels confined to those footprints, with the scene-wide
sharpness unchanged.

A frame with a detector readout stripe is another case the geometric stats miss.
It is well-registered (good offset, match count, and reprojection) yet shows fine
parallel diagonal lines in the max-lit. Only visual inspection catches it, and it
must be dropped from the SfS solve, not just the mosaic, since it injects false
intensities into the terrain.

Verify a couple of flagged cameras visually before pruning, and after rebuilding
confirm the streaks are gone and the terrain did not move.

## 8. SfS image subset

The full image set is too expensive for the SfS solve, so pick a minimal-but-
covering subset. The grouping axis is the Sun azimuth angle, not equal counts.
Plot the rose first (`plot_sfs_azimuth.py`), then cut the site into fixed angle
slices of roughly 45 degrees, respecting the natural gaps. Keep a rare illumination
direction as its own whole group, drop empty slices, and merge a lone stray frame
into the adjacent slice. Do not blind-cut into four 90-degree quadrants. Each slice
is then thinned by `image_subset` (a crowded angle is thinned hardest, since it
only has to fill the same ground), for a primary cover plus an extra cover on the
remainder (their union is the 2x cover). `sfs_select_full_site.sh` drives this over
low-resolution sub8 copies it builds internally with `make_sub8.sh`
(`gdal_translate -outsize 12.5% -r average`, which preserves the data type and
georeferencing so the reduced images stay registered). The old `prepare_lowres.sh`
stereo_gui-pyramid path is retired, as stereo_gui no longer writes `_subN.tif`
pyramids. Validate with a max-lit of the selection against the full-set max-lit.

It writes `selection/all_primary.txt`, `selection/all_extra.txt`, and their union
`selection/all_2x.txt` (low-resolution paths, one chosen image per line). The SfS
input set is one of these covers, called the "secondary" set. The extra cover is a
good default, often crisper for SfS than the primary one, but inspect both max-lit
mosaics and pick the better. Derive the SfS image list from the chosen cover as cub
paths, one per line.

Run the selection on the orthos made with the bundle-adjusted cameras in
`map_htdem` (section 7), not the initial ones in `maps`. Leave out the cameras
removed in section 7 and the coarse frames, so neither can be picked.

```bash
cut -d' ' -f1 lists/gsd_lt1.75.txt                                            \
  | perl -p -e "s#^.*?(M\d+[LR]E).*?\n#map_htdem/\$1.cal.echo.map.tr1.tif\n#" \
  | grep -vF -f lists/removed_ids.txt > lists/sel_input_map.txt

qsub -V -m n -r n -N sfs_select -q normal                \
  -W group_list=$groupName -j oe -S /bin/bash            \
  -l select=1:ncpus=28:model=bro_ele -l walltime=2:00:00 \
  -- sfs_select_full_site.sh lists/sel_input_map.txt lists/azimuth.txt selection $(pwd) 0.01 28
```

When the job finishes, make the SfS image list from the extra cover.

```bash
cat selection/all_extra.txt                                     \
  | perl -p -e "s#^.*?(M\d+[LR]E).*?\n#img/\$1.cal.echo.cub\n#" \
  | sort -u > lists/secondary_images.txt
```

To pick between the primary and extra covers, build a full-resolution max-lit of
each and compare them (and against the full-set max-lit). The `all_primary.txt` /
`all_extra.txt` lists hold low-resolution sub8 paths, so first rewrite each id to
its full-resolution mapprojected path under `map_htdem/` (bundle-adjusted cameras),
then `dem_mosaic --max` over that list with `dem_mosaic_list.sh`:

```bash
for cover in primary extra; do
  perl -p -e "s#^.*?(M\d+[LR]E).*?\n#map_htdem/\$1.cal.echo.map.tr1.tif\n#" \
    selection/all_${cover}.txt | sort -u > lists/sel_${cover}_map.txt
  qsub -V -m n -r n -N max_$cover -q normal                \
    -W group_list=$groupName -j oe -S /bin/bash            \
    -l select=1:ncpus=28:model=bro_ele -l walltime=1:00:00 \
    -- dem_mosaic_list.sh lists/sel_${cover}_map.txt selection/max_${cover}.tif $(pwd) --max
done
```

Note on GSD: coarse frames hurt SfS and the max-lit mosaic. Ground area per pixel
scales as GSD squared, so a 2 m/pixel frame covers about 4x the real estate of a
1 m/pixel one, which is exactly why `image_subset`'s coverage-greedy ranking tends
to prefer the coarse frame when a finer one would be better. `query_gsd.sh` reports
each image's native ground sample distance, read from the camera with
`mapproject --query-projection` (the authoritative source, not the per-site ODE
tables, which omit images pulled in from an adjacent-site query). It also correlates
with high `mapproj_match_offset` (partly a coarseness proxy), so the coarsest tend
to be caught by the prune in step 7. Treat GSD over about 1.75 m as suspect and over
2 m as a drop, preferring a finer frame and keeping a coarse one only as a last
resort where it is the sole cover (check for coverage holes first). Drop the coarse
frames from the SfS subset and from the section-7 registration-validation max-lit,
never from the bundle solve, where the large footprints are tie-point coverage
assets.

The `image_subset` coverage threshold (last arg above) should stay at 0.01 for a
shadow-calibrated reflectance like LRO NAC, where the lit/shadow cutoff is about
0.005, so 0.01 means weak-but-solidly-lit. It will not thin the set dramatically,
and that is correct: at a grazing polar site much real terrain is only ever weakly
lit, and raising the threshold drops genuinely-lit terrain the SfS solve needs. The
lever for fewer images is the grouping, not the threshold. Change it only as a
deliberate user decision, tuning by clicking pixel values in stereo_gui, never
raising it on your own to thin more.

The GSD table was already built in section 6 (`lists/gsd_all.txt`, with the
finer-than-1.75 m keep-list `lists/gsd_lt1.75.txt`). Reuse it here rather than
re-querying. Intersect the chosen SfS cover with the keep-list to drop the coarse
frames from the SfS set.

## 9. Shape-from-Shading

### 9a. Compute exposures (do this first)

`sfs --compute-exposures-only` writes one `run-exposures.txt` that every tile and
every later simulation reuses. Run it once over the selected set before tiling.

If later SfS is redone, after refining the registration of the cameras, these
exposures can be reused as they would change only in minor ways.

```bash
qsub -V -m n -r n -N sfs_exp -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=2:00:00 \
  -- sfs_exposures.sh lists/secondary_images.txt ba_htdem/run ref/lola_1mpp.tif \
     exposures_sec $(pwd)
```

### 9b. Tile the reference DEM

A single SfS job over a full domain runs past the walltime, so split it into
tiles, merged in 9d. Tile sizes on the order of 2500 to 3000 px are suggested
(pick a size that actually splits the domain, since `tile_dem.py` rounds the tile
count). The last argument is the per-side overlap in pixels, so tiles overlap and
the mosaic has no seams. Local, fast (`geo` conda env):

```bash
tile_dem.py ref/lola_1mpp.tif 2500 2500 tiles 200
```

### 9c. Run parallel_sfs per tile

`launch_sfs_tiles.sh` submits one SfS job per tile (`parallel_sfs.sh` is the
per-tile worker, which bakes in the Lunar-Lambert reflectance, smoothness, and
initial-DEM-constraint weights). Pass the exposures from 9a. A 4k tile is roughly
6-10 h on 2 `bro_ele` nodes. Use the `long` queue. The trailing `0` is
`estimError=0` (the SfS pass, no error map).

The default smoothness weight is 0.08. For well-lit sites, lowering it to 0.04 or
less can sharpen the result without introducing artifacts. Set it through the
`SMOOTHNESS` env var.

A walltime kill does not auto-requeue the tiles. Just resubmit the identical
command: `parallel_sfs` resumes from the per-tile DEMs already written.

Each tile runs with `--low-light-threshold 0.03` by default, as recommended in the
[SfS documentation](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html).
It reduces the weight of dim pixels where other images are brighter, which avoids
streaks and seams in low-light terrain. Set `LOW_LIGHT=<value>` to change it, or
`LOW_LIGHT=none` to turn it off. Passing the literal word `none` in place of the
exposures file makes each tile compute its own local exposures instead of using the
shared ones.

```bash
export MODEL=bro_ele NCPUS=28 QUEUE=long WALLTIME=16:00:00
launch_sfs_tiles.sh tiles lists/secondary_images.txt ba_htdem/run \
  exposures_sec/run-exposures.txt sfs 0 $(pwd)
```

### 9d. Merge the tiles

Merge with a blended `dem_mosaic` (no `--max`, so tile seams stay smooth). The
output product name is `sfs_dem.tif`. List the per-tile SfS DEMs first (each tile
job wrote `sfs/clip<id>/run-DEM-final.tif`).

```bash
ls sfs/clip*/run-DEM-final.tif > lists/sfs_tiles.txt
qsub -V -m n -r n -N sfs_merge -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=4:00:00 \
  -- dem_mosaic_list.sh lists/sfs_tiles.txt sfs_dem.tif $(pwd)
```

Inspect: `geodiff` the SfS DEM against the reference and hillshade both. Expect
mean dz near zero, sub-meter std, and no tile seams.

A note on hillshading this far south. Hillshading polar terrain can leave large occluded
regions that render black, so a good SfS DEM reads as a smooth, featureless brightness image
and looks like a failed run. That is almost always the hillshade, not the DEM. A single-direction
low-sun hillshade whose azimuth faces into the site's dominant slope shadows a large part of the
terrain. ASP `hillshade` defaults to `-a 300 -e 20` and gdaldem defaults to azimuth 315, and on a
site whose slope faces away from the northwest both shadow a large fraction. The good azimuth is
wherever the dominant slope faces, so there is no universal value. If the shade blacks out, keep a
grazing elevation (it shows the finest relief) and rotate the azimuth, for example `gdaldem
hillshade -az 180 -alt 20 -compute_edges sfs_dem.tif out.tif`, trying 90, 135, 180, 225 until the
terrain lights. Note that `-multidirectional` does not rescue a low sun, since its azimuth set is
northwest-centered, the same dark directions. A black patch is a rendering effect until shown
otherwise, not a bad DEM. Then overlay the lit hillshade on the LOLA reference to check for a real
shift.

## 10. Re-register the SfS terrain to LOLA

The SfS DEM can carry a residual shift against LOLA. Measure it, and if it is real,
re-register the cameras and redo SfS. This GCP re-registration (a bundle adjustment for a
uniform shift, a jitter solve for a spatially structured one, see below) is the
committed final refine. `jitter_gcp.sh` with the GCP file set to `none` removes intrinsic
jitter when there is no re-registration target. A few images may remain misregistered
after a jitter solve whatever the settings (see the notes in `jitter_gcp.sh`). (Bundle adjustment with GCP is usually simpler
and sufficient, and jitter-solving is an advanced feature.)

Measure the shift two ways. Per image, [render an SfS-simulated view](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-sim), `image_align`
it to the real mapprojected image, and record the pixel shift (set `ALIGN_THRESH=0`
to force a GCP for every image, not just the large-shift ones):

First recompute exposures over the full set on the final `sfs_dem`.

```bash
qsub -V -m n -r n -N sfs_exp_all -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=2:00:00 \
  -- sfs_exposures.sh lists/filtered_images.txt ba_htdem/run sfs_dem.tif exposures_all $(pwd)
```

Then render and align, one GCP per image.

```bash
qsub -V -m n -r n -N sim_align -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=8:00:00 \
  -v "ALIGN_THRESH=0,EXPOSURES_PREFIX=exposures_all/run" \
  -- batch_sfs_sim.sh lists/filtered_images.txt 1 99999 sfs_dem.tif img \
     ba_htdem sim_eval $(pwd)
```

Add `GCP_ONLY=1` to the `-v` list to only record the shift and a GCP for every
image, skipping the per-image bundle adjustment and re-mapprojection. The per-image
`.vwip` files are removed as each image finishes, since they fill the disk over a
whole site. The `.match` files are kept. Set `KEEP_IP=1` to keep the `.vwip` files
too.

Globally, [correlate the SfS and LOLA hillshades](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-align-refine)
(a grazing hillshade, which gives more valid disparity than a washed-out high-sun or
multidirectional hillshade), and read the robust median of the dx/dy disparity (ignore the
pc_align matrix, an origin-vs-centroid artifact). Add `geodiff` for dz.

Azimuth matters for the correlator. A grazing sun gives the relief texture the correlator
needs, but a grazing sun at the wrong azimuth blacks out whatever slope faces away from it,
and a black region carries no texture, so the correlator finds no disparity exactly there.
ASP `hillshade`'s default azimuth is 300, which on some polar sites is one of the worst. Both
hillshades also come out 8-bit, so the better-lit (higher-contrast) azimuth also uses the 0-255
range better for the subpixel optimizer. `hillshade_correlator.sh` therefore takes `HS_AZIMUTH`
(default `auto`: it hillshades the reference DEM at a few azimuths and keeps the best-lit one,
applied to both DEMs) and `HS_ELEV` (grazing, default 15). Pass `HS_AZIMUTH=<deg>` to pin a
known-good azimuth. Confirm the two hillshades have no large black regions before trusting the
dx/dy result.

```bash
qsub -V -m n -r n -N hcorr -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=20:model=bro_ele -l walltime=1:00:00 \
  -- hillshade_correlator.sh sfs_dem.tif ref/lola_1mpp.tif $(pwd) hcorr_sfs_lola 25
```

`hillshade_correlator.sh` hillshades its two inputs (grazing `hillshade -e 10`) before
correlating, which is right for comparing two DEMs. When the inputs are already textured
images rather than DEMs (two mapprojected orthoimages, or two max-lit mosaics, as in the
old-vs-new check after re-registration), pass `SKIP_HILLSHADE=1` so it correlates them
directly. Hillshading a reflectance image, whose values sit near zero and are read as an
elevation over 1 m pixels, yields a flat textureless raster and the correlation then
produces no tiles and no run-F. Note the correlator can exit 0 with no output in that
failure mode, so always confirm run-F exists and run-D is megabytes, not bytes.

Colorize the dx and dy disparity side by side over the full site (for example -5 to
5 m) before reading the median. Jumps of a few pixels along tile boundaries are
common where the terrain has little texture, since the `asp_mgm` correlator is less
reliable there. They do not need a perfect fix, as `dem2gcp` and the bundle
adjustment that follows average the shift over many points.

If the shift is real (beyond LOLA's own uncertainty), turn the disparity into a GCP with
[`dem2gcp.sh`](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-gcp), then
re-solve the cameras against it. There are two ways, chosen by how the shift looks in the
dh/dv maps.

Bundle adjustment can be used to fix any systematic offset observed in the disparity. It
corrects a single shift in each of the horizontal and vertical disparity, which is usually
sufficient for sites on the order of 5 to 10 km on a side. It is the simpler, cheaper path
and is the right one when the shift is close to uniform, that is, its MAD is small next to
its median. Use `bundle_adjust_dem_gcp.sh`.

The jitter solver gives a finer-grained (per block of lines) correction if
desired, but it is more technically involved. It is the one to reach for when
the shift is spatially structured, that is, its MAD is comparable to or larger
than its median. A rigid bundle under-corrects a structured shift because the
dense match network pins the relative geometry, while the per-block flex of
[`jitter_gcp.sh`](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-jitter)
reproduces the structure a rigid shift cannot. After either re-solve,
[validate](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#sfs-reg-valid)
by correlating the old and new max-lit mosaics (`SKIP_HILLSHADE=1`): the
old-to-new dh/dv should reproduce the SfS-to-LOLA dh/dv in sign and magnitude.
If the bundle under-moves, it can be iterated (dem2gcp then bundle again on the
new cameras), as the residual shrinks each pass.

Either way, first create the GCP:

```bash
dem2gcp.sh sfs_dem.tif ref/lola_1mpp.tif hcorr_sfs_lola/run-F.tif \
  ba_htdem/run-image_list.txt ba_htdem/run-camera_list.txt ba_htdem/run 20 \
  sfs_ref_corr/run.gcp $(pwd)
```

For the bundle path (uniform shift), re-solve the cameras against the GCP. It reuses the
clean match network, holds the camera positions loosely (`CAM_POS_UNC`, default 20,20,
applied through the script default rather than `-v` since its comma would break the qsub
variable list), and constrains heights to LOLA:

```bash
qsub -V -m n -r n -N ba_gcp -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=4:00:00 \
  -v "DEM_UNCERTAINTY=20,MAX_GCP_TO_TRI_RATIO=2.0" \
  -- bundle_adjust_dem_gcp.sh ba_htdem/run-image_list.txt ba_htdem/run-camera_list.txt \
     ref/lola_1mpp.tif sfs_ref_corr/run.gcp ba_htdem/run ba_gcp $(pwd)
```

For the jitter path (structured shift), run the per-block refine instead, as below.

Run the jitter re-registration over the full image set, the same list as bundle
adjustment, never the thinned SfS subset. The dense tie-point network is what the
per-block solve needs, so feed every image. Finer orientation knots track the
shift better. Keep the anchor strength through `--anchor-dem-uncertainty` (a
large value is light), over-provision anchors, and let the ratio caps prune.

For a set with borderline or edge frames, set `ANCHOR_DEM` to a genuine DEM
padded well beyond the domain (4 km per side here) so the out-of-domain
orientation knots still get anchors. Keep the heights and mapprojection on the
domain DEM. Build that padded anchor DEM with `make_ref_dem.sh` (same source,
resolution, and projection as the domain DEM, with a `te` extent extended by the
pad) on the head node, or as a short devel job. It is a single-thread
cubic-spline `gdalwarp` (`GDAL_NUM_THREADS=1`, no `-multi`), so it is
head-node-compliant and finishes in one to two minutes even for a 25k by 18k
output. A normal-queue `qsub` for this trivial regrid is wasteful and can land on
a stuck node (a job that even `qdel -W force` will not remove) while the
head-node run would have finished in under two minutes.

```bash
qsub -V -m n -r n -N ba_jitter -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=8:00:00 \
  -v "NUM_ITER=75,NUM_PASSES=2,NUM_LINES_POS=15000,NUM_LINES_ORIENT=2000,DEM_UNC=20,\
ANCHOR_DEM_UNC=20,NUM_ANCHOR=5000,MAX_PAIRWISE=5000,MAX_NUM_TRI=300000,\
MAX_GCP_TO_TRI_RATIO=2.0,MAX_ANCHOR_TO_TRI_RATIO=4.0,\
ANCHOR_DEM=ref/lola_1mpp_pad4k.tif" \
  -- jitter_gcp.sh ba_htdem/run-image_list.txt ba_htdem/run-camera_list.txt \
     ref/lola_1mpp.tif sfs_ref_corr/run.gcp ba_htdem/run ba_jitter $(pwd)
```

`CAM_POS_UNC` is 20,20. A reasonably tight camera position uncertainty such as
20,20 is suggested, because the dominant effect of this refinement is a change in
camera orientation, not position, so clamping the position hard while the
orientations do the work prevents wild oscillations of the camera centers. It is
applied through the script default rather than `-v`, because its comma would
break the `qsub` comma-delimited variable list (the job would then run with a
single wrong value).

`MAX_NUM_TRI` is the main control: at `--max-gcp-to-tri-points-ratio 2.0` and
`--max-anchor-points-to-tri-points-ratio 4.0` it sets the GCP cap at twice its
value and the anchor cap at four times it. `dem2gcp` emits up to 1M GCP, so GCP
availability never binds, the ratio does. Size it by the number of orientation
knots, which scales with the image count (knots per image is the image line count
divided by `NUM_LINES_ORIENT`), not by domain area. A roughly 14 by 10 km lunar-polar site
with 300 to 1000 full-resolution NAC images runs well around 300k tri,
which keeps a few tri per knot and lifts the GCP cap to 600k and the anchor cap to
1.2M, dense enough to resolve a smooth few-meter shift. Fewer or smaller
images need less, a site larger than about 15 by 15 km, or a longer track with
more frames, needs more. Read the actual tri, GCP, and anchor counts that
`jitter_solve` prints at startup on the first run and
retune rather than guessing. Runtime scales with image count times residual-block
count: a validated reference point is about 1000 images at 80k tri finishing in
roughly 3.5 h on one 28-core node, so 1200 images at 120k tri is about 5 to 6 h,
within an 8 h wall. Record the elapsed time and peak memory of each solve so the
next estimate has a basis.

Do not shrink `MAX_NUM_TRI` for a small site: it is backwards. A small, image-poor
site (for example a 5 km, roughly 280-image polar site) already has a sparse tie
network, so a cut such as 300000 down to 150000 starves it further and a few
orientation knots fall into the solver null space and blow up (anchor residuals to
1e36 px). Hold `MAX_NUM_TRI` at 300000 or higher regardless of how small the site
is. More generally, if after a solve some cameras are degenerate (zero valid ground
matches) or move unreasonably (camera-center offset or per-camera reprojection error
far above the bulk), that is the signature of a poorly constrained problem, too few
control points per pose, and the first response is to raise the triangulated, GCP,
and anchor counts, not to clamp the camera position harder or reach for
`--orientation-uncertainty`. A handful of frames can still stay degenerate even at
high tri: a frame that only clips the domain and images terrain tens of km away
carries few tie points and gets zero anchors, since its anchor rays all miss the
padded anchor DEM (watch for `Num anchor points per image: 0` in the log). Those are
harmless if they lie outside the SfS subset; to fix them, grow the `--anchor-dem`
well beyond the usual 4 km pad to cover the actual union of footprints, or drop them
from the set.

Then redo SfS (repeat step 9, reusing the exposures since the pose change is
sub-pixel) with the re-registered cameras (`ba_gcp/run` for the bundle path,
`ba_jitter/run` for the jitter path). Run a few spread tiles first to confirm the
bias collapsed, then run the full set. Verify: `geodiff` versus LOLA (dz near zero)
and `hillshade_correlator.sh` dx/dy versus LOLA now near zero, plus `geodiff` versus
the original `sfs_dem.tif` showing the corrective move.

Do not skip this rerun. The new cameras move only the orthos and the max-lit into
the LOLA frame. The old `sfs_dem.tif` stays where it was, so blending it (section
11) gives a DEM that is still off LOLA, with a shadow mask from the new max-lit that
does not line up with it. After this section, these must all come from the
re-registered cameras: the SfS DEM, the orthos, the max-lit and average mosaics, and
the blend.

## 11. Blending and mosaics

On the final (re-registered) SfS DEM, build the ortho mosaics and blend the DEM
back toward the reference where there is little illumination signal
(`sfs_blend.sh`, keeping the tuned parameters from the ASP manual). The blended
DEM's hillshade is the delivery hillshade. Build it with
`gdaldem hillshade -multidirectional -compute_edges -alt 20 sfs_dem_blend.tif sfs_dem_blend_hill.tif`,
which gives a clean, readable delivery hillshade. A grazing-light hillshade (low
sun elevation, e.g. ASP `hillshade -e 10`) is kept only for the DEM-to-DEM
correlation step and for artifact QC, not for delivery.

Both mosaics are built over the SfS-subset orthos mapprojected with the final
(re-registered) cameras, so first mapproject the SfS images with those cameras and
list the results. Use the final-camera prefix from section 10 (`ba_jitter/run`, or
`ba_gcp/run` if the bundle path was taken).

```bash
export PROJWIN="71240.5 162789.5 90731.5 178256.5"
export NO_MOSAIC=1 CHUNK_SIZE=121 MODEL=bro_ele WALLTIME=4:00:00
batch_mapproject.sh ref/lola_1mpp.tif lists/secondary_images.txt ba_jitter/run \
  maps_final $(pwd)
ls maps_final/*.map.tr1.tif > lists/sfs_maps.txt
```

Both ortho mosaics are delivered, with distinct roles:
- The **max-lit** mosaic (`dem_mosaic --max`) keeps the brightest pixel per
  location. It is the matching orthoimage shipped with the DEM, the input to
  `sfs_blend`, and the best view for spotting shadow coverage and camera
  misregistration.
- The **average (blend)** mosaic (`blend_img_mosaic.sh`, a seamless grassfire
  blend with shadow pixels masked) is an additional product customers have asked
  to receive as well as the max-lit one.

Build the max-lit mosaic, which is the matching ortho and the `sfs_blend` input.

```bash
qsub -V -m n -r n -N maxlit -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=1:00:00 \
  -- dem_mosaic_list.sh lists/sfs_maps.txt max_lit.tif $(pwd) --max
```

Build the average (blend) ortho mosaic, an additional delivered product, over the
same images as the max-lit mosaic (the SfS set). Then snap it onto the delivered
LOLA grid with `regrid_to_grid.sh` so it matches the max-lit mosaic pixel for
pixel.

```bash
qsub -V -m n -r n -N blendmos -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=1:00:00 \
  -- blend_img_mosaic.sh lists/sfs_maps.txt average_mosaic_raw.tif 0.005 $(pwd)
regrid_to_grid.sh average_mosaic_raw.tif average_mosaic.tif \
  "<xmin ymin xmax ymax>" 1 $(pwd)
```

Blend the SfS DEM with the reference DEM in permanently shadowed areas.

```bash
qsub -V -m n -r n -N sfs_blend -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=1:00:00 \
  -- sfs_blend.sh ref/lola_1mpp.tif sfs_dem.tif max_lit.tif $(pwd)
```

`sfs_blend.sh` defaults to `SHADOW_FILL_MODE=lola`, which fills the holes with
the plain LOLA DEM. The `lola-curved` mode can dig spurious pits below both the
SfS and LOLA on shadowed crater floors, so it is not recommended for now.

Inspect the blended DEM's hillshade. The fill in some shadowed areas may need
to be touched up. Because the blend is local, a chosen area can be re-blended
on a padded clip with different settings, then merged back into the full result
with `dem_mosaic --priority-blending-length`. See `sfs_usage.rst`.

## 12. Height-uncertainty map

Re-run the SfS worker with `estimError=1` to write a `-height-error.tif` per tile.
This pass evaluates height perturbations on the final produced SfS DEM (the blend),
not on LOLA, so run it only after the blend is settled: tile the final blended DEM
into the same tile grid, then launch with `estimError=1`. It is single-core per tile
and slower. Budget it separately. Finally mosaic the per-tile error maps into the
delivered `height_uncertainty.tif`.

`estimError=1` uses the ASP sfs `--estimate-height-errors` method (the height
perturbation at each pixel that makes a simulated image differ from the measured one by
more than twice the unperturbed discrepancy). This estimate is KNOWN TO BE OPTIMISTIC - it
underestimates the true uncertainty - and that option is now obsolete. The current ASP
approach is `--save-variances` (per-pixel standard deviation) and, in recent builds,
`--save-covariances` (which propagates into slope uncertainty and reveals the spatial
correlation of errors). Until that variance/covariance path is settled, ship the
`estimError` map but state the underestimate caveat in the readme. See the sfs discussion:
[sfs tool reference](https://stereopipeline.readthedocs.io/en/latest/tools/sfs.html) and the
[SfS overview](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html).

Tile the final blended SfS DEM onto the same tile grid.

```bash
tile_dem.py sfs_dem_blend.tif 4000 4000 tiles_blend 200
```

Run the uncertainty pass with `estimError=1`, over the tiles from the blend, not
LOLA.

```bash
export QUEUE=long
launch_sfs_tiles.sh tiles_blend lists/secondary_images.txt ba_htdem/run \
  exposures_sec/run-exposures.txt sfs_err 1 $(pwd)
```

Mosaic the per-tile error maps into the delivered product.

```bash
ls sfs_err/clip*/run-height-error.tif > lists/height_error_tiles.txt
dem_mosaic_list.sh lists/height_error_tiles.txt height_uncertainty.tif $(pwd)
```

## 13. Delivery

Assemble a self-describing results directory and fill in `inventory.yaml` so the
project is self-describing when handed off.

Make the results directory (`<site>_results/`) self-contained: it holds everything,
the rasters, lists, manifest files, and as subdirectories the cameras, the two
per-image ortho sets, and the disparity illustration. Do not scatter the ortho sets
into peer directories that refer back to the parent, so the whole delivery tars and
ships as one unit:

- Terrains: `sfs_dem.tif` (raw SfS), `sfs_dem_blend.tif` (blended with LOLA) and its
  hillshade `sfs_dem_blend_hill.tif`, `sfs_dem_weight.tif`, `lola_1mpp.tif`, and the
  `sfs_dem_blend_lola-diff.tif` geodiff, and `height_uncertainty.tif`.
- Ortho mosaics: `max_lit_mosaic.tif` and `average_mosaic.tif`, on the same grid.
- Image-id lists: `bundle_adjust_image_ids.txt` (the full bundle-adjust input) and
  `sfs_image_ids.txt` (the SfS subset). Ship both as text. Deliver as images and
  cameras only the SfS subset. Document the larger bundle-adjust set in the list but
  do not ship its images or cameras (no dead weight).
- Cameras (when requested): `cameras/` with the final jitter (or bundle-adjust)
  linear-reduced adjusted CSM `.json`, one per shipped image, named by bare image id.
  Stacked solve passes leave a repeated `run-run-...-` prefix on each file. On the
  way in, rename `run-run-<id>-...-adjusted_state.json` to `<id>.json`, so the camera
  ids match the ortho ids.
- Ortho directories (subdirectories of the results dir): `map_images/` (every
  shipped SfS ortho at 1 m/pixel) and `map_images_native_res/` (the sub-1 m frames at
  their own native GSD, with `gsd.csv`). The native-res orthos are mapprojected with
  the same registered cameras. Record the real output pixel size in `gsd.csv`, read
  back from each ortho.
- Disparity to LOLA: `sfs_to_lola_corr/` with the after-registration SfS-to-LOLA
  horizontal disparity, from `hillshade_correlator.sh`. Ship both the numeric float
  bands and the colorized views. The numeric bands are the customer's actual product,
  the colorized ones are the quick look. On the way in, rename:
  - `run-F_b1_nodata.tif` to `F-H.tif` (dh, horizontal, east-west).
  - `run-F_b2_nodata.tif` to `F-V.tif` (dv, vertical, north-south).
  - the colorized `colormap -5..5` views to `dh_ew_color.tif` and `dv_ns_color.tif`.

Region of interest and cropping: SfS is run on a domain padded beyond the product
ROI. Either crop every product to the ROI (snap the ROI box to the domain pixel
grid, `gdal_translate -projwin`, lossless) or deliver the full domain as insurance
against boundary artifacts and include the ROI polygon (`product_roi.gpkg`) so the
recipient can crop. Record the choice. Registration degrades toward the domain edges.

The 1 m/pixel ortho set is the SfS mapprojected images already produced (the
`map.tr1.tif`), gathered and renamed. Move them (they are big and the source map dir
is wiped after delivery), leaving the dropped offenders and the pyramids behind. The
native-GSD set is built with
`mapproject_native_res.sh` over the sub-1 m frames of the SfS set (paired with their
registered cameras), which mapprojects each at its own native resolution and writes
`gsd.csv`.

The native-res frames are those in the SfS subset whose native GSD (from the
`lists/gsd_all.txt` table built in section 6) is below 1 m. Intersect the two id
sets, then build the paired cub and final-camera lists, 1-to-1 (use the same
final-camera prefix as section 11):

```bash
awk '$2 != "NaN" && $2 < 1.0 {print $1}' lists/gsd_all.txt                   \
  | perl -pe 's#.*?(M\d+[LR]E).*#$1#' | sort -u > lists/gsd_lt1_ids.txt
perl -pe 's#.*?(M\d+[LR]E).*#$1#' lists/secondary_images.txt                 \
  | sort -u > lists/sfs_ids.txt
comm -12 lists/gsd_lt1_ids.txt lists/sfs_ids.txt > lists/native_res_ids.txt

sed 's#^#img/#; s#$#.cal.echo.cub#' lists/native_res_ids.txt                    \
  > lists/native_res_images.txt
while read -r id; do ls ba_jitter/run*"$id"*adjusted_state.json | head -1; done \
  < lists/native_res_ids.txt > lists/native_res_cameras.txt
```

```bash
qsub -V -m n -r n -N natres -q normal -W group_list=$groupName -j oe -S /bin/bash \
  -l select=1:ncpus=28:model=bro_ele -l walltime=2:00:00 \
  -- mapproject_native_res.sh lists/native_res_images.txt lists/native_res_cameras.txt \
     ref/lola_1mpp.tif map_images_native_res $(pwd)
```

Build pyramids (`stereo_gui --create-image-pyramids-only`) on the DEMs, mosaics, and
colorized bands for fast viewing. Keep the `readme.md` terse (mirror a prior delivery
readme) and git-track it and `inventory.yaml` with the project notes. The heavy
rasters, orthos, and cameras are data and are not version-controlled.

`inventory.yaml` fields:

- the base terrain
- the final bundle-adjust (or jitter) prefix whose linear-reduced adjusted CSM `.json` cameras are delivered
- the SfS and blended terrains with their logs
- the height-error map
- both ortho mosaics
- the two image-id lists (`ba_image_ids_path`, `sfs_image_ids_path`)
- the two orthoimage directories (1 m/pixel and native-GSD, the latter with a per-image GSD CSV)
- the SfS-to-LOLA numeric disparity bands (`sfs_to_lola_corr_dh_path`, `sfs_to_lola_corr_dv_path`)

## Recipes

### Stereo pairs for an initial DEM and bundle-adjusted cameras

Running stereo is only necessary when USGS-produced aligned cameras for the site
are not available. When they exist, use them directly and skip this recipe. The
ASP SfS documentation covers using these well-registered cameras:
[Incorporation of well-registered images](https://stereopipeline.readthedocs.io/en/latest/sfs_usage.html#usgs-reg).

Otherwise, build stereo pairs from the bundle-adjustment convergence-angle file,
which lists the 25th-percentile convergence angle (column 2) and the match count
(column 5) per image pair. Select the well-converged, well-matched pairs with
`stereo-from-ba`:

```bash
stereo-from-ba baD/baD bundle_adjust_components.json --use_ba_mapproj_tifs \
  --max_residual_error 1.25 --max_mapproj_error 1.75 > STEREO_PAIR_LIST.txt
```
