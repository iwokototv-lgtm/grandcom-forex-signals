"""
Extra economic calendar sources: Finnhub and Trading Economics.

Adds events on top of the existing Forex Factory feed in
economic_calendar.py. Nothing here replaces that feed.

Off by default. Enable with NEWS_EXTRA_SOURCES, a comma list such as
"finnhub,tradingeconomics". A source without its API key is skipped.
Any fetch error returns no events for that source (fail-open).

Events use the same dict shape as EconomicCalendar._parse_event, so the
existing blackout logic can check them unchanged.
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

try:
    import aiohttp as _aiohttp
    _HAS_AIOHTTP = True
except ImportError:  # pragma: no cover
    _aiohttp = None  # type: ignore[assignment]
    _HAS_AIOHTTP = False

logger = logging.getLogger(__name__)

FINNHUB_URL = "https://finnhub.io/api/v1/calendar/economic"
TRADINGECONOMICS_URL = "https://api.tradingeconomics.com/calendar"

GOLD_SENSITIVE = {"USD", "EUR", "XAU"}
HIGH_IMPACT_CURRENCIES = {"USD", "EUR", "GBP", "JPY", "XAU", "CHF"}

# Trading Economics returns a country name, not a currency code.
COUNTRY_TO_CURRENCY = {
    "United States": "USD",
    "Euro Area": "EUR",
    "Germany": "EUR",
    "France": "EUR",
    "Italy": "EUR",
    "Spain": "EUR",
    "United Kingdom": "GBP",
    "Japan": "JPY",
    "Switzerland": "CHF",
}

CACHE_TTL_SECONDS = 60 * 60

_cache: Dict[str, Any] = {"events": None, "at": 0.0}


def enabled_sources() -> List[str]:
    raw = os.environ.get("NEWS_EXTRA_SOURCES", "")
    return [s.strip().lower() for s in raw.split(",") if s.strip()]


def enabled() -> bool:
    return bool(enabled_sources())


def _to_event(title: str, currency: str, impact_high: bool, when: datetime) -> Optional[Dict]:
    if not title or not currency:
        return None
    currency = currency.upper()
    return {
        "event": title,
        "currency": currency,
        "impact": "high" if impact_high else "low",
        "datetime": when.isoformat(),
        "datetime_obj": when,
        "is_high_impact": impact_high,
        "is_gold_sensitive": currency in GOLD_SENSITIVE,
    }


def parse_finnhub(payload: Dict) -> List[Dict]:
    """Finnhub: {"economicCalendar": [{"event", "country", "impact", "time"}]}.
    time is UTC, "YYYY-MM-DD HH:MM:SS"."""
    events: List[Dict] = []
    for item in (payload or {}).get("economicCalendar", []) or []:
        try:
            when = datetime.strptime(item.get("time", ""), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            currency = str(item.get("country", "")).upper()
            impact_high = str(item.get("impact", "")).lower() == "high"
            ev = _to_event(item.get("event", ""), currency, impact_high, when)
            if ev:
                events.append(ev)
        except Exception:
            continue
    return events


def parse_tradingeconomics(rows: List[Dict]) -> List[Dict]:
    """Trading Economics: list of {"Date", "Country", "Event", "Importance"}.
    Importance 3 is high. Date is UTC, ISO without offset."""
    events: List[Dict] = []
    for item in rows or []:
        try:
            raw = str(item.get("Date", ""))[:19]
            when = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            currency = COUNTRY_TO_CURRENCY.get(str(item.get("Country", "")), "")
            impact_high = int(item.get("Importance", 0) or 0) >= 3
            ev = _to_event(item.get("Event", ""), currency, impact_high, when)
            if ev:
                events.append(ev)
        except Exception:
            continue
    return events


async def _fetch_finnhub(start: datetime, end: datetime) -> List[Dict]:
    key = os.environ.get("FINNHUB_API_KEY", "").strip()
    if not key or not _HAS_AIOHTTP:
        return []
    params = {"from": start.strftime("%Y-%m-%d"), "to": end.strftime("%Y-%m-%d"), "token": key}
    async with _aiohttp.ClientSession() as session:
        async with session.get(FINNHUB_URL, params=params,
                               timeout=_aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                logger.warning(f"Finnhub calendar returned HTTP {resp.status}")
                return []
            return parse_finnhub(await resp.json(content_type=None))


async def _fetch_tradingeconomics(start: datetime, end: datetime) -> List[Dict]:
    key = os.environ.get("TRADINGECONOMICS_API_KEY", "").strip()
    if not key or not _HAS_AIOHTTP:
        return []
    params = {"d1": start.strftime("%Y-%m-%d"), "d2": end.strftime("%Y-%m-%d"), "c": key}
    async with _aiohttp.ClientSession() as session:
        async with session.get(TRADINGECONOMICS_URL, params=params,
                               timeout=_aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                logger.warning(f"Trading Economics calendar returned HTTP {resp.status}")
                return []
            return parse_tradingeconomics(await resp.json(content_type=None))


async def get_extra_events() -> List[Dict]:
    """Events from every enabled source, cached for an hour. Never raises."""
    if not enabled():
        return []
    now_ts = time.time()
    if _cache["events"] is not None and now_ts - _cache["at"] < CACHE_TTL_SECONDS:
        return _cache["events"]

    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=1), now + timedelta(days=2)
    events: List[Dict] = []
    for name in enabled_sources():
        try:
            if name == "finnhub":
                events += await _fetch_finnhub(start, end)
            elif name == "tradingeconomics":
                events += await _fetch_tradingeconomics(start, end)
            else:
                logger.warning(f"NEWS_EXTRA_SOURCES: unknown source '{name}' ignored")
        except Exception as exc:
            logger.warning(f"Extra calendar '{name}' fetch failed (fail-open): {exc}")

    _cache["events"] = events
    _cache["at"] = now_ts
    logger.info(f"Extra calendar sources: {len(events)} events")
    return events


async def blocking_events(calendar, symbol: str, check_time: Optional[datetime] = None) -> List[Dict]:
    """Blocking events from the extra sources, using the existing calendar's rules."""
    events = await get_extra_events()
    if not events:
        return []
    now = check_time or datetime.now(timezone.utc)
    upcoming = calendar._filter_relevant_events(events, symbol)
    return calendar._find_blocking_events(upcoming, now)
