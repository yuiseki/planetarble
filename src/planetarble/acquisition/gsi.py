"""Download high-resolution orthophotos from GSI (Japan) XYZ tile services."""

from __future__ import annotations

import math
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import requests

from planetarble.logging import get_logger, log_progress

from .transfer import complete

LOGGER = get_logger(__name__)

DEFAULT_TILE_TEMPLATE = "https://cyberjapandata.gsi.go.jp/xyz/seamlessphoto/{z}/{x}/{y}.jpg"
ORTHOPHOTO_TILE_TEMPLATE = "https://cyberjapandata.gsi.go.jp/xyz/ort/{z}/{x}/{y}.jpg"
ORIGIN_SHIFT = 20037508.342789244


class GSIError(RuntimeError):
    """Raised when fetching GSI orthophotos fails."""


@dataclass(frozen=True)
class GSITile:
    z: int
    x: int
    y: int
    url: str
    path: Path
    vrt_path: Path


def fetch_gsi_ortho_clip(
    *,
    lat: float,
    lon: float,
    width_m: float,
    height_m: float,
    bbox: Tuple[float, float, float, float] | None = None,
    output_path: Path,
    zoom: int = 19,
    tile_template: str = DEFAULT_TILE_TEMPLATE,
    cache_dir: Path | None = None,
    rate_limit_seconds: float = 0.1,
    gdal_translate: str = "gdal_translate",
    gdal_buildvrt: str = "gdalbuildvrt",
    gdal_warp: str = "gdalwarp",
    timeout: int = 30,
    dry_run: bool = False,
) -> Dict[str, object]:
    """Download a clipped high-resolution orthophoto from the GSI XYZ tiles."""

    if bbox is None:
        bbox = _bbox_from_point(lat=lat, lon=lon, width_m=width_m, height_m=height_m)
    else:
        bbox = _normalize_bbox(bbox)
    tile_bounds = _tiles_for_bbox(bbox, zoom)
    if not tile_bounds:
        raise GSIError("No tiles intersect the requested area")

    LOGGER.info(
        "gsi fetch request",
        extra={
            "lat": lat,
            "lon": lon,
            "width_m": width_m,
            "height_m": height_m,
            "zoom": zoom,
            "bbox": bbox,
            "tiles": len(tile_bounds),
            "template": tile_template,
        },
    )

    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if dry_run:
        urls = [tile_template.format(z=zoom, x=x, y=y) for z, x, y in tile_bounds]
        summary = {
            "bbox": bbox,
            "tiles": len(urls),
            "urls": urls,
            "output": str(output_path),
        }
        LOGGER.info("gsi dry-run", extra=summary)
        return summary

    if cache_dir is None:
        with tempfile.TemporaryDirectory(prefix="planetarble_gsi_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            tiles = _download_tiles(
                tmp_dir=tmp_dir,
                tile_template=tile_template,
                tile_triplets=tile_bounds,
                timeout=timeout,
                rate_limit_seconds=rate_limit_seconds,
            )
            _georeference_tiles(tiles=tiles, gdal_translate=gdal_translate)
            mosaic_vrt = tmp_dir / "mosaic.vrt"
            _build_mosaic_vrt(tiles=tiles, mosaic_vrt=mosaic_vrt, gdal_buildvrt=gdal_buildvrt)
            _warp_to_output(
                source_vrt=mosaic_vrt,
                bbox=bbox,
                destination=output_path,
                gdal_warp=gdal_warp,
            )
    else:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tiles = _download_tiles(
            tmp_dir=cache_dir,
            tile_template=tile_template,
            tile_triplets=tile_bounds,
            timeout=timeout,
            rate_limit_seconds=rate_limit_seconds,
        )
        _georeference_tiles(tiles=tiles, gdal_translate=gdal_translate)
        mosaic_vrt = cache_dir / "mosaic.vrt"
        _build_mosaic_vrt(tiles=tiles, mosaic_vrt=mosaic_vrt, gdal_buildvrt=gdal_buildvrt)
        _warp_to_output(
            source_vrt=mosaic_vrt,
            bbox=bbox,
            destination=output_path,
            gdal_warp=gdal_warp,
        )

    LOGGER.info(
        "gsi clip complete",
        extra={"output": str(output_path)},
    )

    return {
        "output": str(output_path),
        "bbox": bbox,
        "zoom": zoom,
        "tiles": len(tile_bounds),
    }


def _download_tiles(
    *,
    tmp_dir: Path,
    tile_template: str,
    tile_triplets: Sequence[Tuple[int, int, int]],
    timeout: int,
    rate_limit_seconds: float,
) -> List[GSITile]:
    session = requests.Session()
    tiles: List[GSITile] = []
    total = len(tile_triplets)
    completed = 0
    start_time = time.monotonic()
    progress_interval = 10

    for z, x, y in tile_triplets:
        url = tile_template.format(z=z, x=x, y=y)
        suffix = url.split(".")[-1]
        tile_dir = tmp_dir / str(z) / str(x)
        tile_dir.mkdir(parents=True, exist_ok=True)
        tile_path = tile_dir / f"{y}.{suffix}"
        LOGGER.debug("downloading gsi tile", extra={"url": url, "path": str(tile_path)})
        if tile_path.exists() and tile_path.stat().st_size > 0:
            LOGGER.info("gsi tile cache hit", extra={"path": str(tile_path)})
        else:
            try:
                response = session.get(url, timeout=timeout)
            except requests.RequestException as exc:  # pragma: no cover - network failure path
                raise GSIError(f"Failed to download tile {url}: {exc}") from exc
            if response.status_code != 200:
                raise GSIError(f"Failed to download tile {url}: {response.status_code}")
            if not complete(len(response.content), getattr(response, "headers", {})):
                raise GSIError(f"Empty or incomplete tile: {url}")
            tile_path.write_bytes(response.content)
            if rate_limit_seconds > 0:
                time.sleep(rate_limit_seconds)
        vrt_path = tile_path.with_suffix(".vrt")
        tiles.append(GSITile(z=z, x=x, y=y, url=url, path=tile_path, vrt_path=vrt_path))
        completed += 1
        if total and (completed % progress_interval == 0 or completed == total):
            elapsed = max(time.monotonic() - start_time, 0.001)
            percent = round((completed / total) * 100, 1)
            rate = completed / elapsed
            remaining = max(total - completed, 0)
            eta = remaining / rate if rate > 0 else 0.0
            log_progress(
                LOGGER,
                phase="process",
                step="gsi tile download",
                current=completed,
                total=total,
                percent=percent,
                elapsed=_format_duration(elapsed),
                eta=_format_duration(eta),
            )
    return tiles


def _georeference_tiles(*, tiles: Sequence[GSITile], gdal_translate: str) -> None:
    for tile in tiles:
        minx, miny, maxx, maxy = _tile_bounds_mercator(tile.x, tile.y, tile.z)
        command = [
            gdal_translate,
            "-of",
            "VRT",
            "-a_srs",
            "EPSG:3857",
            "-a_ullr",
            str(minx),
            str(maxy),
            str(maxx),
            str(miny),
            str(tile.path),
            str(tile.vrt_path),
        ]
        LOGGER.debug("georeferencing tile", extra={"command": " ".join(command)})
        _run(command, "georeference GSI tile")


def _build_mosaic_vrt(*, tiles: Sequence[GSITile], mosaic_vrt: Path, gdal_buildvrt: str) -> None:
    list_path = mosaic_vrt.parent / "tiles.txt"
    list_path.write_text("\n".join(str(tile.vrt_path) for tile in tiles), encoding="utf-8")
    command = [
        gdal_buildvrt,
        "-input_file_list",
        str(list_path),
        str(mosaic_vrt),
    ]
    LOGGER.debug("building mosaic vrt", extra={"command": " ".join(command)})
    _run(command, "build GSI mosaic VRT")


def _warp_to_output(
    *,
    source_vrt: Path,
    bbox: Tuple[float, float, float, float],
    destination: Path,
    gdal_warp: str,
) -> None:
    min_lon, min_lat, max_lon, max_lat = bbox
    command = [
        gdal_warp,
        "-overwrite",
        "-t_srs",
        "EPSG:4326",
        "-te",
        str(min_lon),
        str(min_lat),
        str(max_lon),
        str(max_lat),
        "-te_srs",
        "EPSG:4326",
        "-r",
        "cubic",
        "-of",
        "COG",
        "-co",
        "COMPRESS=JPEG",
        "-co",
        "QUALITY=95",
        "-co",
        "BLOCKSIZE=512",
        str(source_vrt),
        str(destination),
    ]
    LOGGER.info("gsi warp command", extra={"command": " ".join(command)})
    _run(command, "warp GSI mosaic")


def _tiles_for_bbox(bbox: Tuple[float, float, float, float], zoom: int) -> List[Tuple[int, int, int]]:
    min_lon, min_lat, max_lon, max_lat = bbox
    min_lon = max(-180.0, min(180.0, min_lon))
    max_lon = max(-180.0, min(180.0, max_lon))
    min_lat = max(-85.0511, min(85.0511, min_lat))
    max_lat = max(-85.0511, min(85.0511, max_lat))
    if max_lon < min_lon or max_lat < min_lat:
        return []
    x_min = _lon_to_tile(min_lon, zoom)
    x_max = _lon_to_tile(max_lon, zoom)
    y_min = _lat_to_tile(max_lat, zoom)
    y_max = _lat_to_tile(min_lat, zoom)
    tiles = []
    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            tiles.append((zoom, x, y))
    return tiles


def _lon_to_tile(lon: float, zoom: int) -> int:
    # lon=180 maps to 2**zoom, one past the last column
    return min(int((lon + 180.0) / 360.0 * (1 << zoom)), (1 << zoom) - 1)


def _lat_to_tile(lat: float, zoom: int) -> int:
    lat_rad = math.radians(lat)
    n = 1 << zoom
    row = int((1.0 - math.log(math.tan(lat_rad) + (1 / math.cos(lat_rad))) / math.pi) / 2.0 * n)
    return min(max(row, 0), n - 1)


def _tile_bounds_mercator(x: int, y: int, zoom: int) -> Tuple[float, float, float, float]:
    n = 2**zoom
    tile_size = (ORIGIN_SHIFT * 2) / n
    minx = -ORIGIN_SHIFT + x * tile_size
    maxx = minx + tile_size
    maxy = ORIGIN_SHIFT - y * tile_size
    miny = maxy - tile_size
    return minx, miny, maxx, maxy


def _bbox_from_point(*, lat: float, lon: float, width_m: float, height_m: float) -> Tuple[float, float, float, float]:
    if width_m <= 0 or height_m <= 0:
        raise ValueError("width_m and height_m must be positive")
    half_height = height_m / 2.0
    half_width = width_m / 2.0
    delta_lat = half_height / 111_320.0
    cos_lat = math.cos(math.radians(lat))
    meters_per_degree_lon = max(1e-6, 111_320.0 * cos_lat)
    delta_lon = half_width / meters_per_degree_lon
    min_lat = max(-90.0, lat - delta_lat)
    max_lat = min(90.0, lat + delta_lat)
    min_lon = max(-180.0, lon - delta_lon)
    max_lon = min(180.0, lon + delta_lon)
    return (min_lon, min_lat, max_lon, max_lat)


def _normalize_bbox(bbox: Tuple[float, float, float, float]) -> Tuple[float, float, float, float]:
    minx, miny, maxx, maxy = bbox
    if minx > maxx:
        minx, maxx = maxx, minx
    if miny > maxy:
        miny, maxy = maxy, miny
    return (minx, miny, maxx, maxy)


def _format_duration(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _run(command: Sequence[str], description: str) -> None:
    import subprocess

    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as exc:  # pragma: no cover - external deps
        raise GSIError(f"{description} failed: {exc}") from exc
