import json
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings
from hypothesis import strategies as st

from planetarble.acquisition.hls import (
    HLSMosaicPlanner,
    HLSMosaicTask,
    HLSScene,
    iter_plan,
    select_scene_stack,
    split_plan_by_miniplanet,
    task_miniplanet_id,
)
from planetarble.core.models import HLSConfig


@given(st.integers(0, 4), st.integers(0, 16), st.integers(0, 16))
def test_planner_partition(z, cut, row):
    planner = HLSMosaicPlanner(HLSConfig(target_zoom=z, land_buffer_km=0.0))
    n = 1 << z
    cut = min(n, cut)
    full = list(planner.iter_tasks())
    assert full == list(planner.iter_tasks())
    row = min(n, row)
    parts = []
    for left, right in ((0, cut - 1), (cut, n - 1)):
        for top, bottom in ((0, row - 1), (row, n - 1)):
            tasks = list(planner._iter_tasks_in_range(left, right, top, bottom))
            assert all(left <= t.x <= right and top <= t.y <= bottom for t in tasks)
            parts.extend(tasks)
    assert len({(t.x, t.y) for t in parts}) == len(parts)
    assert sorted(parts, key=lambda t: (t.x, t.y)) == sorted(
        full, key=lambda t: (t.x, t.y)
    )


coord = st.integers(0, 1023)


@settings(max_examples=35, deadline=None)
@given(st.lists(st.tuples(coord, coord), max_size=20))
def test_split_preserves_each_task(points):
    tasks = [
        HLSMosaicTask.from_mapping(
            {
                "z": 10,
                "x": x,
                "y": y,
                "bbox": [0, 0, 1, 1],
                "start_date": "2024-04-01",
                "end_date": "2024-10-31",
            }
        )
        for x, y in points
    ]
    with TemporaryDirectory() as directory:
        path = Path(directory) / "plan.ndjson"
        path.write_text("".join(json.dumps(t.to_mapping()) + "\n" for t in tasks))
        out = path.parent / "split"
        paths = split_plan_by_miniplanet(path, out)
        assert set(paths) == {task_miniplanet_id(t) for t in tasks}
        for key, p in paths.items():
            assert list(iter_plan(p)) == [
                t for t in tasks if task_miniplanet_id(t) == key
            ]
        first = {k: p.read_bytes() for k, p in paths.items()}
        assert first == {
            k: p.read_bytes() for k, p in split_plan_by_miniplanet(path, out).items()
        }


@given(st.lists(st.none() | st.integers(0, 100), max_size=30), st.integers(-1, 12))
def test_stack_covers_date_bins(clouds, keep):
    scenes = [
        HLSScene(
            "hls2-s30",
            str(i),
            date(2024, 1, 1) + timedelta(days=i),
            cloud,
            (0, 0, 1, 1),
            {},
            None,
        )
        for i, cloud in enumerate(clouds)
    ]
    result = select_scene_stack(scenes, keep)
    assert result == select_scene_stack(scenes, keep)
    n = len(scenes)
    if keep <= 0 or keep >= n:
        assert result == scenes
        return
    assert result == select_scene_stack(scenes[::-1], keep)
    assert len(result) == keep
    for i, pick in enumerate(result):
        group = scenes[i * n // keep : (i + 1) * n // keep]
        assert pick == min(
            group, key=lambda s: 101 if s.cloud_cover is None else s.cloud_cover
        )
