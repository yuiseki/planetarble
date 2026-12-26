"""Tests for the parallel GDAL + Pillow MBTiles tile builder."""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
gdal = pytest.importorskip("osgeo.gdal")
osr = pytest.importorskip("osgeo.osr")
from PIL import Image  # noqa: E402

from planetarble.core.models import ProcessingConfig  # noqa: E402
from planetarble.tiling.manager import TilingManager  # noqa: E402
from planetarble.tiling.parallel import (  # noqa: E402
    WORLD_HALF,
    build_mbtiles_parallel,
)


def _write_3857_raster(
    path: Path,
    *,
    width: int,
    height: int,
    bounds_3857: tuple[float, float, float, float],
    with_alpha: bool = True,
    alpha_mask: np.ndarray | None = None,
) -> Path:
    minx, miny, maxx, maxy = bounds_3857
    bands = 4 if with_alpha else 3
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(str(path), width, height, bands, gdal.GDT_Byte, ["TILED=YES"])
    ds.SetGeoTransform((minx, (maxx - minx) / width, 0.0, maxy, 0.0, -(maxy - miny) / height))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    ds.SetProjection(srs.ExportToWkt())

    xs = np.linspace(0, 255, width, dtype=np.uint8)
    ys = np.linspace(0, 255, height, dtype=np.uint8)
    r = np.broadcast_to(xs[None, :], (height, width)).copy()
    g = np.broadcast_to(ys[:, None], (height, width)).copy()
    b = np.full((height, width), 128, dtype=np.uint8)
    ds.GetRasterBand(1).WriteArray(r)
    ds.GetRasterBand(2).WriteArray(g)
    ds.GetRasterBand(3).WriteArray(b)
    if with_alpha:
        a = alpha_mask if alpha_mask is not None else np.full((height, width), 255, dtype=np.uint8)
        ds.GetRasterBand(4).WriteArray(a)
    ds.FlushCache()
    ds = None
    return path


def test_build_mbtiles_parallel_global_webp_z0_to_z2(tmp_path: Path) -> None:
    src = _write_3857_raster(
        tmp_path / "global_3857.tif",
        width=512,
        height=512,
        bounds_3857=(-WORLD_HALF, -WORLD_HALF, WORLD_HALF, WORLD_HALF),
    )
    dest = tmp_path / "global.mbtiles"
    out = build_mbtiles_parallel(
        src,
        dest,
        min_zoom=0,
        max_zoom=2,
        tile_format="WEBP",
        quality=82,
        resampling="lanczos",
        tile_size=512,
    )
    assert out == dest
    assert dest.exists()

    conn = sqlite3.connect(str(dest))
    try:
        meta = dict(conn.execute("SELECT name, value FROM metadata"))
        assert meta["format"] == "webp"
        assert meta["minzoom"] == "0"
        assert meta["maxzoom"] == "2"
        assert "bounds" in meta
        assert "center" in meta

        counts = dict(conn.execute("SELECT zoom_level, COUNT(*) FROM tiles GROUP BY zoom_level"))
        assert counts == {0: 1, 1: 4, 2: 16}

        for z in (0, 1, 2):
            row = conn.execute("SELECT tile_data FROM tiles WHERE zoom_level=? LIMIT 1", (z,)).fetchone()
            assert row is not None
            im = Image.open(io.BytesIO(row[0]))
            assert im.format == "WEBP"
            assert im.size == (512, 512)
    finally:
        conn.close()


@pytest.mark.parametrize(("tile_format", "expected_pil", "expected_meta"), [
    ("JPEG", "JPEG", "jpg"),
    ("PNG", "PNG", "png"),
])
def test_build_mbtiles_parallel_formats(
    tmp_path: Path, tile_format: str, expected_pil: str, expected_meta: str
) -> None:
    src = _write_3857_raster(
        tmp_path / f"src_{tile_format}.tif",
        width=256,
        height=256,
        bounds_3857=(-WORLD_HALF, -WORLD_HALF, WORLD_HALF, WORLD_HALF),
        with_alpha=True,
    )
    dest = tmp_path / f"out_{tile_format}.mbtiles"
    build_mbtiles_parallel(
        src,
        dest,
        min_zoom=0,
        max_zoom=1,
        tile_format=tile_format,
        quality=85,
        resampling="cubic",
        tile_size=256,
    )
    conn = sqlite3.connect(str(dest))
    try:
        meta = dict(conn.execute("SELECT name, value FROM metadata"))
        assert meta["format"] == expected_meta
        for z in (0, 1):
            row = conn.execute("SELECT tile_data FROM tiles WHERE zoom_level=? LIMIT 1", (z,)).fetchone()
            assert row is not None
            im = Image.open(io.BytesIO(row[0]))
            assert im.format == expected_pil
            assert im.size == (256, 256)
    finally:
        conn.close()


def test_build_mbtiles_parallel_skips_fully_transparent_tiles(tmp_path: Path) -> None:
    # Only the top-left quadrant has non-zero alpha; the other 3 quadrants are empty.
    alpha = np.zeros((512, 512), dtype=np.uint8)
    alpha[:256, :256] = 255
    src = _write_3857_raster(
        tmp_path / "partial_3857.tif",
        width=512,
        height=512,
        bounds_3857=(-WORLD_HALF, -WORLD_HALF, WORLD_HALF, WORLD_HALF),
        with_alpha=True,
        alpha_mask=alpha,
    )
    dest = tmp_path / "partial.mbtiles"
    build_mbtiles_parallel(
        src,
        dest,
        min_zoom=0,
        max_zoom=1,
        tile_format="WEBP",
        quality=82,
        resampling="bilinear",
        tile_size=256,
    )
    conn = sqlite3.connect(str(dest))
    try:
        z1_tiles = conn.execute("SELECT tile_column, tile_row FROM tiles WHERE zoom_level=1").fetchall()
        # Top-left in XYZ is (x=0, y=0) -> TMS (x=0, tms_y=1)
        assert z1_tiles == [(0, 1)]
        z0_tiles = conn.execute("SELECT tile_column, tile_row FROM tiles WHERE zoom_level=0").fetchall()
        assert z0_tiles == [(0, 0)]
    finally:
        conn.close()


def test_tiling_manager_auto_uses_parallel_tiler_on_real_raster(tmp_path: Path) -> None:
    # Build a tiny EPSG:4326 GeoTIFF and run TilingManager end-to-end with real GDAL.
    src = tmp_path / "small_4326.tif"
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(str(src), 128, 64, 3, gdal.GDT_Byte)
    ds.SetGeoTransform((-180.0, 360.0 / 128, 0.0, 90.0, 0.0, -180.0 / 64))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    for b in (1, 2, 3):
        ds.GetRasterBand(b).WriteArray(np.full((64, 128), b * 60, dtype=np.uint8))
    ds.FlushCache()
    ds = None

    cfg = ProcessingConfig(min_zoom=0, max_zoom=1, tile_format="WEBP", tile_quality=80, mbtiles_tiler="auto")
    mgr = TilingManager(cfg, temp_dir=tmp_path / "tmp", output_dir=tmp_path / "output")
    mbtiles = mgr.create_mbtiles(src)
    assert mbtiles.exists()
    conn = sqlite3.connect(str(mbtiles))
    try:
        counts = dict(conn.execute("SELECT zoom_level, COUNT(*) FROM tiles GROUP BY zoom_level"))
        assert counts == {0: 1, 1: 4}
    finally:
        conn.close()


def test_overview_index_supports_row_ranges(tmp_path):
    src = _write_3857_raster(tmp_path / "source.tif", width=64, height=64,
                             bounds_3857=(-WORLD_HALF, -WORLD_HALF, WORLD_HALF, WORLD_HALF))
    result = build_mbtiles_parallel(src, tmp_path / "map.mbtiles", min_zoom=0, max_zoom=1, tile_size=32)
    with sqlite3.connect(result) as db:
        assert [r[2] for r in db.execute("PRAGMA index_info(tile_index)")] == [
            "zoom_level", "tile_row", "tile_column"]
