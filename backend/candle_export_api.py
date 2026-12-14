"""Read-only historical candle export from TwelveData, as CSV.

GET /api/candles/export?symbol=XAUUSD&interval=H1&start=2024-01-01&end=2026-11-30
Header: X-Export-Token: <EXPORT_TOKEN>

Separate from BACKTEST_TOKEN. Fails closed when EXPORT_TOKEN is unset (503).
The TwelveData key is read from the environment inside the request and is
never returned, logged or echoed in an error (upstream URLs carry the key,
so upstream errors are reported with a generic message only).
"""

import asyncio
import csv
import hmac
import io
import logging
import os
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

import aiohttp
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

logger = logging.getLogger("candle_export")

router = APIRouter(prefix="/api/candles", tags=["candle-export"])

# Symbol and interval maps. TwelveData symbol names match gold_server_v3.PAIRS.
SYMBOLS: Dict[str, str] = {"XAUUSD": "XAU/USD", "XAUEUR": "XAU/EUR"}
INTERVALS: Dict[str, str] = {"H1": "1h", "H4": "4h", "D1": "1day"}
CSV_HEADER = ["datetime", "open", "high", "low", "close", "volume"]

MAX_SPAN_DAYS = 1200          # longest single export (about 3.3 years)
CHUNK_DAYS = {"H1": 120, "H4": 365, "D1": 1800}  # keeps each upstream call under 5000 rows
UPSTREAM_OUTPUTSIZE = 5000
UPSTREAM_TIMEOUT_S = 20
UPSTREAM_PAUSE_S = 8.0        # spacing between upstream calls (free-tier rate limits)

RATE_LIMIT_REQUESTS = 6       # per client per window
RATE_LIMIT_WINDOW_S = 3600.0

_rate_hits: Dict[str, deque] = defaultdict(deque)
_export_lock = asyncio.Lock()


def _check_token(token: Optional[str]) -> None:
    expected = os.environ.get("EXPORT_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=503, detail="EXPORT_TOKEN is not configured")
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _check_rate(client: str, now: Optional[float] = None) -> None:
    now = time.monotonic() if now is None else now
    hits = _rate_hits[client]
    while hits and now - hits[0] > RATE_LIMIT_WINDOW_S:
        hits.popleft()
    if len(hits) >= RATE_LIMIT_REQUESTS:
        raise HTTPException(status_code=429, detail="Rate limit exceeded, try again later")
    hits.append(now)


def _parse_range(start: str, end: str, today: Optional[date] = None) -> tuple[date, date]:
    try:
        s = date.fromisoformat(start)
        e = date.fromisoformat(end)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="start and end must be YYYY-MM-DD")
    today = today or datetime.now(timezone.utc).date()
    if e < s:
        raise HTTPException(status_code=400, detail="end must be on or after start")
    if e > today:
        raise HTTPException(status_code=400, detail="end cannot be in the future")
    if (e - s).days > MAX_SPAN_DAYS:
        raise HTTPException(status_code=400, detail=f"range exceeds {MAX_SPAN_DAYS} days")
    return s, e


def _chunks(s: date, e: date, interval: str) -> List[tuple[date, date]]:
    step = timedelta(days=CHUNK_DAYS[interval])
    out = []
    cur = s
    while cur <= e:
        chunk_end = min(cur + step - timedelta(days=1), e)
        out.append((cur, chunk_end))
        cur = chunk_end + timedelta(days=1)
    return out


async def _fetch_chunk(symbol: str, interval: str, s: date, e: date, apikey: str) -> List[dict]:
    """One TwelveData time_series call. Raises HTTPException(502/504) on upstream failure."""
    params = {
        "symbol": symbol,
        "interval": interval,
        "start_date": f"{s.isoformat()} 00:00:00",
        "end_date": f"{e.isoformat()} 23:59:59",
        "outputsize": str(UPSTREAM_OUTPUTSIZE),
        "timezone": "UTC",
        "order": "ASC",
        "apikey": apikey,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://api.twelvedata.com/time_series",
                params=params,
                timeout=aiohttp.ClientTimeout(total=UPSTREAM_TIMEOUT_S),
            ) as resp:
                status = resp.status
                data = await resp.json(content_type=None)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Upstream timeout")
    except (aiohttp.ClientError, ValueError):
        # Do not include exception text: it can contain the request URL with the key.
        raise HTTPException(status_code=502, detail="Upstream request failed")

    if status != 200 or not isinstance(data, dict):
        raise HTTPException(status_code=502, detail=f"Upstream HTTP {status}")
    if data.get("status") == "error" or "values" not in data:
        code = data.get("code", "unknown")
        raise HTTPException(status_code=502, detail=f"Upstream error code {code}")
    values = data.get("values")
    if not isinstance(values, list):
        raise HTTPException(status_code=502, detail="Upstream returned no candle list")
    return values


def _normalise_row(v: dict, interval: str) -> Optional[List[str]]:
    raw_dt = str(v.get("datetime", "")).strip()
    if not raw_dt:
        return None
    try:
        if len(raw_dt) == 10:  # daily bars come back as YYYY-MM-DD
            dt = datetime.strptime(raw_dt, "%Y-%m-%d")
        else:
            dt = datetime.strptime(raw_dt, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    vals = []
    for k in ("open", "high", "low", "close"):
        try:
            vals.append(float(v[k]))
        except (KeyError, TypeError, ValueError):
            return None
    vol = v.get("volume", "")
    return [dt.strftime("%Y-%m-%d %H:%M:%S"), *(repr(x) for x in vals), str(vol) if vol not in (None, "") else ""]


def build_csv(values: List[dict], interval: str) -> tuple[str, int]:
    """Dedupe, sort ascending by timestamp, and write CSV. Returns (text, row_count)."""
    rows: Dict[str, List[str]] = {}
    for v in values:
        row = _normalise_row(v, interval)
        if row is not None:
            rows[row[0]] = row  # later duplicate wins; keys are unique timestamps
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_HEADER)
    for k in sorted(rows):
        w.writerow(rows[k])
    return buf.getvalue(), len(rows)


async def export_candles(symbol: str, interval: str, s: date, e: date, apikey: str,
                         fetch: Optional[Callable] = None, pause: Optional[float] = None) -> List[dict]:
    fetch = fetch or _fetch_chunk
    pause = UPSTREAM_PAUSE_S if pause is None else pause
    collected: List[dict] = []
    for i, (cs, ce) in enumerate(_chunks(s, e, interval)):
        if i and pause:
            await asyncio.sleep(pause)
        collected.extend(await fetch(SYMBOLS[symbol], INTERVALS[interval], cs, ce, apikey))
    return collected


@router.get("/export")
async def export(
    request: Request,
    symbol: str,
    interval: str,
    start: str,
    end: str,
    x_export_token: Optional[str] = Header(default=None),
):
    _check_token(x_export_token)
    client = request.client.host if request.client else "unknown"
    _check_rate(client)

    if symbol not in SYMBOLS:
        raise HTTPException(status_code=400, detail=f"symbol must be one of {sorted(SYMBOLS)}")
    if interval not in INTERVALS:
        raise HTTPException(status_code=400, detail=f"interval must be one of {sorted(INTERVALS)}")
    s, e = _parse_range(start, end)

    apikey = os.environ.get("TWELVE_DATA_API_KEY", "")
    if not apikey:
        raise HTTPException(status_code=503, detail="Upstream data source is not configured")

    if _export_lock.locked():
        raise HTTPException(status_code=429, detail="Another export is running, try again later")
    async with _export_lock:
        values = await export_candles(symbol, interval, s, e, apikey)

    text, count = build_csv(values, interval)
    logger.info("candle export %s %s %s..%s rows=%d", symbol, interval, s, e, count)
    return PlainTextResponse(
        text,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{symbol}_{interval}.csv"',
            "X-Row-Count": str(count),
        },
    )
