"""The package subcommand: PMTiles, TileJSON and the distribution bundle."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from planetarble.config import PipelineConfig, load_config
from planetarble.core import reuse
from planetarble.core.models import TileMetadata
from planetarble.logging import get_logger, log_skip
from planetarble.packaging import PackagingManager
from planetarble.packaging.manager import stage_release
from planetarble.tiling.mbtiles import center_at, default_center

from .checks import (
    _find_hls_plan_region,
    _is_valid_pmtiles,
    _is_valid_tilejson,
    _read_mbtiles_metadata,
    _resolve_config_path,
    _resolve_hls_scene_manifest_path,
)

LOGGER = get_logger(__name__)


def _handle_package(args: argparse.Namespace) -> int:
    config_path = _resolve_config_path(args.config)
    cfg = load_config(config_path)

    region_center = None
    if args.plan_region is not None:
        region = _find_hls_plan_region(cfg, args.plan_region)
        if region is None:
            raise SystemExit(f"Unknown HLS plan region: {args.plan_region}")
        region_center = region.center

    tiling_dir = (cfg.output_dir / "tiling").resolve()
    if not tiling_dir.exists():
        raise SystemExit(f"Tiling directory not found: {tiling_dir}")
    if args.input is not None:
        mbtiles_path = args.input.resolve()
        if not mbtiles_path.exists():
            raise SystemExit(f"MBTiles archive not found: {mbtiles_path}")
    else:
        mbtiles_candidates = sorted(
            tiling_dir.glob(f"planet_{cfg.processing.gebco_year}_{cfg.processing.max_zoom}z.mbtiles")
        )
        if not mbtiles_candidates:
            raise SystemExit("No MBTiles archive found; run the tile stage first")
        mbtiles_path = mbtiles_candidates[0]

    pmtiles_name = args.pmtiles_name or f"planet_{cfg.processing.gebco_year}_{cfg.processing.max_zoom}z.pmtiles"
    if Path(pmtiles_name).name != pmtiles_name or not pmtiles_name.endswith(".pmtiles"):
        raise SystemExit("--pmtiles-name requires a filename ending in .pmtiles")
    pmtiles_destination = tiling_dir / pmtiles_name
    tilejson_destination = pmtiles_destination.with_suffix(".tilejson.json")
    dist = cfg.output_dir / "distribution" / pmtiles_name
    manifest = cfg.output_dir / "MANIFEST.json"
    scenes = _resolve_hls_scene_manifest_path(cfg, args.plan_region)
    key = reuse.recipe(mbtiles_path, reuse.stamp(mbtiles_path), asdict(cfg), args.plan_region,
                       [reuse.stamp(f) for f in (manifest, scenes) if f.is_file()])
    if (
        not args.force
        and reuse.matches(pmtiles_destination, key)
        and _is_valid_pmtiles(pmtiles_destination)
        and _is_valid_tilejson(tilejson_destination)
        and _is_valid_pmtiles(dist)
        and _is_valid_tilejson(dist.with_suffix(".tilejson.json"))
        and dist.with_suffix(".LICENSE_AND_CREDITS.txt").is_file()
        and (not manifest.exists() or (dist.parent / manifest.name).is_file())
    ):
        log_skip(
            LOGGER,
            phase="package",
            reason="valid PMTiles and TileJSON",
            extra={"pmtiles": str(pmtiles_destination), "tilejson": str(tilejson_destination)},
        )
        return 0

    packaging = PackagingManager(dry_run=args.dry_run)
    with stage_release(pmtiles_destination, args.dry_run) as staged:
        pmtiles_path = packaging.convert_to_pmtiles(mbtiles_path, destination=staged)

        tile_source = (cfg.processing.tile_source or cfg.modis.tile_source or "bmng").lower()

        if tile_source == "modis":
            imagery_label = f"MODIS MCD43A4 ({cfg.modis.doy or 'unknown date'})"
            imagery_attribution = "Imagery: NASA MODIS MCD43A4 (LP DAAC)."
        elif tile_source == "viirs":
            product = cfg.viirs.product or "VNP09GA"
            imagery_label = f"VIIRS Corrected Reflectance ({product} {cfg.viirs.date or 'daily'})"
            imagery_attribution = "Imagery: NASA VIIRS Corrected Reflectance (LP DAAC)."
        elif tile_source == "copernicus":
            imagery_label = "Copernicus Sentinel-2 Level-2A"
            imagery_attribution = "Imagery: Copernicus Sentinel-2 (European Space Agency)."
        elif tile_source == "sentinel2":
            imagery_label = "Sentinel-2 L2A (Microsoft Planetary Computer)"
            imagery_attribution = "Imagery: Copernicus Sentinel-2 (European Space Agency)."
        elif tile_source == "gsi_orthophotos":
            imagery_label = "GSI Seamless Orthophoto"
            imagery_attribution = "Imagery: Geospatial Information Authority of Japan (GSI) Seamless Orthophotography."
        elif tile_source == "hls":
            imagery_label = "Harmonized Landsat and Sentinel-2 (HLS) v2"
            imagery_attribution = "Imagery: HLS v2.0 (NASA/USGS)."
            landsat_fallback = _hls_used_landsat_fallback(cfg, args.plan_region)
            if landsat_fallback:
                # the mosaic filled cloud gaps from the Landsat fallback collection
                imagery_attribution += " Landsat imagery courtesy of the U.S. Geological Survey."
        else:
            imagery_label = "NASA Blue Marble Next Generation (2004)"
            imagery_attribution = "Imagery: NASA Blue Marble (2004)."

        mbtiles_meta = _read_mbtiles_metadata(mbtiles_path)
        raw_bounds = mbtiles_meta.get("bounds")
        if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) == 4:
            bounds: tuple[float, float, float, float] = (
                float(raw_bounds[0]),
                float(raw_bounds[1]),
                float(raw_bounds[2]),
                float(raw_bounds[3]),
            )
        else:
            bounds = (-180.0, -85.0511, 180.0, 85.0511)
        minzoom = int(mbtiles_meta.get("minzoom") or 0)
        maxzoom = int(mbtiles_meta.get("maxzoom", cfg.processing.max_zoom))
        if mbtiles_meta.get("center"):
            lon, lat, zoom = mbtiles_meta["center"]
            center = center_at((lon, lat), bounds, min(maxzoom, max(minzoom, int(zoom))))
        else:
            # MBTiles from before the tile stage wrote a center: open on the middle
            # of the bounds, at a zoom that has tiles (z2 for a global build).
            center = default_center(bounds, minzoom, maxzoom)
        if region_center is not None:
            # the plan region names its own view: tokyo_land's bounds reach
            # Ogasawara and put their middle in the open sea
            try:
                center = center_at(region_center, bounds, int(center[2]))
            except ValueError as exc:
                raise SystemExit(f"{args.plan_region}: {exc}") from None
        tile_format = str(mbtiles_meta.get("format") or cfg.processing.tile_format)

        description = f"Basemap composed from {imagery_label}."
        attribution = imagery_attribution
        if tile_source == "bmng":
            attribution = "Imagery: NASA Blue Marble (2004). Image courtesy NASA Earth Observatory."

        packaging.set_header_center(pmtiles_path, center)

        metadata = TileMetadata(
            name=f"Planetarble {cfg.processing.gebco_year}",
            description=description,
            version=str(cfg.processing.gebco_year),
            bounds=bounds,
            center=center,
            minzoom=minzoom,
            maxzoom=maxzoom,
            attribution=attribution,
            format=tile_format,
        )
        packaging.set_metadata(pmtiles_path, metadata.name, attribution)
        packaging.verify(pmtiles_path)
        packaging.check_samples(pmtiles_path, mbtiles_path)
        tilejson_path = packaging.generate_tilejson(pmtiles_path, metadata)

        manifest_path = (cfg.output_dir / "MANIFEST.json").resolve()
        imagery_line = {
            "modis": "- MODIS MCD43A4 BRDF-Corrected Reflectance (NASA LP DAAC).",
            "viirs": "- VIIRS Corrected Reflectance (VNP09GA, NASA LP DAAC).",
            "copernicus": "- Copernicus Sentinel-2 Level-2A (European Space Agency).",
            "sentinel2": "- Copernicus Sentinel-2 Level-2A via Microsoft Planetary Computer.",
            "gsi_orthophotos": "- Geospatial Information Authority of Japan Seamless Orthophotography.",
            "hls": "- NASA/USGS Harmonized Landsat and Sentinel-2 (HLS) v2.0 via Microsoft Planetary Computer.",
        }.get(tile_source, "- NASA Blue Marble Next Generation (2004).")
        if tile_source == "hls" and landsat_fallback:
            imagery_line += "\n- USGS Landsat Collection 2 Level-2 surface reflectance (cloud-gap fallback)."

        license_text = f"Planetarble Distribution\n\nData Sources:\n{imagery_line}\n\nAttribution:\n{attribution}"
        package_dir = packaging.create_distribution_package(
            pmtiles_path,
            tilejson_path=tilejson_path,
            manifest_path=manifest_path,
            license_text=license_text,
            destination=cfg.output_dir / "distribution",
        )

    if not args.dry_run and pmtiles_destination.exists():
        reuse.record(pmtiles_destination, key)
    LOGGER.info("packaging outputs", extra={
        "mbtiles": str(mbtiles_path),
        "pmtiles": str(pmtiles_destination),
        "tilejson": str(tilejson_destination),
        "distribution": str(package_dir),
    })
    return 0


def _hls_used_landsat_fallback(cfg: PipelineConfig, plan_region: Optional[str]) -> bool:
    """Whether the HLS mosaic drew any scene from the Landsat fallback.

    The scene manifest records what the mosaic used; the config only says
    what it was allowed to use, and the 2026-01 Kanto mosaics used no
    fallback scene although their profile allowed one. Without a manifest
    the config decides, so a fallback that may have been used is credited.
    """
    manifest_path = _resolve_hls_scene_manifest_path(cfg, plan_region)
    try:
        scenes = json.loads(manifest_path.read_text(encoding="utf-8")).get("scenes") or []
    except (OSError, ValueError, AttributeError):
        LOGGER.warning(
            "no readable HLS scene manifest; crediting the configured Landsat fallback",
            extra={"manifest": str(manifest_path)},
        )
        return "landsat-c2-l2" in cfg.hls.fallback_collections
    return any(isinstance(scene, dict) and scene.get("collection_id") == "landsat-c2-l2" for scene in scenes)


def register_package(subcommands: argparse._SubParsersAction) -> None:
    package = subcommands.add_parser("package", help="Create PMTiles distribution")
    package.set_defaults(handler=_handle_package)
    package.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to pipeline configuration file (YAML or JSON)",
    )
    package.add_argument(
        "--pmtiles-name",
        type=str,
        default=None,
        help="Filename for the PMTiles archive (defaults to planet_<year>_<max_zoom_level>z.pmtiles)",
    )
    package.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Path to an MBTiles archive to package (defaults to the latest tiling output)",
    )
    package.add_argument(
        "--plan-region",
        type=str,
        default=None,
        help="HLS plan region whose configured center the archive opens on",
    )
    package.add_argument(
        "--dry-run",
        action="store_true",
        help="Print packaging commands without executing",
    )
    package.add_argument(
        "--force",
        action="store_true",
        help="Regenerate PMTiles even if output exists",
    )
