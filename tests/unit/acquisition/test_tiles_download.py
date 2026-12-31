"""Tests for the parallel XYZ tile downloader (injected getter, no network)."""

from __future__ import annotations

from pathlib import Path

from planetarble.acquisition.tiles import download_xyz_tiles, tile_path


class _Resp:
    def __init__(self, status_code: int, content: bytes = b"") -> None:
        self.status_code = status_code
        self.content = content


def test_skips_cached_counts_ok_and_404(tmp_path: Path) -> None:
    # pre-create a cached tile (8,1,3)
    p = tile_path(tmp_path, 8, 1, 3, "jpg")
    p.parent.mkdir(parents=True)
    p.write_bytes(b"cached")

    def fake_get(url: str, timeout: int):
        return _Resp(200, b"img") if url.endswith("8/1/1.jpg") else _Resp(404)

    stats = download_xyz_tiles(
        [(8, 1, 1), (8, 1, 2), (8, 1, 3)],
        out_dir=tmp_path,
        template="http://x/{z}/{x}/{y}.jpg",
        ext="jpg",
        workers=3,
        http_get=fake_get,
        sleep=lambda s: None,
    )
    assert stats.ok == 1
    assert stats.http_404 == 1
    assert stats.cached == 1
    assert tile_path(tmp_path, 8, 1, 1, "jpg").read_bytes() == b"img"
    assert stats.downloaded_bytes == 3  # len(b"img")


def test_cooldown_then_recovers_on_block(tmp_path: Path) -> None:
    calls = {"n": 0}

    def fake_get(url: str, timeout: int):
        calls["n"] += 1
        if calls["n"] <= 2:  # blocked twice, then succeeds
            return _Resp(429)
        return _Resp(200, b"ok")

    stats = download_xyz_tiles(
        [(10, 5, 5)],
        out_dir=tmp_path,
        template="http://x/{z}/{x}/{y}.jpg",
        workers=1,
        retries=5,
        http_get=fake_get,
        sleep=lambda s: None,
    )
    assert stats.ok == 1
    assert stats.blocked == 2  # cooled down twice before succeeding
    assert calls["n"] == 3


def test_invalid_http_payload_never_cached(tmp_path):
    from types import SimpleNamespace

    for data in (b"", b"x", b"abc"):
        result = download_xyz_tiles(
            [(1, 0, 1)],
            out_dir=tmp_path,
            template="mock",
            workers=1,
            retries=1,
            http_get=lambda *args, data=data: SimpleNamespace(
                status_code=200, content=data, headers={"Content-Length": "2"}
            ),
            sleep=lambda _: None,
        )
        assert (result.failed, result.ok, result.downloaded_bytes) == (1, 0, 0)
        assert not tile_path(tmp_path, 1, 0, 1, "jpg").exists()


def test_transient_errors_recover(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    for status in (500, 502, 503, 429, TimeoutError()):
        getter = Mock(
            side_effect=[
                status
                if isinstance(status, Exception)
                else SimpleNamespace(status_code=status),
                _Resp(200, b"ok"),
            ]
        )
        stored = []
        stats = download_xyz_tiles(
            [(1, 0, 1)],
            sink=lambda *args, stored=stored: stored.append(args),
            template="mock",
            workers=1,
            retries=2,
            http_get=getter,
            sleep=lambda _: None,
        )
        assert stored == [(1, 0, 1, b"ok")]
        assert stats.ok == 1 and stats.failed == 0


def test_cache_and_default_session(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import requests

    session = Mock()
    session.get.return_value = _Resp(200, b"data")
    factory = Mock(return_value=session)
    monkeypatch.setattr(requests, "Session", factory)
    for y, body in enumerate([b"", b"x"]):
        p = tile_path(tmp_path, 2, 0, y, "png")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    stats = download_xyz_tiles(
        [(2, 0, i) for i in range(3)],
        template="mock/{z}/{x}/{y}",
        out_dir=tmp_path,
        workers=1,
        retries=1,
        ext="png",
        user_agent="test",
        timeout=7,
        sleep=lambda _: None,
    )
    factory.assert_called_once_with()
    session.headers.update.assert_called_once_with({"User-Agent": "test"})
    assert [c.args for c in session.get.call_args_list] == [
        ("mock/2/0/0",),
        ("mock/2/0/2",),
    ]
    assert all(c.kwargs == {"timeout": 7} for c in session.get.call_args_list)
    assert (stats.ok, stats.cached, stats.downloaded_bytes) == (2, 1, 8)


def test_blocked_and_exhausted():
    for code in (403, 429, 503):
        calls = []

        def blocked(url, timeout, code=code, calls=calls):
            calls.append(url)
            return _Resp(code)

        stats = download_xyz_tiles(
            [(0, 0, 0)],
            template="mock",
            sink=lambda *a: None,
            http_get=blocked,
            workers=1,
            retries=2,
            sleep=lambda _: None,
        )
        assert calls == ["mock", "mock"]
        assert (stats.failed, stats.blocked, stats.ok, stats.error) == (1, 2, 0, 0)


def test_no_destination_or_workers(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="out_dir or sink"):
        download_xyz_tiles([], template="mock")
    for params in ({"workers": 0}, {"retries": 0}, {"workers": -1}):
        with pytest.raises(ValueError):
            download_xyz_tiles([], template="mock", out_dir=tmp_path, **params)


def test_transient_retry_budget_and_cooldown(tmp_path, monkeypatch):
    from planetarble.acquisition import tiles

    assert tile_path(tmp_path, 3, 2, 1, "png") == tmp_path / "3/2/1.png"
    monkeypatch.setattr(tiles.random, "random", lambda: 0.25)
    monkeypatch.setattr(tiles.time, "monotonic", lambda: 0.0)
    for status, expected in [(500, [1.25]), (429, [1.25, 0.75, 2.25])]:
        waits = []
        progress = []
        result = download_xyz_tiles(
            [(3, 2, 1)],
            out_dir=tmp_path,
            template="mock",
            workers=1,
            retries=2,
            http_get=lambda *args, status=status: _Resp(status),
            sleep=waits.append,
            cooldown_s=0.5,
            on_progress=progress.append,
        )
        assert result.failed == 1
        assert waits == expected
        assert progress == [result]


def test_progress_while_waiting_for_first_tile(tmp_path):
    import threading

    progress = threading.Event()
    reports = []

    def report(stats):
        reports.append(stats.ok)
        progress.set()

    def get(url, timeout):
        if timeout != 30 or not progress.wait(0.5):
            return _Resp(404)
        return _Resp(200, b"body")

    output = tmp_path / "nested" / "tiles"
    stats = download_xyz_tiles(
        [(1, 1, 1)],
        template="mock",
        out_dir=output,
        http_get=get,
        workers=1,
        on_progress=report,
        report_every=0.01,
    )
    assert stats.ok == 1 and reports[0] == 0 and reports[-1] == 1
    assert (output / "1/1/1.jpg").read_bytes() == b"body"


def test_timeout_backoff_before_success(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from planetarble.acquisition import tiles

    monkeypatch.setattr(tiles.random, "random", lambda: 0.5)
    for error in [TimeoutError(), _Resp(502)]:
        waits = []
        get = Mock(side_effect=[error, error, _Resp(200, b"body")])
        result = download_xyz_tiles(
            [(1, 1, 0)],
            template="mock",
            out_dir=tmp_path / str(id(error)),
            workers=1,
            retries=3,
            http_get=get,
            sleep=waits.append,
        )
        assert (result.error, result.failed, result.ok) == (2, 0, 1)
        assert waits == [1.5, 2.5]
