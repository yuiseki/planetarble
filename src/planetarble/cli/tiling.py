"""The tiling subcommands: pmtiles, merge-mbtiles, union-mbtiles, stitch-512."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from planetarble.core.models import ProcessingConfig, TileMetadata
from planetarble.logging import get_logger
from planetarble.packaging.manager import PackagingManager, stage_release
from planetarble.tiling import PmtilesTilingManager
from planetarble.tiling.mbtiles import merge_mbtiles, union_mbtiles

LOGGER = get_logger(__name__)


def _compatible_raster(path: Path) -> bool:
    if path.suffix.lower() not in {".tif", ".tiff"}:
        return False
    try:
        info = json.loads(subprocess.check_output(["gdalinfo", "-json", str(path)], timeout=15))
        bands = info["bands"]
        gt = info["geoTransform"]
        layout = info.get("metadata", {}).get("IMAGE_STRUCTURE", {})
        return bool(
            info["driverShortName"] == "GTiff"
            and info["stac"]["proj:epsg"] in (4326, 3857)
            and gt[1] > 0 and gt[5] < 0 and gt[2] == gt[4] == 0
            and layout.get("COMPRESSION", "NONE") in {"NONE", "DEFLATE", "LZW"}
            and layout.get("INTERLEAVE") == "PIXEL"
            and [b["colorInterpretation"] for b in bands] in (
                ["Red", "Green", "Blue"], ["Red", "Green", "Blue", "Alpha"])
            and all(b["type"] == "Byte" and "noDataValue" not in b
                    and ("mask" not in b or "ALPHA" in b["mask"]["flags"]) for b in bands)
        )
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, IndexError, TypeError):
        return False


def _choose_backend(args: argparse.Namespace, available: bool) -> str:
    kernel = args.resampling or ("bilinear" if args.tiler == "cosmotiler" else ProcessingConfig().resampling)
    reason = ""
    if args.tiler == "gdal":
        reason = "GDAL requested"
    elif not available:
        reason = "cosmotiler unavailable or missing required WebP method support"
    elif kernel.lower() not in {"near", "nearest", "bilinear"}:
        reason = f"unsupported --resampling {kernel}, use nearest or bilinear"
    elif args.name or args.cluster or args.no_deduplication or args.bounds_mode == "global":
        reason = "--name, --cluster, --no-deduplication and --bounds-mode global require GDAL"
    elif args.tiler == "auto" and not _compatible_raster(args.input[0]):
        reason = "unconfirmed GeoTIFF compatibility"
    if not reason:
        LOGGER.info("cosmotiler imagery selected, resampling=%s", kernel)
        return "cosmotiler"
    if args.tiler == "cosmotiler":
        raise SystemExit(f"cosmotiler: {reason}")
    if args.tile_size != 256:
        raise SystemExit(f"--tile-size requires cosmotiler ({reason})")
    LOGGER.info("GDAL selected: %s", reason)
    return "gdal"


def _handle_tiling_pmtiles(args: argparse.Namespace) -> int:
    inputs = [p.resolve() for p in args.input]
    if args.output_name and (Path(args.output_name).name != args.output_name or args.output_name == ".."):
        raise SystemExit("--output-name must be a filename stem")
    panels = len(inputs) > 1
    if panels:
        if args.tiler != "cosmotiler" or not args.output_name:
            raise SystemExit("BMNG panels require --tiler cosmotiler and --output-name")
        expected = [f"world.topo.bathy.200408.{letter}{row}_geo.tif" for letter in "ABCD" for row in "12"]
        inputs.sort(key=lambda p: p.name)
        if [p.name for p in inputs] != expected:
            raise SystemExit("Provide each NASA A1–D2 panel once. Missing: " +
                             ", ".join(sorted(set(expected) - {p.name for p in inputs})))
        args.attribution = args.attribution or "Image courtesy NASA Earth Observatory"
    for path in inputs:
        if not path.is_file():
            raise SystemExit(f"Input raster not found: {path}")
    source_path = inputs[0]

    output_dir = args.out.resolve()
    temp_dir = (args.temp_dir or (output_dir / "tmp")).resolve()

    config = ProcessingConfig()
    min_zoom = args.min_zoom if args.min_zoom is not None else config.min_zoom
    max_zoom = args.max_zoom if args.max_zoom is not None else config.max_zoom
    if min_zoom < 0 or max_zoom > 30:
        raise SystemExit("--min-zoom and --max-zoom must be in 0..30")
    if args.quality is not None and not 1 <= args.quality <= 100:
        raise SystemExit("--quality must be in 1..100")
    if args.tile_size not in (256, 512):
        raise SystemExit("--tile-size must be 256 or 512")
    if max_zoom < min_zoom:
        raise SystemExit("--max-zoom must be greater than or equal to --min-zoom")

    tile_format = (args.format or config.tile_format).upper()
    tile_quality = args.quality if args.quality is not None else config.tile_quality
    resampling = args.resampling or config.resampling
    name = args.name or config.tile_name
    attribution = args.attribution or config.tile_attribution
    deduplicate = config.pmtiles_dedup and not args.no_deduplication

    manager = PmtilesTilingManager(
        config,
        temp_dir=temp_dir,
        output_dir=output_dir,
        dry_run=args.dry_run,
    )

    basename = args.output_name or f"{source_path.stem}_{min_zoom}-{max_zoom}"
    pmtiles_destination = output_dir / f"{basename}.pmtiles"
    use_cosmotiler = _choose_backend(
        args, args.tiler != "gdal" and manager.has_cosmotiler(webp=tile_format == "WEBP")
    ) == "cosmotiler"

    manager.check_tools(direct=use_cosmotiler, auto_bounds=args.bounds_mode == "auto")
    with stage_release(pmtiles_destination, args.dry_run) as staged:
        if use_cosmotiler:
            pmtiles_path = manager.build_pmtiles_cosmotiler(
                source_path,
                destination=staged,
                min_zoom=min_zoom,
                max_zoom=max_zoom,
                tile_format=tile_format,
                quality=tile_quality,
                resampling=args.resampling or "bilinear",
                tile_size=args.tile_size,
                additional_inputs=tuple(inputs[1:]),
                center=(0, 0, max(min_zoom, min(2, max_zoom))) if panels else None,
                attribution=attribution,
            )
            manager.verify(pmtiles_path)
            header = manager.show_header(pmtiles_path)
            if header:
                LOGGER.info("pmtiles header", extra=header)
            if panels and not args.dry_run:
                expected_count = sum(4 ** z for z in range(min_zoom, max_zoom + 1))
                # PMTiles v3 stores the addressed count separately from deduplicated entries.
                with staged.open("rb") as archive:
                    archive.seek(72)
                    count = int.from_bytes(archive.read(8), "little")
                if count != expected_count:
                    raise SystemExit(f"Expected {expected_count} addressed tiles for the global mosaic")
                meta = TileMetadata(
                    name=basename, description="NASA Blue Marble Next Generation", version="2004-08",
                    bounds=tuple(header["bounds"]), center=tuple(header["center"]),
                    minzoom=min_zoom, maxzoom=max_zoom, format=tile_format.lower(), attribution=attribution,
                )
                packaging = PackagingManager()
                for z in sorted({min_zoom, max_zoom}):
                    packaging.decode_tile(staged, z, 0, 0)
                packaging.generate_tilejson(staged, meta)
                staged.with_suffix(".LICENSE_AND_CREDITS.txt").write_text(attribution + "\n", encoding="utf-8")
            return 0

        zxy_dir = manager.build_zxy(
            source_path,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            tile_format=tile_format,
            quality=tile_quality,
            resampling=resampling,
        )

        mbtiles_path = manager.pack_mbtiles(
            zxy_dir,
            source_path=source_path,
            tile_format=tile_format,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            name=name,
            attribution=attribution,
            bounds_mode=args.bounds_mode,
        )

        pmtiles_path = manager.convert_pmtiles(
            mbtiles_path,
            destination=staged,
            deduplicate=deduplicate,
            cluster=args.cluster,
        )

        manager.verify(pmtiles_path)
        header = manager.show_header(pmtiles_path)
        if header:
            LOGGER.info("pmtiles header", extra=header)

        if not args.dry_run:
            LOGGER.info(
                "pmtiles build complete",
                extra={
                    "pmtiles": str(pmtiles_destination),
                    "mbtiles": str(mbtiles_path),
                    "zxy_dir": str(zxy_dir),
                },
            )
        return 0


def _handle_merge_mbtiles(args: argparse.Namespace) -> int:
    base = args.base.resolve()
    overlay = args.overlay.resolve()
    out = args.out.resolve()
    merged = merge_mbtiles(base, overlay, destination=out)
    LOGGER.info(
        "mbtiles merge complete",
        extra={"base": str(base), "overlay": str(overlay), "output": str(merged)},
    )
    return 0


def _handle_union_mbtiles(args: argparse.Namespace) -> int:
    import time

    inputs = [p.resolve() for p in args.inputs]
    out = args.out.resolve()
    start = time.monotonic()
    last = [start]

    def _progress(inserted: int) -> None:
        now = time.monotonic()
        if now - last[0] < 30:
            return
        last[0] = now
        elapsed = now - start
        LOGGER.info(
            "mbtiles union progress",
            extra={"inserted": inserted,
                   "tiles_per_s": round(inserted / elapsed) if elapsed else 0,
                   "seconds": round(elapsed, 1)},
        )

    union_mbtiles(inputs, out, chunk_size=args.chunk_size, on_progress=_progress)
    LOGGER.info(
        "mbtiles union complete",
        extra={"inputs": [str(p) for p in inputs], "output": str(out),
               "seconds": round(time.monotonic() - start, 1)},
    )
    return 0


def _handle_stitch_512(args: argparse.Namespace) -> int:
    import time

    from planetarble.tiling.mbtiles import stitch_to_512

    source = args.source.resolve()
    out = args.out.resolve()
    start = time.monotonic()
    last = [start]

    def _progress(written: int) -> None:
        now = time.monotonic()
        if now - last[0] < 30:
            return
        last[0] = now
        elapsed = now - start
        LOGGER.info(
            "stitch-512 progress",
            extra={"out_tiles": written,
                   "tiles_per_s": round(written / elapsed) if elapsed else 0,
                   "seconds": round(elapsed, 1)},
        )

    stitch_to_512(source, out, tile_format=args.format, quality=args.quality,
                  workers=args.workers, shard_dir=args.shard_dir, on_progress=_progress)
    LOGGER.info(
        "stitch-512 complete",
        extra={"source": str(source), "output": str(out),
               "seconds": round(time.monotonic() - start, 1)},
    )
    return 0


def register_tiling(subcommands: argparse._SubParsersAction) -> None:
    tiling = subcommands.add_parser("tiling", help="Advanced tiling utilities")
    tiling_subcommands = tiling.add_subparsers(dest="tiling_command", required=True)

    tiling_pmtiles = tiling_subcommands.add_parser(
        "pmtiles",
        help="Convert a raster into PMTiles via XYZ and MBTiles",
    )
    tiling_pmtiles.set_defaults(handler=_handle_tiling_pmtiles)
    tiling_pmtiles.add_argument("--input", type=Path, action="append", required=True,
                                help="Source raster, repeat for all eight NASA BMNG panels")
    tiling_pmtiles.add_argument("--output-name", help="Output stem, required for multiple inputs")
    tiling_pmtiles.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination directory for PMTiles and intermediate artifacts",
    )
    tiling_pmtiles.add_argument(
        "--min-zoom",
        type=int,
        default=None,
        help="Minimum zoom level (default: config or 0)",
    )
    tiling_pmtiles.add_argument(
        "--max-zoom",
        type=int,
        default=None,
        help="Maximum zoom level",
    )
    tiling_pmtiles.add_argument(
        "--format",
        choices=["png", "jpg", "webp"],
        default=None,
        help="Tile image format",
    )
    tiling_pmtiles.add_argument(
        "--quality",
        type=int,
        default=None,
        help="Compression quality for JPEG/WEBP tiles",
    )
    tiling_pmtiles.add_argument(
        "--resampling",
        default=None,
        help="Resampling kernel for gdal raster tile (default: config value)",
    )
    tiling_pmtiles.add_argument("--name", default=None, help="Human-readable tileset name")
    tiling_pmtiles.add_argument(
        "--attribution",
        default=None,
        help="Attribution string embedded into MBTiles metadata",
    )
    tiling_pmtiles.add_argument(
        "--bounds-mode",
        choices=["auto", "global"],
        default="auto",
        help="Strategy to derive bounds metadata",
    )
    tiling_pmtiles.add_argument(
        "--no-deduplication",
        action="store_true",
        help="Disable PMTiles deduplication during conversion",
    )
    tiling_pmtiles.add_argument(
        "--cluster",
        action="store_true",
        help="Run pmtiles cluster after conversion",
    )
    tiling_pmtiles.add_argument(
        "--tiler",
        choices=["gdal", "cosmotiler", "auto"],
        default="gdal",
        help="Tiling backend: gdal (default), cosmotiler (direct PMTiles CLI), or auto",
    )
    tiling_pmtiles.add_argument(
        "--tile-size",
        type=int,
        default=256,
        help="Tile pixel size for cosmotiler backend (default: 256)",
    )
    tiling_pmtiles.add_argument(
        "--temp-dir",
        type=Path,
        default=None,
        help="Temporary workspace directory (defaults to <out>/tmp)",
    )
    tiling_pmtiles.add_argument(
        "--dry-run",
        action="store_true",
        help="Print commands without executing them",
    )

    tiling_merge = tiling_subcommands.add_parser(
        "merge-mbtiles",
        help="Overlay tiles from one MBTiles archive onto another",
    )
    tiling_merge.set_defaults(handler=_handle_merge_mbtiles)
    tiling_merge.add_argument("--base", type=Path, required=True, help="Base MBTiles archive")
    tiling_merge.add_argument("--overlay", type=Path, required=True, help="Overlay MBTiles archive")
    tiling_merge.add_argument("--out", type=Path, required=True, help="Output MBTiles archive")

    tiling_union = tiling_subcommands.add_parser(
        "union-mbtiles",
        help="Union several MBTiles into one in a single pass (for disjoint Quadrans pieces)",
    )
    tiling_union.set_defaults(handler=_handle_union_mbtiles)
    tiling_union.add_argument("--inputs", type=Path, nargs="+", required=True,
                              help="Input MBTiles archives (pass the LARGEST first — it becomes the copy base)")
    tiling_union.add_argument("--out", type=Path, required=True, help="Output MBTiles archive")
    tiling_union.add_argument("--chunk-size", type=int, default=50_000,
                              help="Rows per commit when appending non-base inputs (bounds journal growth)")

    tiling_stitch = tiling_subcommands.add_parser(
        "stitch-512",
        help="Build a 512px pyramid from a 256px source (output zoom z <- source zoom z+1)",
    )
    tiling_stitch.set_defaults(handler=_handle_stitch_512)
    tiling_stitch.add_argument("--source", type=Path, required=True, help="256px source MBTiles")
    tiling_stitch.add_argument("--out", type=Path, required=True, help="Output 512px MBTiles")
    tiling_stitch.add_argument("--format", default="jpg", help="Output tile format (default jpg)")
    tiling_stitch.add_argument("--quality", type=int, default=90, help="JPEG/WebP quality (default 90)")
    tiling_stitch.add_argument("--workers", type=int, default=1,
                               help="Parallel processes (CPU-bound; shards are unioned at the end)")
    tiling_stitch.add_argument("--shard-dir", type=Path, default=None,
                               help="Dir for worker shards (default: next to --out; put on a separate disk to split shards/output)")
