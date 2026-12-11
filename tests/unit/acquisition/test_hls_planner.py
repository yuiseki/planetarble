import json
from pathlib import Path

import pytest

from planetarble.acquisition.hls import (
    HLSMosaicPlanner,
    _bbox_to_geometry,
    _geom_intersects_bbox,
)
from planetarble.core.models import HLSConfig


def test_hls_planner_writes_plan(tmp_path: Path) -> None:
    config = HLSConfig(target_zoom=2, land_buffer_km=0.0)
    planner = HLSMosaicPlanner(config)
    summary = planner.write_plan(tmp_path / "plan.ndjson")

    assert summary.path.exists()
    assert summary.tile_count > 0

    first_line = summary.path.read_text(encoding="utf-8").splitlines()[0]
    assert "\"z\":" in first_line


def test_hls_planner_region_envelope_matches_full_scan(tmp_path: Path) -> None:
    pytest.importorskip("osgeo.ogr")

    config = HLSConfig(target_zoom=5, land_buffer_km=0.0)
    planner = HLSMosaicPlanner(config)
    region = _bbox_to_geometry((138.9, 35.5, 140.2, 36.2))

    expected = [
        (t.z, t.x, t.y)
        for t in planner.iter_tasks()
        if _geom_intersects_bbox(region, t.bbox)
    ]

    summary = planner.write_plan(tmp_path / "region_plan.ndjson", region_geometry=region)
    actual = [
        (row["z"], row["x"], row["y"])
        for row in (
            json.loads(line)
            for line in summary.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    ]

    assert actual == expected
    assert summary.tile_count == len(expected) > 0
