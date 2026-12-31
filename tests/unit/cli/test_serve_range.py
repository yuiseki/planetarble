"""HTTP Range support of the `planetarble serve` tile server.

pmtiles.js reads archives with Range requests, so these behaviours decide
whether the viewer can load a planet at all.
"""

from __future__ import annotations

import functools
import http.client
import http.server
import socket
import threading
from pathlib import Path

import pytest

from planetarble.cli.serve import _RangeRequestHandler

BODY = bytes(range(10))  # 10 bytes: 00 01 .. 09


class _QuietHandler(_RangeRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - signature from BaseHTTPRequestHandler
        pass


@pytest.fixture
def server(tmp_path: Path):
    (tmp_path / "planet.pmtiles").write_bytes(BODY)
    handler = functools.partial(_QuietHandler, directory=str(tmp_path))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def _request(port: int, method: str = "GET", range_header: str | None = None, path: str = "/planet.pmtiles"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Range": range_header} if range_header else {}
    conn.request(method, path, headers=headers)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp, body


def test_full_get_advertises_ranges(server: int) -> None:
    resp, body = _request(server)
    assert resp.status == 200
    assert resp.getheader("Accept-Ranges") == "bytes"
    assert body == BODY


@pytest.mark.parametrize(
    ("header", "content_range", "expected"),
    [
        ("bytes=0-3", "bytes 0-3/10", BODY[0:4]),
        ("BYTES=9-", "bytes 9-9/10", BODY[9:]),
        ("bytes=5-", "bytes 5-9/10", BODY[5:]),
        ("bytes=-4", "bytes 6-9/10", BODY[6:]),
        ("bytes=8-100", "bytes 8-9/10", BODY[8:]),
        ("bytes=-100", "bytes 0-9/10", BODY),
        ("bytes=2-3,6-7", "bytes 2-3/10", BODY[2:4]),  # only the first range is served
    ],
)
def test_partial_content(server: int, header: str, content_range: str, expected: bytes) -> None:
    resp, body = _request(server, range_header=header)
    assert resp.status == 206
    assert resp.getheader("Content-Range") == content_range
    assert resp.getheader("Content-Length") == str(len(expected))
    assert body == expected


@pytest.mark.parametrize("header", ["bytes=10-", "bytes=5-2", "bytes=-0", "bytes=abc-", "bytes=1-x", "items=0-1"])
def test_unsatisfiable_or_malformed_range_is_416(server: int, header: str) -> None:
    resp, _ = _request(server, range_header=header)
    assert resp.status == 416


def test_head_with_range_sends_headers_only(server: int) -> None:
    # http.client never reads a body for HEAD, so look at the raw bytes.
    with socket.create_connection(("127.0.0.1", server), timeout=5) as sock:
        sock.sendall(b"HEAD /planet.pmtiles HTTP/1.0\r\nRange: bytes=0-3\r\n\r\n")
        raw = b""
        while chunk := sock.recv(4096):
            raw += chunk
    head, _, body = raw.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 206")
    assert b"Content-Length: 4" in head
    assert body == b""


def test_missing_file_is_404(server: int) -> None:
    resp, _ = _request(server, path="/nope.pmtiles", range_header="bytes=0-1")
    assert resp.status == 404


@pytest.mark.parametrize("header", [None, "bytes=0-3", "bytes=50-60"])
def test_every_opened_file_is_closed(server: int, monkeypatch, header) -> None:
    # A long-running server must not leak a descriptor per request
    # (the 416 path used to return without closing the file).
    import builtins

    import planetarble.cli.serve as serve_module

    opened = []

    def tracking_open(*args, **kwargs):
        handle = builtins.open(*args, **kwargs)
        opened.append(handle)
        return handle

    monkeypatch.setattr(serve_module, "open", tracking_open, raising=False)
    finished = threading.Event()
    original = _QuietHandler.finish

    def finish(handler):
        original(handler)
        finished.set()

    monkeypatch.setattr(_QuietHandler, "finish", finish)
    _request(server, range_header=header)
    assert finished.wait(timeout=5)
    assert opened and all(handle.closed for handle in opened)


@pytest.mark.parametrize(
    "value",
    [
        "-0",
        "--1",
        "+1-3",
        "1-+2",
        "1_0-",
        "0-1_0",
        "2-1",
        "10-10",
        "0- 1",
        "-",
        "0--1",
        "9" * 4500 + "-",
    ],
)
def test_strict_byte_ranges(server, value):
    response, body = _request(server, range_header="bytes=" + value)
    assert response.status == 416
    assert response.getheader("Content-Range") == "bytes */10"
    assert body == b""
    assert response.getheader("Content-Length") == "0"


def test_empty_file_suffix(server, tmp_path):
    (tmp_path / "planet.pmtiles").write_bytes(b"")
    response, _ = _request(server, range_header="bytes=-2")
    assert response.status == 416
    assert response.getheader("Content-Range") == "bytes */0"
