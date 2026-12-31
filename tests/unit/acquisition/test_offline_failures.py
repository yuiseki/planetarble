import json
import math
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from planetarble.acquisition import copernicus as cp
from planetarble.acquisition import gsi, mpc
from planetarble.acquisition import openaerialmap as oam
from planetarble.acquisition.hls import HLSSTACClient
from planetarble.core.models import CopernicusConfig


def response(code=200, body=b"image", **headers):
    return SimpleNamespace(
        status_code=code, content=body, text="failure", headers=headers
    )


@pytest.mark.parametrize(
    "bad",
    [
        response(429),
        response(500),
        response(502),
        response(503),
        requests.Timeout(),
        response(body=b""),
        response(**{"Content-Length": "9"}),
    ]
    + [
        response(429, **{"Retry-After": x})
        for x in ("0", "NaN", "inf", "-1", "oops", "200")
    ],
)
def test_copernicus_recovery(tmp_path, bad, monkeypatch):
    session = Mock()
    session.get.side_effect = [bad, response()]
    waits = []
    monkeypatch.setattr(cp.time, "sleep", waits.append)
    dest = tmp_path / "tile.jpg"
    assert cp._fetch_tile(
        session=session,
        base_url="mock",
        params={},
        timeout=1,
        credentials=None,
        config=CopernicusConfig(
            max_retries=2, request_interval_seconds=0.1, backoff_factor=2
        ),
        layer_name="L",
        zoom=1,
        x=0,
        y=0,
        destination=dest,
        rate_limiter=None,
    ) == (True, 200)
    assert session.get.call_count == 2 and dest.read_bytes() == b"image"
    assert all(math.isfinite(delay) and delay >= 0 for delay in waits)


@pytest.mark.parametrize("xml", ["", "<WMS>", "<bad></other>"])
def test_malformed_xml(xml):
    with pytest.raises(cp.CopernicusAccessError):
        cp.list_wms_layers(xml)


@pytest.mark.parametrize(
    "bad",
    [response(i) for i in (429, 500, 502, 503)]
    + [requests.Timeout(), response(body=b""), response(**{"Content-Length": "8"})],
)
def test_gsi_does_not_cache_invalid_tiles(tmp_path, bad, monkeypatch):
    session = Mock()
    session.get.side_effect = [bad]
    monkeypatch.setattr(gsi.requests, "Session", lambda: session)
    with pytest.raises(gsi.GSIError):
        gsi._download_tiles(
            tmp_dir=tmp_path,
            tile_template="mock/{z}/{x}/{y}.jpg",
            tile_triplets=[(1, 0, 0)],
            timeout=1,
            rate_limit_seconds=0,
        )
    assert not list(tmp_path.rglob("*.jpg"))


@pytest.mark.parametrize(
    "data", [None, [], {}, {"token": 123}, {"token": " "}, ValueError("json")]
)
def test_mpc_bad_json(monkeypatch, data):
    reply = response()
    reply.json = Mock(side_effect=[data])
    monkeypatch.setattr(mpc.requests, "get", Mock(return_value=reply))
    with pytest.raises(mpc.MPCError):
        mpc.fetch_sas_token("collection", timeout=1)


@pytest.mark.parametrize(
    "data",
    [
        "{",
        b"\xff",
        "null",
        "[]",
        '{"generated_at":5}',
        '{"generated_at":"2024-01-01"}',
        json.dumps(dict(generated_at="2099-01-01T00:00:00Z", items=[{}])),
    ],
)
def test_stac_cache_miss_on_corruption(tmp_path, data):
    client = object.__new__(HLSSTACClient)
    client._cache_dir = tmp_path
    client._cache_ttl = timedelta(days=1)
    (tmp_path / "key.json").write_bytes(
        data if isinstance(data, bytes) else data.encode()
    )
    assert client._load_cache_items("key") is None


@pytest.mark.parametrize("bad", [None, [], {"results": 1}])
def test_invalid_oam_container(bad):
    session = Mock()
    session.get.return_value.json.return_value = bad
    with pytest.raises(ValueError):
        oam.query_oam((0, 0, 1, 1), session=session)


def test_oam_skips_broken_entries():
    valid = {"uuid": "a", "bbox": [0, 0, 1, 1], "gsd": 1}
    assert [
        x.cog_url
        for x in oam.parse_oam_results({"results": [dict(valid, gsd="bad"), valid]})
    ] == ["a"]


@pytest.mark.parametrize(
    "data", [[], None, ValueError(), {"access_token": 1}, {"access_token": " "}]
)
def test_bad_token_response(monkeypatch, data):
    reply = response()
    reply.json = Mock(side_effect=[data])
    monkeypatch.setattr(cp.requests, "post", Mock(return_value=reply))
    with pytest.raises(cp.CopernicusAuthError):
        cp.request_access_token(cp.CopernicusCredentials("a", "b", "c"))
