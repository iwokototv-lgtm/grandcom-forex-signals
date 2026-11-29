"""
Intermarket context: US Dollar Index (DXY) and US 10-year yield (US10Y).

INFO ONLY. This module never blocks or changes a signal. It fetches the
latest reading and the change over the last hour so the engine can log it
or show it. Using it as a filter needs a backtest first.

Source: Yahoo Finance chart endpoint (unofficial, no key). DX-Y.NYB is the
ICE dollar index; ^TNX is the CBOE 10-year yield index (yield in percent).

Off unless INTERMARKET_CHECK=true. Any fetch error gives None for that
instrument (fail-open).
"""

import logging
import os
import time
from typing import Any, Dict, Optional

try:
    import aiohttp as _aiohttp
    _HAS_AIOHTTP = True
except ImportError:  # pragma: no cover
    _aiohttp = None  # type: ignore[assignment]
    _HAS_AIOHTTP = False

logger = logging.getLogger(__name__)

SYMBOLS = {"dxy": "DX-Y.NYB", "us10y": "%5ETNX"}
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1h&range=2d"
CACHE_TTL_SECONDS = 15 * 60
_cache: Dict[str, Any] = {"data": None, "at": 0.0}


def enabled() -> bool:
    return os.environ.get("INTERMARKET_CHECK", "false").strip().lower() == "true"


def parse_chart(payload: Dict) -> Optional[Dict[str, float]]:
    """Latest close and the change over the last hour, from a Yahoo chart payload."""
    try:
        result = payload["chart"]["result"][0]
        closes = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
        if len(closes) < 2:
            return None
        last, prev = closes[-1], closes[-2]
        if not prev:
            return None
        return {"last": round(float(last), 4), "change_pct_1h": round((last - prev) / prev * 100, 4)}
    except Exception:
        return None


async def _fetch_one(sym: str) -> Optional[Dict[str, float]]:
    if not _HAS_AIOHTTP:
        return None
    headers = {"User-Agent": "Mozilla/5.0 GoldSignalsBot/3.0"}
    async with _aiohttp.ClientSession() as session:
        async with session.get(CHART_URL.format(sym=sym), headers=headers,
                               timeout=_aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                logger.warning(f"Intermarket fetch {sym} returned HTTP {resp.status}")
                return None
            return parse_chart(await resp.json(content_type=None))


async def get_snapshot() -> Dict[str, Any]:
    """{'dxy': {...} | None, 'us10y': {...} | None}. Empty dict when disabled. Never raises."""
    if not enabled():
        return {}
    now = time.time()
    if _cache["data"] is not None and now - _cache["at"] < CACHE_TTL_SECONDS:
        return _cache["data"]
    data: Dict[str, Any] = {}
    for name, sym in SYMBOLS.items():
        try:
            data[name] = await _fetch_one(sym)
        except Exception as exc:
            logger.warning(f"Intermarket {name} fetch failed (fail-open): {exc}")
            data[name] = None
    _cache["data"] = data
    _cache["at"] = now
    return data
