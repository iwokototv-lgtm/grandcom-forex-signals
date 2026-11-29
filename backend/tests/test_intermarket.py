import asyncio

import pytest

from ml_engine import intermarket as im


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("INTERMARKET_CHECK", raising=False)
    im._cache["data"] = None
    im._cache["at"] = 0.0
    yield
    im._cache["data"] = None
    im._cache["at"] = 0.0


def _payload(closes):
    return {"chart": {"result": [{"indicators": {"quote": [{"close": closes}]}}]}}


def test_off_by_default():
    assert im.enabled() is False
    assert asyncio.run(im.get_snapshot()) == {}


def test_parse_chart_last_and_one_hour_change():
    out = im.parse_chart(_payload([100.0, 101.0, None, 102.0]))
    assert out == {"last": 102.0, "change_pct_1h": round((102 - 101) / 101 * 100, 4)}


def test_parse_chart_bad_shapes_return_none():
    assert im.parse_chart({}) is None
    assert im.parse_chart(_payload([100.0])) is None
    assert im.parse_chart(_payload([None, None])) is None


def test_snapshot_uses_fetch_and_caches(monkeypatch):
    monkeypatch.setenv("INTERMARKET_CHECK", "true")
    calls = []

    async def fake_fetch(sym):
        calls.append(sym)
        return {"last": 1.0, "change_pct_1h": 0.0}

    monkeypatch.setattr(im, "_fetch_one", fake_fetch)
    first = asyncio.run(im.get_snapshot())
    second = asyncio.run(im.get_snapshot())
    assert first == second == {"dxy": {"last": 1.0, "change_pct_1h": 0.0},
                               "us10y": {"last": 1.0, "change_pct_1h": 0.0}}
    assert calls == ["DX-Y.NYB", "%5ETNX"]


def test_fetch_error_is_fail_open(monkeypatch):
    monkeypatch.setenv("INTERMARKET_CHECK", "true")

    async def boom(sym):
        raise RuntimeError("network down")

    monkeypatch.setattr(im, "_fetch_one", boom)
    assert asyncio.run(im.get_snapshot()) == {"dxy": None, "us10y": None}
