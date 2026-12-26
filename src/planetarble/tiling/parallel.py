"""Parallel GDAL + Pillow MBTiles generator.

Replaces single-threaded ``gdal_translate -of MBTILES`` + ``gdaladdo`` with
native-resolution chunked GDAL reads, multi-threaded Pillow resizing and tile
encoding (GIL-releasing C extensions for WebP/JPEG/PNG), row-batched
hierarchical overview generation, and batched SQLite inserts.
"""

from __future__ import annotations

import io
import math
import os
import sqlite3
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Sequence

from planetarble.logging import get_logger, log_step

from .mbtiles import default_center

LOGGER = get_logger(__name__)

WORLD_HALF = 20037508.342789244
WORLD_SIZE = 2.0 * WORLD_HALF

_META_FORMAT = {"WEBP": "webp", "JPEG": "jpg", "JPG": "jpg", "PNG": "png"}
_PIL_FORMAT = {"WEBP": "WEBP", "JPEG": "JPEG", "JPG": "JPEG", "PNG": "PNG"}


def is_parallel_tiling_available() -> bool:
    """Return True when osgeo.gdal, numpy, and Pillow are importable."""
    try:
        import numpy  # noqa: F401
        from osgeo import gdal  # noqa: F401
        from PIL import Image  # noqa: F401
    except Exception:
        return False
    return True


def _mercator_to_wgs84(x: float, y: float) -> tuple[float, float]:
    lon = (x / WORLD_HALF) * 180.0
    lat = math.degrees(2.0 * math.atan(math.exp((y / WORLD_HALF) * math.pi)) - math.pi / 2.0)
    return (max(-180.0, min(180.0, lon)), max(-85.05112877980659, min(85.05112877980659, lat)))


def _resolve_pil_resampling(name: str) -> Any:
    from PIL import Image

    mapping = {
        "nearest": Image.Resampling.NEAREST,
        "bilinear": Image.Resampling.BILINEAR,
        "cubic": Image.Resampling.BICUBIC,
        "cubicspline": Image.Resampling.BICUBIC,
        "lanczos": Image.Resampling.LANCZOS,
        "average": Image.Resampling.BOX,
        "gauss": Image.Resampling.BICUBIC,
        "mode": Image.Resampling.NEAREST,
    }
    return mapping.get(name.lower(), Image.Resampling.BICUBIC)


def _encode_image(image: Any, pil_format: str, quality: int) -> bytes:
    if pil_format == "JPEG" and image.mode != "RGB":
        image = image.convert("RGB")
    buf = io.BytesIO()
    if pil_format == "WEBP":
        # method=2 halves encode time vs default method=4 with ~3% size delta.
        image.save(buf, format="WEBP", quality=quality, method=2)
    elif pil_format == "JPEG":
        image.save(buf, format="JPEG", quality=quality)
    else:
        image.save(buf, format="PNG")
    return buf.getvalue()


def _render_base_tile(
    args: tuple[
        int,
        int,
        int,
        Any,
        tuple[int, int, int, int],
        int,
        bool,
        str,
        int,
    ],
) -> tuple[int, int, int, bytes] | None:
    """Crop/resize one tile from a native CHW slice and encode it in a worker thread."""
    import numpy as np
    from PIL import Image

    z, x, tms_y, chw_slice, dest_box, tile_size, has_alpha, pil_format, quality = args
    dx0, dy0, dx1, dy1 = dest_box
    dw = dx1 - dx0
    dh = dy1 - dy0
    if dw <= 0 or dh <= 0:
        return None

    if has_alpha:
        alpha_band = chw_slice[3]
        if not np.any(alpha_band):
            return None
        fully_opaque = bool(
            dx0 == 0 and dy0 == 0 and dx1 == tile_size and dy1 == tile_size and int(alpha_band.min()) == 255
        )
        if pil_format == "JPEG" or fully_opaque:
            hwc = np.ascontiguousarray(np.transpose(chw_slice[:3], (1, 2, 0)))
            use_rgba = False
        else:
            hwc = np.ascontiguousarray(np.transpose(chw_slice[:4], (1, 2, 0)))
            use_rgba = True
    else:
        hwc = np.ascontiguousarray(np.transpose(chw_slice[:3], (1, 2, 0)))
        use_rgba = False

    if hwc.dtype != np.uint8:
        hwc = np.clip(hwc, 0, 255).astype(np.uint8)

    im = Image.fromarray(hwc)
    if im.size != (dw, dh):
        im = im.resize((dw, dh), resample=Image.Resampling.BILINEAR)

    if dx0 == 0 and dy0 == 0 and dx1 == tile_size and dy1 == tile_size:
        out_im = im
    else:
        if pil_format == "JPEG":
            canvas_mode = "RGB"
            bg: tuple[int, ...] = (0, 0, 0)
        else:
            canvas_mode = "RGBA"
            bg = (0, 0, 0, 0)
            if not use_rgba:
                im = im.convert("RGBA")
        out_im = Image.new(canvas_mode, (tile_size, tile_size), bg)
        out_im.paste(im, (dx0, dy0))

    return (z, x, tms_y, _encode_image(out_im, pil_format, quality))


def _build_overview_tile(
    args: tuple[int, int, int, Sequence[tuple[int, int, bytes]], int, Any, str, int],
) -> tuple[int, int, int, bytes]:
    from PIL import Image

    z, px, p_tms_y, children, tile_size, pil_resample, pil_format, quality = args
    decoded: list[tuple[int, int, Any]] = []
    has_alpha = False
    for dx, dy_tms, data in children:
        im = Image.open(io.BytesIO(data))
        im.load()
        if im.mode in ("RGBA", "LA") or "transparency" in im.info:
            has_alpha = True
        decoded.append((dx, dy_tms, im))

    use_rgba = (has_alpha or len(decoded) < 4) and pil_format != "JPEG"
    canvas_mode = "RGBA" if use_rgba else "RGB"
    bg: tuple[int, ...] = (0, 0, 0, 0) if use_rgba else (0, 0, 0)
    canvas = Image.new(canvas_mode, (tile_size * 2, tile_size * 2), bg)
    for dx, dy_tms, im in decoded:
        if im.mode != canvas_mode:
            im = im.convert(canvas_mode)
        paste_x = dx * tile_size
        # TMS y increases northward: odd child_tms_y is the upper half of the parent tile.
        paste_y = 0 if dy_tms == 1 else tile_size
        canvas.paste(im, (paste_x, paste_y))

    resized = canvas.resize((tile_size, tile_size), resample=pil_resample)
    return (z, px, p_tms_y, _encode_image(resized, pil_format, quality))


def build_mbtiles_parallel(
    source_3857: Path,
    destination: Path,
    *,
    min_zoom: int,
    max_zoom: int,
    tile_format: str = "WEBP",
    quality: int = 82,
    resampling: str = "cubic",
    tile_size: int = 512,
    max_workers: int | None = None,
    name: str | None = None,
) -> Path:
    """Slice an EPSG:3857 raster into an MBTiles pyramid using parallel workers."""
    import numpy as np
    from osgeo import gdal

    fmt_upper = tile_format.upper()
    pil_format = _PIL_FORMAT.get(fmt_upper)
    meta_format = _META_FORMAT.get(fmt_upper)
    if pil_format is None or meta_format is None:
        raise ValueError(f"Unsupported tile format for parallel tiler: {tile_format}")

    min_zoom = max(0, int(min_zoom))
    max_zoom = max(min_zoom, int(max_zoom))
    workers = max_workers or min(16, max(2, os.cpu_count() or 4))
    pil_resample = _resolve_pil_resampling(resampling)

    log_step(
        LOGGER,
        phase="tile",
        step="generate MBTiles pyramid via parallel Pillow tiler",
        extra={
            "source": str(source_3857),
            "destination": str(destination),
            "min_zoom": min_zoom,
            "max_zoom": max_zoom,
            "tile_format": fmt_upper,
            "tile_size": tile_size,
            "workers": workers,
        },
    )

    ds = gdal.Open(str(source_3857))
    if ds is None:
        raise RuntimeError(f"Failed to open EPSG:3857 raster: {source_3857}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()

    conn = sqlite3.connect(str(destination))
    try:
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA journal_mode = MEMORY")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("CREATE TABLE metadata (name text, value text)")
        conn.execute(
            "CREATE TABLE tiles ("
            "zoom_level integer, tile_column integer, tile_row integer, tile_data blob)"
        )

        gt = ds.GetGeoTransform()
        src_w = ds.RasterXSize
        src_h = ds.RasterYSize
        band_count = ds.RasterCount
        origin_x, px_w, _, origin_y, _, px_h = gt
        src_minx = origin_x
        src_maxx = origin_x + src_w * px_w
        src_maxy = origin_y
        src_miny = origin_y + src_h * px_h

        c_minx = max(-WORLD_HALF, src_minx)
        c_maxx = min(WORLD_HALF, src_maxx)
        c_miny = max(-WORLD_HALF, src_miny)
        c_maxy = min(WORLD_HALF, src_maxy)

        west, south = _mercator_to_wgs84(c_minx, c_miny)
        east, north = _mercator_to_wgs84(c_maxx, c_maxy)
        bounds = (west, south, east, north)

        n_tiles = 1 << max_zoom
        tile_span = WORLD_SIZE / n_tiles
        tx_min = max(0, min(n_tiles - 1, int(math.floor((c_minx + WORLD_HALF) / tile_span))))
        tx_max = max(0, min(n_tiles - 1, int(math.ceil((c_maxx + WORLD_HALF) / tile_span)) - 1))
        ty_min = max(0, min(n_tiles - 1, int(math.floor((WORLD_HALF - c_maxy) / tile_span))))
        ty_max = max(0, min(n_tiles - 1, int(math.ceil((WORLD_HALF - c_miny) / tile_span)) - 1))

        # Read at native source resolution in chunks sized to keep workers busy while
        # bounding RAM to a few tens of MiB per chunk.
        chunk_x_tiles = 16
        chunk_y_tiles = 4
        has_alpha = band_count >= 4
        read_bands = [1, 2, 3, 4] if has_alpha else [1, 2, 3] if band_count >= 3 else [1]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for ty0 in range(ty_min, ty_max + 1, chunk_y_tiles):
                ty1 = min(ty_max, ty0 + chunk_y_tiles - 1)
                chunk_maxy = WORLD_HALF - ty0 * tile_span
                chunk_miny = WORLD_HALF - (ty1 + 1) * tile_span

                for tx0 in range(tx_min, tx_max + 1, chunk_x_tiles):
                    tx1 = min(tx_max, tx0 + chunk_x_tiles - 1)
                    chunk_minx = -WORLD_HALF + tx0 * tile_span
                    chunk_maxx = -WORLD_HALF + (tx1 + 1) * tile_span

                    ix0 = max(chunk_minx, src_minx)
                    ix1 = min(chunk_maxx, src_maxx)
                    iy0 = max(chunk_miny, src_miny)
                    iy1 = min(chunk_maxy, src_maxy)
                    if ix1 <= ix0 or iy1 <= iy0:
                        continue

                    sx0 = max(0, min(src_w - 1, int(math.floor((ix0 - origin_x) / px_w))))
                    sx1 = max(sx0 + 1, min(src_w, int(math.ceil((ix1 - origin_x) / px_w))))
                    sy0 = max(0, min(src_h - 1, int(math.floor((origin_y - iy1) / (-px_h)))))
                    sy1 = max(sy0 + 1, min(src_h, int(math.ceil((origin_y - iy0) / (-px_h)))))

                    # Native-resolution read: avoids slow single-threaded GDAL resampling.
                    raw = ds.ReadAsArray(
                        xoff=sx0,
                        yoff=sy0,
                        xsize=sx1 - sx0,
                        ysize=sy1 - sy0,
                        band_list=read_bands,
                    )
                    if raw is None:
                        raise RuntimeError(f"GDAL read failed at ({sx0}, {sy0}) in {source_3857}")
                    if raw.ndim == 2:
                        raw = np.stack([raw, raw, raw], axis=0)

                    tasks: list[
                        tuple[int, int, int, Any, tuple[int, int, int, int], int, bool, str, int]
                    ] = []
                    for y in range(ty0, ty1 + 1):
                        t_maxy = WORLD_HALF - y * tile_span
                        t_miny = WORLD_HALF - (y + 1) * tile_span
                        tiy0 = max(t_miny, src_miny)
                        tiy1 = min(t_maxy, src_maxy)
                        if tiy1 <= tiy0:
                            continue
                        ts_y0 = max(sy0, min(sy1 - 1, int(math.floor((origin_y - tiy1) / (-px_h)))))
                        ts_y1 = max(ts_y0 + 1, min(sy1, int(math.ceil((origin_y - tiy0) / (-px_h)))))
                        win_maxy = origin_y + ts_y0 * px_h
                        win_miny = origin_y + ts_y1 * px_h
                        dy0 = max(0, min(tile_size - 1, int(round((t_maxy - win_maxy) / tile_span * tile_size))))
                        dy1 = max(dy0 + 1, min(tile_size, int(round((t_maxy - win_miny) / tile_span * tile_size))))

                        tms_y = (n_tiles - 1) - y
                        ry0 = ts_y0 - sy0
                        ry1 = ts_y1 - sy0

                        for x in range(tx0, tx1 + 1):
                            t_minx = -WORLD_HALF + x * tile_span
                            t_maxx = -WORLD_HALF + (x + 1) * tile_span
                            tix0 = max(t_minx, src_minx)
                            tix1 = min(t_maxx, src_maxx)
                            if tix1 <= tix0:
                                continue
                            ts_x0 = max(sx0, min(sx1 - 1, int(math.floor((tix0 - origin_x) / px_w))))
                            ts_x1 = max(ts_x0 + 1, min(sx1, int(math.ceil((tix1 - origin_x) / px_w))))
                            win_minx = origin_x + ts_x0 * px_w
                            win_maxx = origin_x + ts_x1 * px_w
                            dx0 = max(0, min(tile_size - 1, int(round((win_minx - t_minx) / tile_span * tile_size))))
                            dx1 = max(dx0 + 1, min(tile_size, int(round((win_maxx - t_minx) / tile_span * tile_size))))

                            rx0 = ts_x0 - sx0
                            rx1 = ts_x1 - sx0
                            chw_slice = raw[:, ry0:ry1, rx0:rx1]
                            tasks.append(
                                (
                                    max_zoom,
                                    x,
                                    tms_y,
                                    chw_slice,
                                    (dx0, dy0, dx1, dy1),
                                    tile_size,
                                    has_alpha,
                                    pil_format,
                                    quality,
                                )
                            )

                    if tasks:
                        encoded = [row for row in pool.map(_render_base_tile, tasks) if row is not None]
                        if encoded:
                            conn.executemany(
                                "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) "
                                "VALUES (?, ?, ?, ?)",
                                encoded,
                            )

            conn.commit()
            conn.execute(
                "CREATE UNIQUE INDEX tile_index ON tiles (zoom_level, tile_row, tile_column)"
            )

            # Build overviews hierarchically from max_zoom - 1 down to min_zoom.
            # Query child rows in bands of 2*row_batch to bound memory and avoid N+1 SQL queries.
            for z in range(max_zoom - 1, min_zoom - 1, -1):
                child_z = z + 1
                row_bounds = conn.execute(
                    "SELECT MIN(tile_row), MAX(tile_row) FROM tiles WHERE zoom_level = ?",
                    (child_z,),
                ).fetchone()
                if row_bounds is None or row_bounds[0] is None:
                    continue
                min_p_row = int(row_bounds[0]) // 2
                max_p_row = int(row_bounds[1]) // 2
                parent_row_step = 4

                for p_row_start in range(min_p_row, max_p_row + 1, parent_row_step):
                    p_row_end = min(max_p_row, p_row_start + parent_row_step - 1)
                    c_row_lo = p_row_start * 2
                    c_row_hi = p_row_end * 2 + 1

                    grouped: dict[tuple[int, int], list[tuple[int, int, bytes]]] = defaultdict(list)
                    for cx, cy, data in conn.execute(
                        "SELECT tile_column, tile_row, tile_data FROM tiles "
                        "WHERE zoom_level = ? AND tile_row BETWEEN ? AND ?",
                        (child_z, c_row_lo, c_row_hi),
                    ):
                        grouped[(cx // 2, cy // 2)].append((cx % 2, cy % 2, data))

                    if not grouped:
                        continue
                    ov_tasks = [
                        (z, px, py, children, tile_size, pil_resample, pil_format, quality)
                        for (px, py), children in grouped.items()
                    ]
                    encoded_ov = list(pool.map(_build_overview_tile, ov_tasks))
                    conn.executemany(
                        "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) "
                        "VALUES (?, ?, ?, ?)",
                        encoded_ov,
                    )
                conn.commit()

        archive_name = name or destination.stem
        center = default_center(bounds, min_zoom, max_zoom)
        metadata_rows = [
            ("name", archive_name),
            ("type", "overlay"),
            ("description", archive_name),
            ("version", "1.3"),
            ("format", meta_format),
            ("bounds", f"{bounds[0]:.7f},{bounds[1]:.7f},{bounds[2]:.7f},{bounds[3]:.7f}"),
            ("minzoom", str(min_zoom)),
            ("maxzoom", str(max_zoom)),
            ("center", f"{center[0]:.7f},{center[1]:.7f},{center[2]}"),
        ]
        conn.executemany("INSERT INTO metadata (name, value) VALUES (?, ?)", metadata_rows)
        conn.commit()
    except Exception:
        conn.close()
        if destination.exists():
            destination.unlink()
        raise
    else:
        conn.close()
    finally:
        ds = None

    return destination
