import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from planetarble.acquisition.catalog import AssetCatalog
from planetarble.acquisition.download import DownloadResult
from planetarble.acquisition.manifest import (
    build_manifest,
    manifest_to_dict,
    write_manifest,
)
from planetarble.cli import checks
from planetarble.config import loader
from planetarble.core import models, reuse


def test_empty_manifest(tmp_path):
    m = build_manifest({})
    obj = manifest_to_dict(m)
    assert obj == dict(
        version="1.0",
        sources={},
        generation_params={},
        created_at=m.created_at.isoformat() + "+00:00",
    )
    path = tmp_path / "nested" / "m.json"
    write_manifest(m, path)
    assert path.read_text() == json.dumps(obj, indent=2, sort_keys=True)


def test_reuse(tmp_path):
    path = tmp_path / "asset"
    path.write_bytes(b"abc")
    key = reuse.recipe(reuse.content(path))
    assert not reuse.matches(path, key)
    reuse.record(path, key)
    assert reuse.matches(path, key)
    assert not reuse.matches(path, key + "!")
    path.write_bytes(b"abcd")
    assert not reuse.matches(path, key)


def test_manifest_preserves_falsey_fields_and_timezone(tmp_path):
    from datetime import datetime, timedelta, timezone

    from planetarble.core.models import AssetSource

    manifest = build_manifest({}, version="2", generation_params={"zero": 0})
    manifest.created_at = datetime(2020, 1, 1, 9, tzinfo=timezone(timedelta(hours=9)))
    manifest.sources["id"] = AssetSource("A", "file:///a", 0, license="")
    assert manifest_to_dict(manifest) == dict(
        version="2",
        generation_params={"zero": 0},
        created_at="2020-01-01T00:00:00+00:00",
        sources={"id": dict(name="A", url="file:///a", file_size=0, license="")},
    )


def test_manifest_real_fields(tmp_path):
    record = AssetCatalog.from_mapping(
        {
            "src": {
                "name": "A",
                "urls": ["file:///a"],
                "destination": "raw/a",
                "license": "MIT",
                "attribution": "example",
            }
        }
    ).get("src")
    result = DownloadResult(record, tmp_path, "file:///b", "abc", 7)
    m = build_manifest({"src": result}, generation_params={"q": 42}, version="test")
    assert manifest_to_dict(m)["sources"] == {
        "src": dict(
            name="A",
            url="file:///b",
            sha256="abc",
            file_size=7,
            license="MIT",
            attribution="example",
        )
    }


def test_time_is_utc(monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2020, 2, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(models, "datetime", clock)
    assert models.utc_now() == datetime(2020, 2, 1)
    clock.now.assert_called_once_with(timezone.utc)


def test_recipe_uses_tools_and_sorted_keys(tmp_path, monkeypatch):
    tool = tmp_path / "bin"
    tool.touch()
    which = Mock(return_value=str(tool))
    monkeypatch.setattr(reuse.shutil, "which", which)
    assert reuse.recipe(tmp_path, {"b": 1, "a": 2}) == reuse.digest(
        1,
        reuse.version("Pillow"),
        {str(tool): tool.stat().st_mtime_ns},
        (tmp_path, {"a": 2, "b": 1}),
    )
    assert {c.args[0] for c in which.call_args_list} == {
        "gdal",
        "gdalwarp",
        "gdal_translate",
        "gdal2mbtiles",
        "mb-util",
        "pmtiles",
    }
    assert reuse.stamp(tool) == (tool.stat().st_ino, 0, tool.stat().st_mtime_ns)


def test_center_and_types():
    for point in [[-180, -90], [180, 90]]:
        assert loader._parse_region_center(point) == tuple(point)
    for bad in [[-180.5, 0], [180.5, 0], [0, -90.5], [0, 90.5], "12", b"12"]:
        with pytest.raises(ValueError):
            loader._parse_region_center(bad)
    assert loader._scalar_type(int | None) is int
    assert loader._scalar_type(int | str) is None
    assert loader._scalar_type(int | str | None) is None
    assert loader._scalar_type(list[str] | None) is None
    assert loader._normalize_miniplanet("  ") is None
    assert loader._normalize_miniplanet(" name ") == "name"


@pytest.mark.parametrize(
    "data",
    [
        b"[]",
        b"null",
        b"1",
        b"{",
        b"\xff",
        b'{"scenes":"x","summary":{}}',
        b'{"scenes":[1],"summary":1}',
    ],
)
def test_invalid_json_guards(tmp_path, data):
    path = tmp_path / "test.json"
    for check in [
        checks._is_valid_hls_scene_manifest,
        checks._is_valid_sentinel2_scene_manifest,
        checks._is_valid_tilejson,
    ]:
        path.write_bytes(data)
        assert not check(path)
        assert not check(tmp_path / "absent")


def test_corrupt_sqlite(tmp_path):
    path = tmp_path / "bad.mbtiles"
    path.write_bytes(b"not sqlite")
    assert not checks._is_valid_mbtiles(path)
    assert checks._read_mbtiles_metadata(path) == {}


def test_section_boundaries(tmp_path):
    for suffix in ("json", "yml"):
        path = tmp_path / f"settings.{suffix}"
        data = {
            "processing": {"min_zoom": 30, "max_zoom": 30},
            "hls": {
                "target_zoom": 0,
                "collections": ["x"],
                "fallback_collections": ["y"],
                "spectral_bands": ["z"],
            },
            "sentinel2": {"assets": ["A"], "bbox": [-180, -90, 180, 90]},
            "copernicus": {"min_zoom": 0, "max_zoom": 0},
            "gsi_orthophotos": {"zoom": 30, "bbox": [-180, -90, 180, 90]},
        }
        path.write_text(json.dumps(data))
        cfg = loader.load_config(path)
        for section, fields in data.items():
            for key, value in fields.items():
                assert getattr(getattr(cfg, section), key) == (
                    tuple(value) if isinstance(value, list) else value
                )


@pytest.mark.parametrize(
    "body",
    [
        "processing: {min_zoom: null}",
        "hls: {plan_regions: [{bbox: [0,0,1,1]}]}",
        "sentinel2: {plan_regions: [{}]}",
        "copernicus: {bbox: null}",
        "processing: []",
        "[]",
        "false",
        "gsi_orthophotos: {zoom: 31}",
    ],
)
def test_invalid_required_fields(tmp_path, body):
    path = tmp_path / "config.yaml"
    path.write_text(body)
    with pytest.raises(ValueError):
        loader.load_config(path)


def test_plan_lookup_and_manifest_locations(tmp_path):
    cfg = Mock(data_dir=tmp_path, output_dir=tmp_path)
    cfg.hls.plan_region = cfg.sentinel2.plan_region = None
    cfg.hls.target_zoom = 5
    cfg.hls.plan_regions = [
        models.HLSPlanRegion("other"),
        models.HLSPlanRegion("here", center=(0, 0)),
    ]
    assert checks._hls_region_center(cfg, "here") == (0, 0)
    assert checks._hls_region_center(cfg, "missing") is None
    assert checks._find_hls_plan_region(cfg, None) is None
    assert (
        checks._resolve_hls_plan_path(cfg, None)
        == tmp_path / "plans/hls_z5_plan.ndjson"
    )
    for section, func in [
        ("hls", checks._resolve_hls_scene_manifest_path),
        ("sentinel2", checks._resolve_sentinel2_scene_manifest_path),
    ]:
        for name in [None, "here"]:
            suffix = "_here" if name else ""
            assert (
                func(cfg, name)
                == tmp_path / "processing" / f"{section}_scene_manifest{suffix}.json"
            )


def test_layer_priority_and_fallback(tmp_path):
    listed, extra, last = [
        tmp_path / f"copernicus_{s}_cog.tif" for s in ("z", "a", "b")
    ]
    for path in [last, extra, listed]:
        path.touch()
    layer = models.CopernicusLayerConfig("z")
    assert checks._resolve_copernicus_cog(
        tmp_path, [layer, layer, models.CopernicusLayerConfig("missing")]
    ) == [listed, extra, last]
    assert checks._resolve_copernicus_cog(tmp_path, []) == [extra, last, listed]


def test_verify_file_size(tmp_path, monkeypatch):
    path = tmp_path / "map.pmtiles"
    monkeypatch.setattr(checks.shutil, "which", lambda _: "pmtiles")
    run = Mock()
    monkeypatch.setattr(checks.subprocess, "run", run)
    path.touch()
    assert not checks._is_valid_pmtiles(path)
    run.assert_not_called()
    path.write_bytes(b"x")
    assert checks._is_valid_pmtiles(path)
    run.assert_called_once_with(
        ["pmtiles", "verify", str(path)], check=True, capture_output=True
    )


@pytest.mark.parametrize("section", ["sentinel2", "hls"])
def test_region_source_and_flags(tmp_path, section):
    path = tmp_path / "cfg.yml"
    region = dict(
        name="site",
        land_only=True,
        miniplanet=" 01 ",
        bbox=[0, 0, 1, 1],
        natural_earth=dict(dataset="areas", where="id=2", path="area.shp"),
    )
    path.write_text(
        json.dumps({section: dict(plan_regions=[region, dict(name="world")])})
    )
    site, world = getattr(loader.load_config(path), section).plan_regions
    assert site == models.HLSPlanRegion(
        "site",
        (0, 0, 1, 1),
        models.NaturalEarthRegion("areas", "id=2", "area.shp"),
        "01",
        True,
    )
    assert world == models.HLSPlanRegion("world")
    for bad in (
        0,
        {"name": " "},
        {"name": "x", "natural_earth": 1},
        {"name": "x", "land_only": "false"},
    ):
        path.write_text(json.dumps({section: dict(plan_regions=[bad])}))
        with pytest.raises(ValueError):
            loader.load_config(path)


def test_config_defaults_and_numeric_types(tmp_path):
    path = tmp_path / "cfg.yml"
    path.touch()
    cfg = loader.load_config(path)
    assert (cfg.data_dir, cfg.temp_dir, cfg.output_dir) == (
        tmp_path / "data",
        tmp_path / "tmp",
        tmp_path / "output",
    )
    for section in ["modis", "viirs"]:
        path.write_text(
            json.dumps(
                {section: dict(tiles=["a", "b"], scale_min=2, scale_max=8, gamma=3)}
            )
        )
        value = getattr(loader.load_config(path), section)
        assert value.tiles == ("a", "b")
        assert (value.scale_min, value.scale_max, value.gamma) == (2, 8, 3)
        assert all(
            type(x) is float for x in (value.scale_min, value.scale_max, value.gamma)
        )
    for bad in (True, "no", []):
        with pytest.raises(ValueError):
            loader._check_scalar_types(
                "processing", models.ProcessingConfig(hillshade_opacity=bad)
            )


def test_sentinel_skips_non_object_scene(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps({"scenes": [None, {"assets": {"red": "url"}}], "summary": {}})
    )
    assert checks._is_valid_sentinel2_scene_manifest(path, required_assets=["RED"])


@pytest.mark.parametrize(
    ("section", "keys"),
    [
        (
            "copernicus",
            "rate_limit_min_interval_seconds request_interval_seconds backoff_factor",
        ),
        ("sentinel2", "max_cloud backoff_factor"),
        ("hls", "max_cloud fallback_max_cloud land_buffer_km backoff_factor"),
        (
            "ocean",
            "hillshade_azimuth hillshade_altitude hillshade_strength viirs_blend_percent viirs_max_fraction",
        ),
        ("gsi_orthophotos", "lat lon width_m height_m rate_limit_seconds"),
    ],
)
def test_numeric_settings_restored(tmp_path, section, keys):
    path = tmp_path / "cfg.yml"
    settings = {key: i for i, key in enumerate(keys.split(), 1)}
    path.write_text(json.dumps({section: settings}))
    config = getattr(loader.load_config(path), section)
    for key, value in settings.items():
        actual = getattr(config, key)
        assert type(actual) is float and actual == value


@pytest.mark.parametrize("value", ["null", "{}", "false", "1"])
def test_plan_regions_must_be_a_list(tmp_path, value):
    path = tmp_path / "cfg.yml"
    path.write_text(f"hls:\n  plan_regions: {value}")
    with pytest.raises(ValueError, match="hls.plan_regions"):
        loader.load_config(path)


def test_manifest_creates_parents_and_updates_existing_file(tmp_path):
    path = tmp_path / "nested" / "output" / "manifest.json"
    for version in ("first", "updated"):
        write_manifest(build_manifest({}, version=version), path)
        assert json.loads(path.read_text())["version"] == version


def test_pmtiles_unavailable(tmp_path, monkeypatch):
    archive = tmp_path / "data.pmtiles"
    archive.write_bytes(b"x")
    lookup = Mock(return_value=None)
    monkeypatch.setattr(checks.shutil, "which", lookup)
    assert not checks._is_valid_pmtiles(archive)
    lookup.assert_called_once_with("pmtiles")


def test_plan_center_and_integer_type(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("hls: {plan_regions: [{name: test, center: [0, 90]}]}")
    assert loader.load_config(path).hls.plan_regions[0].center == (0, 90)
    for value in ["true", "1.1", "[]"]:
        path.write_text(f"processing: {{tile_quality: {value}}}")
        with pytest.raises(ValueError, match="tile_quality"):
            loader.load_config(path)


@pytest.mark.parametrize("section", ["hls", "sentinel2"])
def test_bad_region_bounds_include_section(tmp_path, section):
    path = tmp_path / "config.yml"
    path.write_text(f"{section}: {{plan_regions: [{{name: site, bbox: [1, 1, 0, 0]}}]}}")
    with pytest.raises(ValueError, match=rf"{section}\.plan_regions\.bbox"):
        loader.load_config(path)


def test_is_valid_mbtiles_rejects_corrupt_sqlite_file(tmp_path):
    bad = tmp_path / "corrupt.mbtiles"
    bad.write_bytes(b"not a valid sqlite database file")
    assert checks._is_valid_mbtiles(bad) is False


def test_sentinel2_plan_region_ignores_center(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("sentinel2: {plan_regions: [{name: site, center: [139.7, 35.7]}]}")
    assert loader.load_config(path).sentinel2.plan_regions[0].center is None


def test_scalar_type_check_continues_past_valid_fields(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("processing: {min_zoom: 0, max_zoom: 'bad'}")
    with pytest.raises(ValueError, match="max_zoom"):
        loader.load_config(path)


def test_download_xyz_tiles_counts_all_cached_and_creates_nested_out_dir(tmp_path):
    from unittest.mock import MagicMock

    from planetarble.acquisition.tiles import download_xyz_tiles

    out_dir = tmp_path / "nested" / "tiles"
    for x in (0, 1):
        tile_path = out_dir / "1" / str(x) / "0.jpg"
        tile_path.parent.mkdir(parents=True, exist_ok=True)
        tile_path.write_bytes(b"cached")

    http_get = MagicMock()
    stats = download_xyz_tiles(
        [(1, 0, 0), (1, 1, 0)],
        template="https://example.test/{z}/{x}/{y}.jpg",
        out_dir=out_dir,
        workers=1,
        retries=1,
        http_get=http_get,
        sleep=lambda _: None,
    )
    assert stats.cached == 2
    http_get.assert_not_called()


def test_download_xyz_tiles_cooldown_wait_is_bounded(tmp_path):
    from planetarble.acquisition.tiles import download_xyz_tiles

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b"") -> None:
            self.status_code = status_code
            self.content = content
            self.headers: dict[str, str] = {}

    calls = 0

    def fake_get(url: str, timeout: int):
        nonlocal calls
        calls += 1
        if calls == 1:
            return FakeResp(429)
        return FakeResp(200, b"tiledata")

    sleeps: list[float] = []
    out_dir = tmp_path / "nested" / "cooldown_tiles"
    stats = download_xyz_tiles(
        [(0, 0, 0)],
        template="https://example.test/{z}/{x}/{y}.jpg",
        out_dir=out_dir,
        workers=1,
        retries=2,
        cooldown_s=5.0,
        http_get=fake_get,
        sleep=sleeps.append,
    )
    assert stats.ok == 1
    assert stats.blocked == 1
    assert out_dir.is_dir()
    assert sleeps and all(0.0 < s <= 10.0 for s in sleeps)
