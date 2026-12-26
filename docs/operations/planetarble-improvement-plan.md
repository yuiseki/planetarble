# Planetarble improvement plan

Proposed on 2026-12-26 against Planetarble `e21da39` and
[Cosmotiler `05290f6`](https://github.com/yuiseki/cosmotiler/tree/05290f6)
(local checkout `_gis_osm/equaltiles-builder-rs`). This document records a
source review and two in-memory probes. Full imagery builds and performance
comparisons are still pending.

**First fix where regional maps open and which sources they credit.**
Then test whether Cosmotiler can build a global release directly from the
eight NASA panels. Decoded to RGBA8, those 21,600 × 21,600 panels total
13.9 GiB. Streaming matters even before the first tile is encoded.

## Delivery order

| Priority | Change | Where | Ready when |
| --- | --- | --- | --- |
| P0 · 1 | Fix regional bounds and the opening view | Planetarble | A Tokyo fixture opens in Tokyo on every supported route. |
| P0 · 2 | Protect the last successful build | Planetarble | Failed conversion, editing or verification preserves the previous release. |
| P0 · 3 | Match BMNG processing and credits | Planetarble | Changing an unused dataset causes no download, pixel change or credit change in the NASA-only recipe. |
| P0 · 4 | Make backend choice predictable and surface read errors | Both | Preview and execution agree. A damaged input cannot silently produce holes. |
| P1 · 5 | Reduce overview work | Planetarble | An indexed range scan produces the same tiles and improves measured build time. |
| P1 · 6 | Pilot direct BMNG distribution | Planetarble first | The panel route passes the quality and cost checks below. |
| P2 · 7 | Refresh one area at a time | Planetarble | An incremental release matches a clean rebuild on overlapping areas. |

Ship 1–3 independently of Rust changes. Work on 5 can proceed alongside 4.
Require 1–4 before promoting the direct route. Keep GDAL as the default for
`tiling pmtiles` and retain MBTiles for workflows that merge or edit tiles.

## 1. Recover the geographic extent and use it in the viewer

**Reproduced.** A 100 × 100 EPSG:4326 VRT with geotransform
`[139.7, 0.001, 0, 35.8, 0, -0.001]` yielded array-valued
`cornerCoordinates` and a valid `wgs84Extent` polygon in GDAL 3.8.4 and
3.13.0dev. With the latter, [`_determine_bounds`](../../src/planetarble/tiling/pmtiles.py)
returned `[-180, -85.0511, 180, 85.0511]`. It looks for objects with
`lon` and `lat`. The current [bounds tests](../../tests/unit/tiling/test_pmtiles_options.py)
exercise those objects and a fallback, omitting the polygon.

1. Add a failing fixture with both fields. Expect `[139.7, 35.7, 139.8, 35.8]`
   and midpoint `[139.75, 35.75]`. Repeat with a projected EPSG:3857 raster.
   Prefer the WGS84 polygon, transform source coordinates only with a known
   CRS, and clamp latitude to Web Mercator. Preserve explicit `global`.
   Test antimeridian crossings separately and report ambiguous extents.
2. Share the existing [center helpers](../../src/planetarble/tiling/mbtiles.py)
   and [header repair](../../src/planetarble/packaging/manager.py) across
   conversion paths. Prefer a validated region center, then a valid declared
   center, then the bounds midpoint. Clamp zoom to the actual pyramid.
   Extend the [east-longitude regression](../../tests/unit/packaging/test_pmtiles_header_center.py)
   to the standalone and overlay paths.
3. Have [`serve`](../../src/planetarble/cli/serve.py) and the
   [viewer](../../src/planetarble/viewer/index.html) honor an explicit URL
   view first, then archive metadata. Test a second region outside Japan so
   the hard-coded Tokyo fallback cannot mask a failure. Pass through the
   actual tile size for 256 and 512 px archives via build metadata, with a
   decoded tile as a fallback for older archives. Check both in MapLibre.

## 2. Verify before publishing

[`tiling pmtiles`](../../src/planetarble/cli/tiling.py) already verifies both
backends, but the manager removes an existing destination before building.
[`package`](../../src/planetarble/cli/package.py) checks
[`_is_valid_pmtiles`](../../src/planetarble/cli/checks.py) on reuse, then
publishes fresh conversions after a header edit without a final verification.
[`build`](../../src/planetarble/overlay/executor.py) converts straight into
the distribution directory.

- First inject failures at conversion, header edit, verification and copy.
  Assert a nonzero exit, unchanged previous files and no successful reuse
  of a partially published bundle. Include a missing verifier and a missing
  distribution copy with valid files still in the tiling directory.
- Stage each run in a unique sibling directory on the destination filesystem.
  Keep the final basename there since Cosmotiler derives the XYZ metadata
  name from it. Finish edits and clustering, run `pmtiles verify`, inspect
  header and metadata, and decode representative tiles before replacement.
  Check zoom, type, bounds, center, name and attribution against the plan.
- Use atomic replacement for one archive. For bundles, stage TileJSON,
  per-archive credits and manifest together, keep the prior generation for
  rollback and publish a completion record last. A restart must repair
  missing distribution files without retiling. Preserve existing public paths.

## 3. Give BMNG a recipe that reflects the pixels

The [NASA panels](../../configs/base/assets.yaml) already include topography
and bathymetry. [`process`](../../src/planetarble/cli/process.py) also prepares
GEBCO hillshade and extracts Natural Earth assets, then calls
`create_cog(normalized)`. [`tile`](../../src/planetarble/cli/tile.py) selects
`*_normalized_cog.tif`. Packaging describes a GEBCO and Natural Earth
composite. The [global profile](../../configs/profiles/bmng-global-z8.yaml)
also enables an ETOPO download and names the tileset “Planetarble HLS Mosaic”.

- Trace a tiny two-color land/sea fixture from source selection through
  packaging. Record the actual raster path, contributing asset IDs, versions
  and transforms. Separate acquired assets from contributors to the output.
  Derive embedded attribution, TileJSON and credits from that same record.
- Ship an explicit NASA-only recipe first. Preserve the current normalized
  pixels and use the catalog credit. Gate downloads in
  [`acquire`](../../src/planetarble/cli/acquire.py) as well as processing.
  Simply disabling `ocean.enabled` still leaves GEBCO and Natural Earth in
  the legacy branch. Keep auxiliary outputs available on request. Update
  both READMEs and the profile together.
- Treat custom ocean relief as a separate opt-in recipe. Require a real
  mask and a named composite output. Varying hillshade must affect ocean
  pixels only. Inspect coastal seams and double shading before enabling it.
  Carry the actual dataset year through the credits.

## 4. Make Cosmotiler a predictable optional backend

There are two independent choices. `tile` uses `processing.mbtiles_tiler`
to produce MBTiles. Its [manager](../../src/planetarble/tiling/manager.py)
can select gdal2mbtiles, GDAL + Pillow or GDAL translation.
`tiling pmtiles --tiler` chooses GDAL → XYZ → MBTiles → PMTiles or
`cosmotiler imagery` → PMTiles. Today `auto` excludes Cosmotiler in dry runs,
and constructing the PMTiles manager creates directories even in preview.

Resolve one plan before writing files. Include the executable, input
properties, effective resampling at each level, tile size, quality, metadata,
scratch location and reason for the selection. Apply these proposed rules.

| Request | Decision |
| --- | --- |
| No `--tiler` | Keep GDAL. Check the required tools for this route. |
| `auto` | Start with north-up, 8-bit RGB/RGBA GeoTIFFs in EPSG:4326 or EPSG:3857 with tested compression, masks and options. Otherwise explain the GDAL choice. |
| Explicit Cosmotiler | Fail early on a missing binary or unsupported request. Suggest the exact compatible options. |
| Any route after rendering starts | Surface errors, keep the last good output and avoid an unannounced second full build. |

- Check the selected toolchain before rendering. Pin the Rust revision in
  integration tests and expose supported imagery options in a machine-readable
  Cosmotiler capability query. A PATH match alone cannot guarantee support for
  `--webp-method 2`. Keep the local checkout path out of the runtime defaults.
- Preserve explicit kernels. The [adapter](../../src/planetarble/tiling/pmtiles.py)
  maps even `lanczos` and the default `cubic` to `bilinear`. Rust supports
  nearest and bilinear at maximum zoom and alpha-weighted 2 × 2 reduction
  below it. Keep implicit cubic for GDAL and `auto`. For explicit Cosmotiler
  with no kernel, document bilinear. Report the GDAL serial retry's kernel.
- Cover `--name`, `--bounds-mode global`, `--cluster` and
  `--no-deduplication`, which the direct branch ignores today. Implement
  supported metadata edits before verification. Route or reject unsupported
  options. Likewise reject a non-default GDAL tile size until it is wired.
  Validate zoom, quality and size before allocation.
- Extend [CLI tests](../../tests/unit/cli/test_pmtiles_command.py) and
  [adapter tests](../../tests/unit/tiling/test_pmtiles_manager.py) with
  identical preview/live decisions, no preview writes, missing tools, VRT,
  unknown CRS, supported RGB/RGBA GeoTIFFs and explicit Lanczos. Update
  [the operator guide](pmtiles_tiling.md) and review intentional CLI golden changes.

**Rust work needed for trustworthy streaming.** In
[`TiledGeoTiff::get_chunk`](https://github.com/yuiseki/cosmotiler/blob/05290f6/src/raster/geotiff.rs),
file, decode and conversion errors become `None`, also used for absent
samples. Corrupt one compressed block in an otherwise readable test TIFF.
Require failure with file and block context, while valid nodata still skips
empty tiles. Propagate failures through sampling and rendering. In Python,
also fail on a failed `ReadAsArray` in the parallel tiler.

Extend [`tests/raster.rs`](https://github.com/yuiseki/cosmotiler/blob/05290f6/tests/raster.rs)
with a multi-block image exceeding the effective 1 MiB cache floor. The
existing 64 × 32 RGB fixture expands to only 8 KiB of RGBA. Assert eviction and
identical decoded PNGs in memory and streaming modes. Keep Float32 outside
automatic selection until a shared scale prevents per-block brightness shifts.

## 5. Reduce SQLite work when building overviews

[`parallel.py`](../../src/planetarble/tiling/parallel.py) reads eight child
rows per batch. Its unique index orders keys by zoom, column, row. A probe
with SQLite 3.45.1 in memory used the production range query, a full z8 grid
of 65,536 one-byte tiles, 32 batches and a progress callback every 100 VM
instructions. Both runs returned 65,536 rows.

| Unique index order | Indexed search terms | Approximate SQLite VM instructions |
| --- | --- | ---: |
| Zoom, column, row | Zoom | 11,829,600 |
| Zoom, row, column | Zoom and row range | 459,200 |

This measures query work only. First test swapping the last two index
columns while retaining coordinate uniqueness. Compare with batching by
column using the existing index. Include index construction, sparse areas,
merge, random lookup and conversion costs. Compare decoded tiles by XYZ,
including missing children and TMS row inversion. Accept the simpler change
if the full build improves without a downstream regression.

## 6. Pilot direct distribution from NASA panels

[`run_imagery`](https://github.com/yuiseki/cosmotiler/blob/05290f6/src/main.rs)
already accepts multiple inputs. Prototype repeated `--input` on
`tiling pmtiles --tiler cosmotiler` with an explicit output name for a
panel set. Preserve the single-input filename. Extract the distribution
writer from `package` so this route can produce TileJSON and credits using
steps 2–3 without a round trip through MBTiles. Start with one normalized
raster, then pass the complete, ordered A1–D2 set for the NASA-only recipe.
This could eliminate the global mosaic, normalized copy, COG and intermediate
tile archives. Keep the processed raster route available.

1. Compare a synthetic continuous gradient with the same image split into
   panels. Inspect a strip across every seam, the dateline, missing panels,
   transparent edges and overlapping inputs. The Rust
   [mosaic sampler](https://github.com/yuiseki/cosmotiler/blob/05290f6/src/raster/grid.rs)
   takes the first visible sample. Test interpolation across file boundaries
   before relying on it. Reject incomplete panel sets before rendering.
2. Benchmark one change at a time. Compare GDAL and Cosmotiler on one input
   with bilinear sampling, then single-file and panel inputs in Rust.
   Record the distinct overview filters. Separately compare WebP methods
   2 and 4 and forced streaming via `--spill-memory`. This flag budgets the
   input cache only. Profile lock contention and repeated block decodes
   before changing the Rust cache.
3. Keep the pilot opt-in. If a seam, coverage gap or metadata mismatch
   remains, use the normalized raster and retain the failing fixture.

### Evidence required for promotion

| Case | Check |
| --- | --- |
| Opaque global z0–5 | Exactly 1,365 addressed tiles, correct orientation and corners, all sampled tiles decodable. |
| Regional z11 only and partial alpha | Correct extent and opening view, no opaque holes, expected XYZ coverage and no swapped rows. |
| BMNG z0–8 | Expect 87,381 addressed tiles for opaque global coverage. Compare 256 px WebP at quality 82. Evaluate 512 px separately. Inspect coasts, ocean, high latitudes and panel seams. |

Start with generated fixtures in CI. Add a dedicated integration job with
pinned Cosmotiler, go-pmtiles, GDAL ≥ 3.11 and mb-util. Preserve the existing
no-GDAL jobs. Compare exact pixels for equivalent lossless paths. For lossy
paths report visible-pixel error and difference images against a lossless
reference, then have the operator review the fixed views.

For operator-run real builds, use
`systemd-run --user --scope -q -p MemoryMax=8G -p MemorySwapMax=0 -p CPUQuota=400% -- <command>`.
Record input hashes, tool revisions, effective options, thread counts and
cache state. Time both the tiling stage and the whole release from local
panels through verification. Use three matched runs and report median wall
time, CPU time, peak memory, peak scratch bytes and output bytes.

Promote the pilot only if the full release takes at least 20% less time
or needs 50% less scratch space. In either case require no quality regression,
at most 5% archive growth and at most 5% slowdown. These thresholds are proposals.

## 7. Reuse only artifacts that still match their inputs

Start with [`tile`](../../src/planetarble/cli/tile.py), where a nonempty
MBTiles can survive a change of quality, source or minimum zoom at the same
output path. Extend the contributor record with a stable digest of the
effective recipe, inputs and tools. Explain reuse and invalidation in preview.
Treat missing records as unverified and preserve `--force`.

Apply the same rule to the overlay executor's `base_webp.mbtiles` and ordered
[overlay stacks](../../src/planetarble/overlay/orchestrator.py). Rebuild the
changed footprint and later stacks that depend on it, including the previous
footprint when a boundary moves. Repackage once. Test two overlapping areas
and a third disjoint one. The third source should be reused, removed imagery
must disappear, and tile contents and credits must match a clean rebuild.

## Implementation notes · 2026-12-27

The [operator guide](pmtiles_tiling.md) covers backend selection, the
NASA-only pilot and cache invalidation. Production-scale promotion remains
open. Keep the pilot opt-in.

- Steps 1–2. The viewer uses the archive view unless the URL overrides it.
  Conversion paths restore the MBTiles center, verify archives, and sample
  raster tiles at the zoom endpoints. Outputs are staged on the destination
  filesystem. Ordinary replacement failures restore previous files. A power
  failure during multiple renames can still interrupt a bundle update.
- Step 3. The global profile selects NASA imagery only. Auxiliary files remain
  available for legacy configurations. Custom ocean blending and a full
  per-pixel provenance pipeline are outside this release.
- Step 4. Cosmotiler already records chunk errors in the reviewed newer
  checkout (26e8303). Planetarble checks imagery usage for WebP support
  pending [structured capabilities](https://github.com/yuiseki/cosmotiler/issues/13).
- Step 5. On a synthetic 2048 × 2048 RGB raster, six interleaved runs with
  four workers, 32 px PNG tiles and z0–6 gave identical coordinate and tile
  byte digests for 5,461 tiles. Median MBTiles build times were 0.9810 s
  (column first) and 0.8917 s (row first). The ranges overlap. This small
  test excludes conversion, merging and publication.
- Step 6. Eight synthetic EPSG:4326 panels with distinct gray levels passed
  generation and verification at z0–1. A uniform-color case triggered a
  [verification failure](https://github.com/yuiseki/cosmotiler/issues/14).
  A synthetic EPSG:3857 input also passed automatic selection and 512 px
  WebP generation. Real panel seams, memory and comparative costs still
  require the operator-run checks above.
- Step 7. A three-source test moved a tile, compared the resulting stacks
  against a clean rebuild, and checked reuse of a disjoint stack. Source
  acquisition, final merging and distribution are still performed.
