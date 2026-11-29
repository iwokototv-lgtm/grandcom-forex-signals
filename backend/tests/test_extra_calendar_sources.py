import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from ml_engine import extra_calendar_sources as ecs
from ml_engine.economic_calendar import EconomicCalendar


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("NEWS_EXTRA_SOURCES", "FINNHUB_API_KEY", "TRADINGECONOMICS_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    ecs._cache["events"] = None
    ecs._cache["at"] = 0.0
    yield
    ecs._cache["events"] = None
    ecs._cache["at"] = 0.0


def test_off_by_default():
    assert ecs.enabled() is False
    assert asyncio.run(ecs.get_extra_events()) == []


def test_enabled_list_parsing(monkeypatch):
    monkeypatch.setenv("NEWS_EXTRA_SOURCES", " Finnhub, tradingeconomics ")
    assert ecs.enabled_sources() == ["finnhub", "tradingeconomics"]
    assert ecs.enabled() is True


def test_no_keys_means_no_events(monkeypatch):
    monkeypatch.setenv("NEWS_EXTRA_SOURCES", "finnhub,tradingeconomics")
    assert asyncio.run(ecs.get_extra_events()) == []


def test_parse_finnhub_high_impact_only_counts_as_high():
    payload = {"economicCalendar": [
        {"event": "Nonfarm Payrolls", "country": "US", "impact": "high", "time": "2026-11-30 13:30:00"},
        {"event": "Minor thing", "country": "US", "impact": "low", "time": "2026-11-30 14:00:00"},
        {"event": "Bad time", "country": "US", "impact": "high", "time": "not a time"},
    ]}
    events = ecs.parse_finnhub(payload)
    assert len(events) == 2
    nfp = events[0]
    assert nfp["currency"] == "US".upper()
    assert nfp["is_high_impact"] is True
    assert nfp["datetime_obj"] == datetime(2026, 11, 30, 13, 30, tzinfo=timezone.utc)
    assert events[1]["is_high_impact"] is False


def test_parse_tradingeconomics_maps_country_and_importance():
    rows = [
        {"Date": "2026-11-30T13:30:00", "Country": "United States", "Event": "Non Farm Payrolls", "Importance": 3},
        {"Date": "2026-11-30T09:00:00", "Country": "Germany", "Event": "CPI", "Importance": 2},
        {"Date": "2026-11-30T09:00:00", "Country": "Atlantis", "Event": "Unknown", "Importance": 3},
    ]
    events = ecs.parse_tradingeconomics(rows)
    assert len(events) == 2
    assert events[0]["currency"] == "USD" and events[0]["is_high_impact"] is True
    assert events[1]["currency"] == "EUR" and events[1]["is_high_impact"] is False


def test_finnhub_high_impact_event_blocks_via_existing_rules(monkeypatch):
    now = datetime.now(timezone.utc)
    soon = (now + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    payload = {"economicCalendar": [
        {"event": "Nonfarm Payrolls", "country": "USD", "impact": "high", "time": soon}]}

    async def fake_get_extra_events():
        return ecs.parse_finnhub(payload)

    monkeypatch.setattr(ecs, "get_extra_events", fake_get_extra_events)
    calendar = EconomicCalendar(blackout_minutes_before=30, blackout_minutes_after=15,
                                high_impact_only=True)
    blocks = asyncio.run(ecs.blocking_events(calendar, "XAUUSD", now))
    assert len(blocks) == 1
    assert blocks[0]["event"] == "Nonfarm Payrolls"


def test_no_block_when_event_is_far_away(monkeypatch):
    now = datetime.now(timezone.utc)
    later = (now + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
    payload = {"economicCalendar": [
        {"event": "CPI", "country": "USD", "impact": "high", "time": later}]}

    async def fake_get_extra_events():
        return ecs.parse_finnhub(payload)

    monkeypatch.setattr(ecs, "get_extra_events", fake_get_extra_events)
    calendar = EconomicCalendar(blackout_minutes_before=30, blackout_minutes_after=15,
                                high_impact_only=True)
    assert asyncio.run(ecs.blocking_events(calendar, "XAUUSD", now)) == []
