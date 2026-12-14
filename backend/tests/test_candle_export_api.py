"""Historical candle export: auth, symbols, timeframes, ranges, CSV, upstream failures.

Uses a standalone FastAPI app with only the export router, so gold_server_v3
(DB, scheduler) is not started. Upstream calls are replaced by a fake fetch.
"""

from datetime import date
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import candle_export_api as cea

TOKEN = "export-test-token-123"
TODAY = date(2026, 11, 30)


@pytest.fixture
def app():
    a = FastAPI()
    a.include_router(cea.router)
    return a


@pytest.fixture
def client(app, monkeypatch):
    monkeypatch.setenv("EXPORT_TOKEN", TOKEN)
    monkeypatch.setenv("TWELVE_DATA_API_KEY", "upstream-key-SECRET")
    cea._rate_hits.clear()
    return TestClient(app)


def _params(**over):
    p = {"symbol": "XAUUSD", "interval": "H1", "start": "2024-01-01", "end": "2024-01-03"}
    p.update(over)
    return p


def _auth(token=TOKEN):
    return {"X-Export-Token": token}


async def _fake_fetch(symbol, interval, s, e, apikey):
    return [
        {"datetime": "2024-01-02 10:00:00", "open": "2000.1", "high": "2001.0",
         "low": "1999.5", "close": "2000.7", "volume": "120"},
        {"datetime": "2024-01-02 09:00:00", "open": "1999.0", "high": "2000.0",
         "low": "1998.0", "close": "1999.5", "volume": "98"},
    ]


# --- authentication -------------------------------------------------------

def test_refused_when_export_token_unset(client, monkeypatch):
    monkeypatch.delenv("EXPORT_TOKEN", raising=False)
    r = client.get("/api/candles/export", params=_params(), headers=_auth())
    assert r.status_code == 503


def test_refused_without_header(client):
    r = client.get("/api/candles/export", params=_params())
    assert r.status_code == 401


def test_refused_with_wrong_token(client):
    r = client.get("/api/candles/export", params=_params(), headers=_auth("wrong"))
    assert r.status_code == 401


def test_backtest_token_is_not_accepted(client, monkeypatch):
    monkeypatch.setenv("BACKTEST_TOKEN", "some-backtest-token")
    r = client.get("/api/candles/export", params=_params(), headers=_auth("some-backtest-token"))
    assert r.status_code == 401


def test_token_not_accepted_in_query_string(client):
    r = client.get("/api/candles/export", params={**_params(), "x_export_token": TOKEN})
    assert r.status_code == 401


# --- symbols and timeframes ----------------------------------------------

@pytest.mark.parametrize("symbol", ["EURUSD", "xauusd", "", "XAU/USD"])
def test_invalid_symbol_rejected(client, symbol):
    r = client.get("/api/candles/export", params=_params(symbol=symbol), headers=_auth())
    assert r.status_code == 400


@pytest.mark.parametrize("interval", ["M15", "h1", "1day", ""])
def test_invalid_interval_rejected(client, interval):
    r = client.get("/api/candles/export", params=_params(interval=interval), headers=_auth())
    assert r.status_code == 400


def test_supported_pairs_and_timeframes_map_to_upstream_names():
    assert cea.SYMBOLS == {"XAUUSD": "XAU/USD", "XAUEUR": "XAU/EUR"}
    assert cea.INTERVALS == {"H1": "1h", "H4": "4h", "D1": "1day"}


# --- date ranges ----------------------------------------------------------

@pytest.mark.parametrize("start,end", [
    ("2024-02-30", "2024-03-01"),   # not a real date
    ("2024/01/01", "2024-01-03"),   # wrong format
    ("2024-01-05", "2024-01-03"),   # end before start
])
def test_bad_dates_rejected(client, start, end):
    r = client.get("/api/candles/export", params=_params(start=start, end=end), headers=_auth())
    assert r.status_code == 400


def test_future_end_rejected():
    with pytest.raises(Exception) as exc:
        cea._parse_range("2026-11-01", "2026-12-31", today=TODAY)
    assert getattr(exc.value, "status_code", None) == 400


def test_span_limit_enforced():
    with pytest.raises(Exception) as exc:
        cea._parse_range("2020-01-01", "2026-11-30", today=TODAY)
    assert getattr(exc.value, "status_code", None) == 400


def test_full_requested_range_accepted():
    s, e = cea._parse_range("2024-01-01", "2026-11-30", today=TODAY)
    assert (s, e) == (date(2024, 1, 1), date(2026, 11, 30))


def test_chunks_cover_range_without_gaps_or_overlap():
    s, e = date(2024, 1, 1), date(2026, 11, 30)
    for interval in cea.INTERVALS:
        chunks = cea._chunks(s, e, interval)
        assert chunks[0][0] == s and chunks[-1][1] == e
        for (a0, a1), (b0, b1) in zip(chunks, chunks[1:]):
            assert b0 == a1.fromordinal(a1.toordinal() + 1)
        # each chunk stays below the upstream row cap for hourly data (about 24 bars/day)
        assert max((b - a).days + 1 for a, b in chunks) * 24 <= cea.UPSTREAM_OUTPUTSIZE or interval != "H1"


# --- CSV formatting -------------------------------------------------------

def test_csv_header_order_utc_format_and_sorting():
    text, count = cea.build_csv([
        {"datetime": "2024-01-02 10:00:00", "open": "2000.1", "high": "2001", "low": "1999.5", "close": "2000.7", "volume": "120"},
        {"datetime": "2024-01-02 09:00:00", "open": "1999", "high": "2000", "low": "1998", "close": "1999.5", "volume": "98"},
    ], "H1")
    lines = text.strip().split("\n")
    assert lines[0] == "datetime,open,high,low,close,volume"
    assert lines[1].startswith("2024-01-02 09:00:00,")
    assert lines[2].startswith("2024-01-02 10:00:00,")
    assert count == 2


def test_daily_bars_get_midnight_time():
    text, _ = cea.build_csv([
        {"datetime": "2024-01-02", "open": "2000", "high": "2010", "low": "1990", "close": "2005", "volume": "5000"},
    ], "D1")
    assert text.split("\n")[1] == "2024-01-02 00:00:00,2000.0,2010.0,1990.0,2005.0,5000"


def test_duplicate_timestamps_collapsed():
    row = {"datetime": "2024-01-02 09:00:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "1"}
    text, count = cea.build_csv([row, dict(row)], "H1")
    assert count == 1
    assert len(text.strip().split("\n")) == 2


def test_malformed_rows_are_skipped():
    text, count = cea.build_csv([
        {"datetime": "not-a-date", "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
        {"datetime": "2024-01-02 09:00:00", "open": "x", "high": "2", "low": "0.5", "close": "1.5"},
        {"datetime": "2024-01-02 10:00:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": ""},
    ], "H1")
    assert count == 1
    assert text.strip().split("\n")[1].endswith(",")  # missing volume left empty, not invented


def test_export_returns_csv_end_to_end(client):
    with patch.object(cea, "_fetch_chunk", side_effect=_fake_fetch), \
         patch.object(cea, "UPSTREAM_PAUSE_S", 0):
        r = client.get("/api/candles/export", params=_params(), headers=_auth())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["x-row-count"] == "2"
    assert "XAUUSD_H1.csv" in r.headers["content-disposition"]
    assert r.text.split("\n")[0] == "datetime,open,high,low,close,volume"


def test_response_never_contains_api_key(client):
    async def leaky(symbol, interval, s, e, apikey):
        raise cea.HTTPException(status_code=502, detail="Upstream error code 401")
    with patch.object(cea, "_fetch_chunk", side_effect=leaky):
        r = client.get("/api/candles/export", params=_params(), headers=_auth())
    assert "upstream-key-SECRET" not in r.text
    assert TOKEN not in r.text


# --- upstream failures ----------------------------------------------------

class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _Session:
    def __init__(self, resp=None, exc=None):
        self._resp, self._exc = resp, exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, *a, **k):
        if self._exc:
            raise self._exc
        return self._resp


def _run_fetch(monkeypatch, resp=None, exc=None):
    import asyncio
    monkeypatch.setattr(cea.aiohttp, "ClientSession", lambda *a, **k: _Session(resp, exc))
    return asyncio.run(cea._fetch_chunk("XAU/USD", "1h", date(2024, 1, 1), date(2024, 1, 2), "k"))


def test_upstream_error_payload_maps_to_502(monkeypatch):
    with pytest.raises(cea.HTTPException) as exc:
        _run_fetch(monkeypatch, resp=_Resp(200, {"status": "error", "code": 401, "message": "bad key"}))
    assert exc.value.status_code == 502
    assert "bad key" not in exc.value.detail  # upstream message not echoed


def test_upstream_http_error_maps_to_502(monkeypatch):
    with pytest.raises(cea.HTTPException) as exc:
        _run_fetch(monkeypatch, resp=_Resp(500, {}))
    assert exc.value.status_code == 502


def test_upstream_timeout_maps_to_504(monkeypatch):
    import asyncio
    with pytest.raises(cea.HTTPException) as exc:
        _run_fetch(monkeypatch, exc=asyncio.TimeoutError())
    assert exc.value.status_code == 504


def test_upstream_connection_error_hides_url(monkeypatch):
    import aiohttp
    with pytest.raises(cea.HTTPException) as exc:
        _run_fetch(monkeypatch, exc=aiohttp.ClientError("https://api.twelvedata.com/time_series?apikey=upstream-key-SECRET"))
    assert exc.value.status_code == 502
    assert "upstream-key-SECRET" not in exc.value.detail


def test_missing_upstream_key_refused(client, monkeypatch):
    monkeypatch.delenv("TWELVE_DATA_API_KEY", raising=False)
    r = client.get("/api/candles/export", params=_params(), headers=_auth())
    assert r.status_code == 503


# --- rate limiting --------------------------------------------------------

def test_rate_limit_blocks_after_quota(client):
    with patch.object(cea, "_fetch_chunk", side_effect=_fake_fetch), \
         patch.object(cea, "UPSTREAM_PAUSE_S", 0):
        codes = [client.get("/api/candles/export", params=_params(), headers=_auth()).status_code
                 for _ in range(cea.RATE_LIMIT_REQUESTS + 1)]
    assert codes[:-1] == [200] * cea.RATE_LIMIT_REQUESTS
    assert codes[-1] == 429


def test_rate_limit_window_resets():
    cea._rate_hits.clear()
    for i in range(cea.RATE_LIMIT_REQUESTS):
        cea._check_rate("1.2.3.4", now=float(i))
    with pytest.raises(cea.HTTPException) as exc:
        cea._check_rate("1.2.3.4", now=10.0)
    assert exc.value.status_code == 429
    cea._check_rate("1.2.3.4", now=cea.RATE_LIMIT_WINDOW_S + 100.0)  # window has passed
