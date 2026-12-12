from datetime import timezone

from ml_engine.economic_calendar import EconomicCalendar


def _parse(item):
    return EconomicCalendar()._parse_event(item)


def test_current_feed_shape_is_parsed():
    ev = _parse({
        "title": "Nonfarm Payrolls",
        "country": "USD",
        "date": "2026-12-06T08:30:00-05:00",
        "impact": "High",
        "forecast": "",
        "previous": "2.2%",
    })
    assert ev is not None
    assert ev["event"] == "Nonfarm Payrolls"
    assert ev["currency"] == "USD"
    assert ev["impact"] == "high"
    assert ev["is_high_impact"] is True
    assert ev["is_gold_sensitive"] is True
    assert ev["datetime_obj"].tzinfo == timezone.utc
    assert ev["datetime_obj"].hour == 13  # 08:30 -05:00 == 13:30 UTC


def test_low_impact_event_not_high():
    ev = _parse({"title": "ANZ Job Ads", "country": "AUD",
                 "date": "2026-12-06T19:29:00-05:00", "impact": "Low"})
    assert ev is not None
    assert ev["is_high_impact"] is False
    assert ev["is_gold_sensitive"] is False


def test_legacy_forexfactory_shape_still_parses():
    ev = _parse({"title": "CPI m/m", "currency": "usd", "date": "12-10-2026",
                 "time": "1:30pm", "impact": "red"})
    assert ev is not None
    assert ev["currency"] == "USD"
    assert ev["is_high_impact"] is True


def test_bad_item_returns_none():
    assert _parse({"title": "x", "country": "USD", "date": "not-a-date"}) is None
