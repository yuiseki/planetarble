"""PMTiles-oriented tiling helpers built on GDAL, mb-util, and go-pmtiles."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Tuple

from planetarble.core.models import ProcessingConfig
from planetarble.logging import get_logger

from .manager import TileCommandError, TileRunner
from .parallel import _mercator_to_wgs84

LOGGER = get_logger(__name__)


@dataclass
class PmtilesMetadata:
    """Metadata payload written for mb-util consumption."""

    name: str
    format: str
    minzoom: int
    maxzoom: int
    bounds: Tuple[float, float, float, float]
    center: Tuple[float, float, int]
    attribution: str

    def to_json(self) -> Dict[str, str]:
        bounds_values = ",".join(f"{value:.6f}" for value in self.bounds)
        center_values = ",".join(
            [f"{self.center[0]:.6f}", f"{self.center[1]:.6f}", str(self.center[2])]
        )
        return {
            "name": self.name,
            "format": self.format,
            "minzoom": str(self.minzoom),
            "maxzoom": str(self.maxzoom),
            "bounds": bounds_values,
            "center": center_values,
            "attribution": self.attribution,
        }


class PmtilesTilingManager:
    """Orchestrate raster → XYZ → MBTiles → PMTiles conversion."""

    def __init__(
        self,
        config: ProcessingConfig,
        *,
        temp_dir: Path,
        output_dir: Path,
        dry_run: bool = False,
    ) -> None:
        self._config = config
        self._temp_dir = temp_dir
        self._output_dir = output_dir
        self._dry_run = dry_run
        self._runner = TileRunner(dry_run=dry_run)
        if not dry_run:
            self._temp_dir.mkdir(parents=True, exist_ok=True)
            self._output_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------------
    # XYZ pyramid generation
    # ---------------------------------------------------------------------
    def build_zxy(
        self,
        source_path: Path,
        *,
        min_zoom: int,
        max_zoom: int,
        tile_format: str,
        quality: int,
        resampling: str,
    ) -> Path:
        """Materialize a WebMercator XYZ tile pyramid via ``gdal raster tile``."""

        zxy_dir = self._temp_dir / f"{source_path.stem}_{min_zoom}-{max_zoom}_zxy"
        if zxy_dir.exists() and not self._dry_run:
            shutil.rmtree(zxy_dir)
        if not self._dry_run:
            zxy_dir.mkdir(parents=True, exist_ok=True)

        gdal_format = _gdal_tile_format(tile_format)
        command = [
            "gdal",
            "raster",
            "tile",
            "-i",
            str(source_path),
            "-o",
            str(zxy_dir),
            "--tiling-scheme",
            "WebMercatorQuad",
            "--convention",
            "xyz",
            "--min-zoom",
            str(min_zoom),
            "--max-zoom",
            str(max_zoom),
            "-f",
            gdal_format,
            "-r",
            resampling,
            "--overview-resampling",
            resampling,
            "--config",
            "GDAL_NUM_THREADS",
            self._config.gdal_num_threads,
            "--config",
            "GDAL_CACHEMAX",
            self._config.gdal_cachemax,
        ]
        if gdal_format in {"JPEG", "WEBP"}:
            command.extend(["--co", f"QUALITY={quality}"])

        start = time.perf_counter()
        try:
            self._runner.run(command, description="build XYZ tiles via gdal raster tile")
        except TileCommandError:
            # gdal raster tile defaults to -j ALL_CPUS; at high zoom the WEBP
            # overview generation can hit a read/write race ("file exists but
            # cannot be opened with WEBP driver"). Retry once serially
            # (--num-threads 1), which removes the race; also fall back to
            # bilinear resampling, which is the most robust kernel.
            LOGGER.warning(
                "gdal raster tile failed; retrying serially with --num-threads 1"
            )
            fallback = command[:]
            _replace_resampling(fallback, "bilinear")
            fallback.extend(["--num-threads", "1"])
            self._runner.run(
                fallback,
                description="build XYZ tiles via gdal raster tile (serial retry)",
            )
        duration = time.perf_counter() - start
        LOGGER.debug("gdal raster tile finished", extra={"duration_s": f"{duration:.2f}"})
        return zxy_dir

    # ---------------------------------------------------------------------
    # Optional direct PMTiles generation via cosmotiler CLI
    # ---------------------------------------------------------------------
    def has_cosmotiler(self, *, webp: bool = False) -> bool:
        """Probe imagery usage until a structured capabilities query is available."""
        binary = shutil.which("cosmotiler")
        if not binary:
            return False
        if not webp:
            return True
        try:
            result = subprocess.run([binary, "imagery"], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return "--webp-method" in result.stdout + result.stderr

    def check_tools(self, *, direct: bool, auto_bounds: bool) -> None:
        required = ["pmtiles"]
        if not direct:
            required.extend(["gdal", "mb-util"])
            if auto_bounds:
                required.append("gdalinfo")
        missing = [tool for tool in required if not shutil.which(tool)]
        if missing:
            message = "Missing required tools: " + ", ".join(missing)
            if not self._dry_run:
                raise TileCommandError(message)
            LOGGER.warning(message)

    def build_pmtiles_cosmotiler(
        self,
        source_path: Path,
        *,
        destination: Path,
        min_zoom: int,
        max_zoom: int,
        tile_format: str,
        quality: int,
        resampling: str,
        tile_size: int = 256,
        webp_method: int = 2,
        additional_inputs: tuple[Path, ...] = (),
        attribution: str = "",
        center: Tuple[float, float, int] | None = None,
        spill_memory: str | None = None,
    ) -> Path:
        """Build a Web Mercator PMTiles archive directly via the optional ``cosmotiler`` CLI."""
        cosmotiler_bin = shutil.which("cosmotiler")
        if cosmotiler_bin is None:
            raise TileCommandError("cosmotiler CLI not found in PATH")

        if destination.exists() and not self._dry_run:
            destination.unlink()

        cache_dir = self._temp_dir / "cosmotiler_cache"
        if not self._dry_run:
            cache_dir.mkdir(parents=True, exist_ok=True)

        fmt = _metadata_format(tile_format)
        cosmo_resampling = "nearest" if resampling.lower() in {"nearest", "near"} else "bilinear"

        command = [
            cosmotiler_bin,
            "imagery",
            str(source_path),
            *map(str, additional_inputs),
            str(destination),
            "--projection",
            "mercator",
            "--min-zoom",
            str(min_zoom),
            "--max-zoom",
            str(max_zoom),
            "--format",
            fmt,
            "--tile-size",
            str(tile_size),
            "--resampling",
            cosmo_resampling,
            "--cache",
            str(cache_dir),
        ]
        if fmt in {"webp", "jpg"}:
            command.extend(["--quality", str(quality)])
        if fmt == "webp":
            command.extend(["--webp-method", str(webp_method)])
        if attribution:
            command.extend(["--attribution", attribution])
        if center is not None:
            command.extend(["--center", f"{center[0]},{center[1]},{center[2]}"])
        if spill_memory:
            command.extend(["--spill-memory", spill_memory])

        self._runner.run(command, description="build PMTiles directly via cosmotiler")
        return destination

    # ---------------------------------------------------------------------
    # MBTiles packaging
    # ---------------------------------------------------------------------
    def pack_mbtiles(
        self,
        zxy_dir: Path,
        *,
        source_path: Path,
        tile_format: str,
        min_zoom: int,
        max_zoom: int,
        name: str,
        attribution: str,
        bounds_mode: str = "auto",
    ) -> Path:
        """Pack a directory of XYZ tiles into an MBTiles archive."""

        metadata = self._build_metadata(
            source_path,
            tile_format=tile_format,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            name=name,
            attribution=attribution,
            bounds_mode=bounds_mode,
        )
        metadata_path = zxy_dir / "metadata.json"
        if not self._dry_run:
            metadata_path.write_text(json.dumps(metadata.to_json()), encoding="utf-8")

        image_format = _metadata_format(tile_format)
        mbtiles_path = self._temp_dir / f"{source_path.stem}_{min_zoom}-{max_zoom}.mbtiles"
        if mbtiles_path.exists() and not self._dry_run:
            mbtiles_path.unlink()

        command = [
            "mb-util",
            str(zxy_dir),
            str(mbtiles_path),
            "--scheme=xyz",
            f"--image_format={image_format}",
        ]
        self._runner.run(command, description="package XYZ tiles into MBTiles")
        return mbtiles_path

    # ---------------------------------------------------------------------
    # PMTiles conversion + verification
    # ---------------------------------------------------------------------
    def convert_pmtiles(
        self,
        mbtiles_path: Path,
        *,
        destination: Path | None = None,
        deduplicate: bool = True,
        cluster: bool = False,
    ) -> Path:
        """Convert MBTiles into PMTiles via go-pmtiles CLI."""

        pmtiles_path = destination or (self._output_dir / f"{mbtiles_path.stem}.pmtiles")
        if pmtiles_path.exists() and not self._dry_run:
            pmtiles_path.unlink()

        command = ["pmtiles", "convert", str(mbtiles_path), str(pmtiles_path)]
        if not deduplicate:
            command.append("--no-deduplication")
        self._runner.run(command, description="convert MBTiles to PMTiles")

        if cluster:
            cluster_cmd = ["pmtiles", "cluster", str(pmtiles_path)]
            self._runner.run(cluster_cmd, description="cluster PMTiles directory structure")

        if not self._dry_run and pmtiles_path.is_file() and mbtiles_path.is_file():
            from planetarble.packaging import PackagingManager

            packaging = PackagingManager()
            packaging.restore_center(mbtiles_path.resolve(), pmtiles_path)
            packaging.check_samples(pmtiles_path, mbtiles_path)
        return pmtiles_path

    def verify(self, pmtiles_path: Path) -> None:
        """Run ``pmtiles verify`` on the generated archive."""

        command = ["pmtiles", "verify", str(pmtiles_path)]
        self._runner.run(command, description="verify PMTiles archive")

    def show_header(self, pmtiles_path: Path) -> Dict[str, Any]:
        """Return PMTiles header information using ``pmtiles show``."""

        command = ["pmtiles", "show", str(pmtiles_path), "--header-json"]
        LOGGER.info("tiling step", extra={"description": "inspect PMTiles header", "command": " ".join(command)})
        if self._dry_run:
            return {}
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:  # pragma: no cover - external tool errors
            raise TileCommandError(f"Command failed: {' '.join(command)}") from exc
        return json.loads(result.stdout)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _build_metadata(
        self,
        source_path: Path,
        *,
        tile_format: str,
        min_zoom: int,
        max_zoom: int,
        name: str,
        attribution: str,
        bounds_mode: str,
    ) -> PmtilesMetadata:
        bounds = self._determine_bounds(source_path, mode=bounds_mode)
        center_lon = (bounds[0] + bounds[2]) / 2.0
        center_lat = (bounds[1] + bounds[3]) / 2.0
        center_zoom = max(min_zoom, min(max_zoom, min_zoom + (max_zoom - min_zoom) // 2))
        return PmtilesMetadata(
            name=name,
            format=_metadata_format(tile_format),
            minzoom=min_zoom,
            maxzoom=max_zoom,
            bounds=bounds,
            center=(center_lon, center_lat, center_zoom),
            attribution=attribution,
        )

    def _determine_bounds(self, source_path: Path, *, mode: str) -> Tuple[float, float, float, float]:
        if self._dry_run:
            return (-180.0, -85.0511, 180.0, 85.0511)
        mode_normalized = mode.lower()
        if mode_normalized == "global":
            return (-180.0, -85.0511, 180.0, 85.0511)
        if mode_normalized != "auto":
            raise ValueError(f"Unsupported bounds mode: {mode}")
        command = ["gdalinfo", "-json", str(source_path)]
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:  # pragma: no cover - external tool errors
            raise TileCommandError(f"Command failed: {' '.join(command)}") from exc
        info = json.loads(result.stdout)
        extent = info.get("wgs84Extent") or {}
        if extent.get("type") == "Polygon" and extent.get("coordinates"):
            ring = extent["coordinates"][0]
            if len(ring) >= 4:
                west, east = min(p[0] for p in ring), max(p[0] for p in ring)
                south = max(-85.05112878, min(p[1] for p in ring))
                north = min(85.05112878, max(p[1] for p in ring))
                if -180 <= west < east <= 180 and south < north:
                    if 180 < east - west < 359.999:
                        LOGGER.warning("wide extent may cross the antimeridian")
                    return (west, south, east, north)
        corners = info.get("cornerCoordinates") or {}
        epsg = (info.get("stac") or {}).get("proj:epsg")
        coords = []
        for key in ("upperLeft", "upperRight", "lowerRight", "lowerLeft"):
            value = corners.get(key)
            if isinstance(value, dict) and {"lon", "lat"} <= set(value.keys()):
                coords.append((float(value["lon"]), float(value["lat"])))
            elif isinstance(value, list) and len(value) >= 2 and epsg in (4326, 3857):
                x, y = float(value[0]), float(value[1])
                coords.append(_mercator_to_wgs84(x, y) if epsg == 3857 else (x, y))
        if not coords:
            LOGGER.warning("corner coordinates missing; defaulting to global bounds")
            return (-180.0, -85.0511, 180.0, 85.0511)
        lons = [lon for lon, _ in coords]
        lats = [lat for _, lat in coords]
        return (min(lons), max(-85.05112878, min(lats)), max(lons), min(85.05112878, max(lats)))


def _metadata_format(tile_format: str) -> str:
    fmt = tile_format.lower()
    return "jpg" if fmt in {"jpeg", "jpg"} else fmt


def _gdal_tile_format(tile_format: str) -> str:
    fmt = tile_format.upper()
    if fmt in {"JPG", "JPEG"}:
        return "JPEG"
    if fmt == "WEBP":
        return "WEBP"
    if fmt == "PNG":
        return "PNG"
    raise ValueError(f"Unsupported tile format for gdal raster tile: {tile_format}")


def _replace_resampling(command: Iterable[str], resampling: str) -> None:
    mapping = {"-r", "--overview-resampling"}
    items = list(command)
    for index, value in enumerate(items):
        if value in mapping:
            if index + 1 < len(items):
                items[index + 1] = resampling
    # mutate original list in place
    if isinstance(command, list):
        command[:] = items
