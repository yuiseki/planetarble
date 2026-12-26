import importlib
from pathlib import Path

import pytest

cli_main = importlib.import_module("planetarble.cli.main")


def test_pmtiles_cli_invokes_manager(patch_cli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "raster.tif"
    source.touch()
    out_dir = tmp_path / "out"

    called: dict[str, object] = {}

    class StubManager:
        def __init__(self, config, temp_dir, output_dir, dry_run):  # type: ignore[no-untyped-def]
            called["init"] = {
                "temp_dir": temp_dir,
                "output_dir": output_dir,
                "dry_run": dry_run,
            }
            self._zxy = tmp_path / "zxy"
            self._zxy.mkdir(exist_ok=True)
            self._mbtiles = tmp_path / "tiles.mbtiles"
            self._mbtiles.touch()
            self._pmtiles = tmp_path / "tiles.pmtiles"
            self._pmtiles.touch()

        def build_zxy(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            called["build_zxy"] = kwargs
            return self._zxy

        def pack_mbtiles(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            called["pack_mbtiles"] = kwargs
            return self._mbtiles

        def convert_pmtiles(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            kwargs["destination"].write_bytes(b"ok")
            called["convert_pmtiles"] = kwargs
            return self._pmtiles

        def check_tools(self, **kwargs):
            pass

        def verify(self, pmtiles_path):  # type: ignore[no-untyped-def]
            called["verify"] = str(pmtiles_path)

        def show_header(self, pmtiles_path):  # type: ignore[no-untyped-def]
            called["show_header"] = str(pmtiles_path)
            return {"tile_type": "jpg"}

    patch_cli("PmtilesTilingManager", StubManager)

    exit_code = cli_main.main(
        [
            "tiling",
            "pmtiles",
            "--input",
            str(source),
            "--out",
            str(out_dir),
            "--min-zoom",
            "0",
            "--max-zoom",
            "1",
            "--format",
            "jpg",
            "--quality",
            "80",
            "--resampling",
            "cubic",
            "--name",
            "Test",
            "--attribution",
            "Test Attr",
            "--bounds-mode",
            "global",
        ]
    )

    assert exit_code == 0
    assert "build_zxy" in called
    assert "pack_mbtiles" in called
    assert "convert_pmtiles" in called
    assert "verify" in called
    assert "show_header" in called
    assert called["convert_pmtiles"]["deduplicate"] is True


def test_pmtiles_cli_uses_cosmotiler_when_available(
    patch_cli, tmp_path: Path
) -> None:
    source = tmp_path / "raster.tif"
    source.touch()
    out_dir = tmp_path / "out"
    called: dict[str, object] = {}

    class StubCosmoManager:
        def __init__(self, config, temp_dir, output_dir, dry_run):  # type: ignore[no-untyped-def]
            self._pmtiles = output_dir / "raster_0-2.pmtiles"

        def has_cosmotiler(self, *, webp) -> bool:
            return True

        def build_pmtiles_cosmotiler(self, source_path, **kwargs):  # type: ignore[no-untyped-def]
            kwargs["destination"].write_bytes(b"ok")
            called["cosmotiler"] = {"source": source_path, **kwargs}
            return kwargs["destination"]

        def check_tools(self, **kwargs):
            pass

        def verify(self, pmtiles_path):  # type: ignore[no-untyped-def]
            called["verify"] = str(pmtiles_path)

        def show_header(self, pmtiles_path):  # type: ignore[no-untyped-def]
            called["show_header"] = str(pmtiles_path)
            return {"tile_type": "webp"}

    patch_cli("_compatible_raster", lambda path: True)
    patch_cli("PmtilesTilingManager", StubCosmoManager)

    exit_code = cli_main.main(
        [
            "tiling",
            "pmtiles",
            "--input",
            str(source),
            "--out",
            str(out_dir),
            "--min-zoom",
            "0",
            "--max-zoom",
            "2",
            "--format",
            "webp",
            "--quality",
            "82",
            "--tiler",
            "auto",
            "--resampling", "bilinear",
        ]
    )

    assert exit_code == 0
    assert "cosmotiler" in called
    assert "verify" in called
    assert "show_header" in called


def test_pmtiles_cli_errors_when_cosmotiler_requested_but_missing(
    patch_cli, tmp_path: Path
) -> None:
    source = tmp_path / "raster.tif"
    source.touch()
    out_dir = tmp_path / "out"

    class StubNoCosmoManager:
        def __init__(self, config, temp_dir, output_dir, dry_run):  # type: ignore[no-untyped-def]
            pass

        def has_cosmotiler(self, *, webp) -> bool:
            return False

    patch_cli("PmtilesTilingManager", StubNoCosmoManager)

    with pytest.raises(SystemExit, match="cosmotiler"):
        cli_main.main(
            [
                "tiling",
                "pmtiles",
                "--input",
                str(source),
                "--out",
                str(out_dir),
                "--min-zoom",
                "0",
                "--max-zoom",
                "2",
                "--tiler",
                "cosmotiler",
            ]
        )


@pytest.mark.parametrize("option,value", [("--quality", "0"), ("--tile-size", "123"), ("--min-zoom", "-1")])
def test_reject_invalid_options(tmp_path, option, value):
    src = tmp_path / "x.tif"
    src.touch()
    with pytest.raises(SystemExit, match=option):
        cli_main.main(["tiling", "pmtiles", "--input", str(src), "--out", str(tmp_path), "--dry-run", option, value])


def test_backend_preview_and_execution_agree(tmp_path, monkeypatch):
    from planetarble.cli import tiling

    monkeypatch.setattr(tiling, "_compatible_raster", lambda path: True)
    args = cli_main.build_parser().parse_args(["tiling", "pmtiles", "--input", "a.tif", "--out", str(tmp_path),
                                               "--tiler", "auto", "--resampling", "bilinear"])
    for args.dry_run in (True, False):
        assert tiling._choose_backend(args, True) == "cosmotiler"
    args.resampling = "lanczos"
    assert tiling._choose_backend(args, True) == "gdal"
    args.tiler = "cosmotiler"
    with pytest.raises(SystemExit, match="lanczos"):
        tiling._choose_backend(args, True)


def test_direct_panels(tmp_path, monkeypatch):
    from planetarble.tiling import PmtilesTilingManager

    monkeypatch.setattr(PmtilesTilingManager, "has_cosmotiler", lambda self, **kw: True)
    seen = []

    def build(self, source, **kwargs):
        seen.extend([source, *kwargs["additional_inputs"]])
        return kwargs["destination"]

    monkeypatch.setattr(PmtilesTilingManager, "build_pmtiles_cosmotiler", build)
    args = ["tiling", "pmtiles", "--tiler", "cosmotiler", "--output-name", "earth",
            "--out", str(tmp_path / "out"), "--dry-run", "--max-zoom", "5"]
    for code in reversed(["A1", "A2", "B1", "B2", "C1", "C2", "D1", "D2"]):
        panel = tmp_path / f"world.topo.bathy.200408.{code}_geo.tif"
        panel.touch()
        args.extend(["--input", str(panel)])
    with pytest.raises(SystemExit, match="A1"):
        cli_main.main(args[:-2])
    assert cli_main.main(args) == 0
    assert seen == sorted(tmp_path.glob("*.tif"))
    assert not (tmp_path / "out").exists()


def test_live_panel_archive(tmp_path):
    import json
    import shutil

    if not shutil.which("cosmotiler") or not shutil.which("pmtiles"):
        pytest.skip("requires cosmotiler and pmtiles")
    gdal = pytest.importorskip("osgeo.gdal")
    gdal.UseExceptions()
    args = ["tiling", "pmtiles", "--tiler", "cosmotiler", "--output-name", "earth",
            "--out", str(tmp_path / "out"), "--max-zoom", "1", "--format", "png"]
    for col, letter in enumerate("ABCD"):
        for row in (1, 2):
            panel = tmp_path / f"world.topo.bathy.200408.{letter}{row}_geo.tif"
            ds = gdal.GetDriverByName("GTiff").Create(str(panel), 32, 32, 3)
            ds.SetGeoTransform((-180 + col * 90, 90 / 32, 0, 180 - row * 90, 0, -90 / 32))
            ds.SetProjection("EPSG:4326")
            for band in (1, 2, 3):
                ds.GetRasterBand(band).Fill(40 * col + 30 * row)
            ds = None
            args.extend(["--input", str(panel)])
    assert cli_main.main(args) == 0
    assert (tmp_path / "out/earth.pmtiles").is_file()
    assert json.loads((tmp_path / "out/earth.tilejson.json").read_text())["center"] == [0, 0, 1]
