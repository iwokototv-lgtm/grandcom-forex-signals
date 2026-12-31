"""
Synthetic tests for backend/fx_conversion.py. No EURUSD data, no network.

Expected values are hand-derived from the approved rules (not computed by calling
the module under test). Calendar dates used (2026):
  DST starts Sunday 2026-03-08 (EST -> EDT); ends Sunday 2026-11-01 (EDT -> EST).
  Spring: 17:00 EDT = 21:00 UTC. 16:59 EDT = 20:59 UTC.
  Autumn: 17:00 EST = 22:00 UTC. 16:59 EST = 21:59 UTC.
  Friday before spring DST (2026-03-06, EST): 17:00 EST = 22:00 UTC.
  Friday after spring DST (2026-03-13, EDT): 17:00 EDT = 21:00 UTC.
"""

import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fx_conversion as fx  # noqa: E402

UTC = timezone.utc
NY = ZoneInfo("America/New_York")


def u(y, mo, d, h=0, mi=0, s=0, us=0):
    return datetime(y, mo, d, h, mi, s, us, tzinfo=UTC)


# Series A: Monday 2026-03-02 candles opening 10:00, 11:00, 12:00 UTC.
# Closes: 11:00, 12:00, 13:00. Rates 1.10, 1.11, 1.12.
SERIES_A_OPENS = [u(2026, 3, 2, 10), u(2026, 3, 2, 11), u(2026, 3, 2, 12)]
SERIES_A_RATES = [1.10, 1.11, 1.12]


@pytest.fixture
def series_a():
    return fx.EurUsdH1Series(SERIES_A_OPENS, SERIES_A_RATES, source_name="synthetic-a")


# ── Exact close time and between closes ──────────────────────────────────────

def test_lookup_exact_close_time_is_eligible(series_a):
    r = series_a.lookup(u(2026, 3, 2, 11, 0))
    assert r.rate == 1.10
    assert r.fx_bar_open_utc == u(2026, 3, 2, 10)
    assert r.fx_bar_close_utc == u(2026, 3, 2, 11)
    assert r.age_minutes == 0.0


def test_lookup_between_two_closes_uses_earlier_closed_candle(series_a):
    r = series_a.lookup(u(2026, 3, 2, 11, 30))
    assert r.rate == 1.10
    assert r.age_minutes == 30.0


# ── No look-ahead ────────────────────────────────────────────────────────────

def test_no_future_rate_one_microsecond_before_close(series_a):
    # Candle opening 11:00 closes 12:00; must not be used at 11:59:59.999999.
    r = series_a.lookup(u(2026, 3, 2, 11, 59, 59, 999999))
    assert r.rate == 1.10
    assert r.fx_bar_open_utc == u(2026, 3, 2, 10)


def test_next_rate_used_exactly_at_its_close(series_a):
    r = series_a.lookup(u(2026, 3, 2, 12, 0))
    assert r.rate == 1.11
    assert r.fx_bar_open_utc == u(2026, 3, 2, 11)


# ── Missing historical rates ─────────────────────────────────────────────────

def test_event_before_first_close_is_missing(series_a):
    with pytest.raises(fx.FxMissing) as ei:
        series_a.lookup(u(2026, 3, 2, 10, 59, 59))
    assert ei.value.code == fx.FX_MISSING


def test_event_long_before_series_is_missing(series_a):
    with pytest.raises(fx.FxMissing):
        series_a.lookup(u(2026, 3, 1, 0, 0))


def test_empty_series_is_missing():
    with pytest.raises(fx.FxMissing):
        fx.EurUsdH1Series([], [])


# ── Invalid rates ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, "1.1", None])
def test_invalid_rate_rejected(bad):
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([u(2026, 3, 2, 10)], [bad])
    assert ei.value.code == fx.FX_RATE_INVALID


def test_valid_rate_accepts_int_real():
    s = fx.EurUsdH1Series([u(2026, 3, 2, 10)], [1])
    assert s.lookup(u(2026, 3, 2, 11)).rate == 1.0


# ── Duplicate, unordered, misaligned, length ─────────────────────────────────

def test_duplicate_timestamp_rejected():
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([u(2026, 3, 2, 10), u(2026, 3, 2, 10)], [1.1, 1.1])
    assert ei.value.code == fx.FX_TS_DUPLICATE


def test_unordered_timestamps_rejected():
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([u(2026, 3, 2, 11), u(2026, 3, 2, 10)], [1.1, 1.1])
    assert ei.value.code == fx.FX_TS_UNORDERED


def test_non_adjacent_repeat_is_reported_as_unordered():
    # [10, 11, 10]: the repeated 10 is below its predecessor, so it is unordered.
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([u(2026, 3, 2, 10), u(2026, 3, 2, 11), u(2026, 3, 2, 10)], [1.1, 1.1, 1.1])
    assert ei.value.code == fx.FX_TS_UNORDERED


def test_candle_open_not_on_hour_rejected():
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([u(2026, 3, 2, 10, 30)], [1.1])
    assert ei.value.code == fx.FX_TS_NOT_HOUR_ALIGNED


def test_length_mismatch_rejected():
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([u(2026, 3, 2, 10), u(2026, 3, 2, 11)], [1.1])
    assert ei.value.code == fx.FX_TS_INVALID


# ── Naive and invalid timestamps ─────────────────────────────────────────────

def test_naive_series_timestamp_rejected():
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([datetime(2026, 3, 2, 10)], [1.1])
    assert ei.value.code == fx.FX_TS_NAIVE


def test_non_utc_series_timestamp_rejected():
    ny_ts = datetime(2026, 3, 2, 5, tzinfo=NY)   # 10:00 UTC in EST, but not UTC-tagged
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series([ny_ts], [1.1])
    assert ei.value.code == fx.FX_TS_NOT_UTC


def test_string_timestamp_rejected():
    with pytest.raises(fx.FxInvalid) as ei:
        fx.EurUsdH1Series(["2026-03-02T10:00:00Z"], [1.1])
    assert ei.value.code == fx.FX_TS_INVALID


def test_naive_event_rejected(series_a):
    with pytest.raises(fx.FxInvalid) as ei:
        series_a.lookup(datetime(2026, 3, 2, 11))
    assert ei.value.code == fx.FX_TS_NAIVE


def test_non_utc_event_rejected(series_a):
    with pytest.raises(fx.FxInvalid) as ei:
        series_a.lookup(datetime(2026, 3, 2, 6, tzinfo=NY))
    assert ei.value.code == fx.FX_TS_NOT_UTC


def test_non_datetime_event_rejected(series_a):
    with pytest.raises(fx.FxInvalid) as ei:
        series_a.lookup(1772445600)
    assert ei.value.code == fx.FX_TS_INVALID


# ── 120-minute stale boundary (Monday, trading) ──────────────────────────────

@pytest.fixture
def series_single():
    # One candle opening 10:00 UTC Monday, closing 11:00 UTC.
    return fx.EurUsdH1Series([u(2026, 3, 2, 10)], [1.2345], source_name="single")


def test_age_exactly_120_minutes_is_not_stale(series_single):
    r = series_single.lookup(u(2026, 3, 2, 13, 0))      # close 11:00 + 120 min
    assert r.age_minutes == 120.0
    assert r.in_trading_window is True
    assert r.stale is False
    assert r.rate == 1.2345                              # still usable


def test_age_just_over_120_minutes_is_stale_and_retained(series_single):
    r = series_single.lookup(u(2026, 3, 2, 13, 0, 1))    # 120 min + 1 s
    assert r.stale is True
    assert r.rate == 1.2345                              # retained, not dropped
    assert math.isclose(r.age_minutes, 120.0 + 1.0 / 60.0, rel_tol=0, abs_tol=1e-9)


def test_age_121_minutes_is_stale(series_single):
    r = series_single.lookup(u(2026, 3, 2, 13, 1))
    assert r.age_minutes == 121.0
    assert r.stale is True


# ── Weekly calendar ──────────────────────────────────────────────────────────

def test_monday_midweek_is_trading():
    assert fx.is_trading_time(u(2026, 3, 2, 12)) is True


def test_saturday_is_closed():
    assert fx.is_trading_time(u(2026, 3, 7, 12)) is False


def test_friday_open_before_1700_ny_spring():
    # Fri 2026-03-06 EST: 16:59 EST = 21:59 UTC, open.
    assert fx.is_trading_time(u(2026, 3, 6, 21, 59)) is True


def test_friday_closes_at_1700_ny_exclusive_spring():
    # 17:00 EST = 22:00 UTC, closed (close exclusive).
    assert fx.is_trading_time(u(2026, 3, 6, 22, 0)) is False


def test_friday_open_before_1700_ny_after_dst():
    # Fri 2026-03-13 EDT: 16:59 EDT = 20:59 UTC, open.
    assert fx.is_trading_time(u(2026, 3, 13, 20, 59)) is True


def test_friday_closes_at_1700_ny_after_dst():
    # 17:00 EDT = 21:00 UTC, closed.
    assert fx.is_trading_time(u(2026, 3, 13, 21, 0)) is False


def test_sunday_closed_before_1700_ny_spring_dst_day():
    # Sun 2026-03-08 (DST starts 02:00 local). 16:59 EDT = 20:59 UTC, closed.
    assert fx.is_trading_time(u(2026, 3, 8, 20, 59)) is False


def test_sunday_reopens_at_1700_ny_inclusive_spring_dst_day():
    # 17:00 EDT = 21:00 UTC, open (inclusive).
    assert fx.is_trading_time(u(2026, 3, 8, 21, 0)) is True


def test_sunday_closed_before_1700_ny_autumn_dst_day():
    # Sun 2026-11-01 (DST ends 02:00 local). 16:59 EST = 21:59 UTC, closed.
    assert fx.is_trading_time(u(2026, 11, 1, 21, 59)) is False


def test_sunday_reopens_at_1700_ny_inclusive_autumn_dst_day():
    # 17:00 EST = 22:00 UTC, open.
    assert fx.is_trading_time(u(2026, 11, 1, 22, 0)) is True


def test_friday_before_autumn_dst_day_closes_at_2200_utc():
    # Fri 2026-10-30 EDT: 17:00 EDT = 21:00 UTC, closed.
    assert fx.is_trading_time(u(2026, 10, 30, 21, 0)) is False
    assert fx.is_trading_time(u(2026, 10, 30, 20, 59)) is True


# ── Weekend handling in lookup: age recorded, stale not flagged ──────────────

def test_weekend_lookup_records_age_and_not_stale():
    # Last candle opens Fri 2026-03-06 20:00 UTC, closes 21:00 UTC.
    s = fx.EurUsdH1Series([u(2026, 3, 6, 20)], [1.3000], source_name="weekend")
    r = s.lookup(u(2026, 3, 7, 12))                       # Saturday 12:00 UTC
    assert r.rate == 1.3000
    assert r.age_minutes == 15 * 60.0                     # 900 minutes
    assert r.in_trading_window is False
    assert r.stale is False                               # closure: age recorded, not flagged


def test_sunday_reopen_with_old_rate_is_flagged():
    s = fx.EurUsdH1Series([u(2026, 3, 6, 20)], [1.3000], source_name="weekend")
    r = s.lookup(u(2026, 3, 8, 21, 0))                    # Sunday 17:00 EDT, open
    assert r.in_trading_window is True
    assert r.age_minutes > 120
    assert r.stale is True
    assert r.rate == 1.3000


def test_friday_close_boundary_age_not_flagged():
    # Candle closes Fri 21:00 UTC; event at Fri 22:00 UTC = 17:00 EST (closed), age 60 min.
    s = fx.EurUsdH1Series([u(2026, 3, 6, 20)], [1.3000])
    r = s.lookup(u(2026, 3, 6, 22, 0))
    assert r.in_trading_window is False
    assert r.age_minutes == 60.0
    assert r.stale is False


# ── Audit record and converters ──────────────────────────────────────────────

EXPECTED_AUDIT_KEYS = {
    "fx_symbol", "fx_timeframe", "fx_price_field", "fx_rate_convention",
    "fx_base_currency", "fx_quote_currency", "fx_rate", "fx_event_utc",
    "fx_bar_open_utc", "fx_bar_close_utc", "fx_age_minutes", "fx_in_trading_window",
    "fx_stale", "fx_source_name", "fx_source_sha256",
}


def test_audit_record_complete_and_values_correct(series_a):
    r = series_a.lookup(u(2026, 3, 2, 11, 30))
    d = r.to_audit_dict()
    assert set(d) == EXPECTED_AUDIT_KEYS
    assert d["fx_symbol"] == "EURUSD"
    assert d["fx_timeframe"] == "H1"
    assert d["fx_price_field"] == "bid_close"
    assert d["fx_rate_convention"] == "USD_per_EUR"
    assert d["fx_base_currency"] == "EUR"
    assert d["fx_quote_currency"] == "USD"
    assert d["fx_rate"] == 1.10
    assert d["fx_event_utc"] == "2026-03-02T11:30:00+00:00"
    assert d["fx_bar_open_utc"] == "2026-03-02T10:00:00+00:00"
    assert d["fx_bar_close_utc"] == "2026-03-02T11:00:00+00:00"
    assert d["fx_age_minutes"] == 30.0
    assert d["fx_in_trading_window"] is True
    assert d["fx_stale"] is False
    assert d["fx_source_name"] == "synthetic-a"
    assert d["fx_source_sha256"] == series_a.source_sha256


def test_source_fingerprint_deterministic_and_sensitive():
    a1 = fx.EurUsdH1Series(SERIES_A_OPENS, SERIES_A_RATES)
    a2 = fx.EurUsdH1Series(SERIES_A_OPENS, SERIES_A_RATES)
    changed = fx.EurUsdH1Series(SERIES_A_OPENS, [1.10, 1.11, 1.1201])
    assert a1.source_sha256 == a2.source_sha256
    assert len(a1.source_sha256) == 64
    assert a1.source_sha256 != changed.source_sha256


def test_usd_to_eur_and_eur_to_usd_with_rate_1_25():
    # USD_per_EUR = 1.25: 1000 USD = 800 EUR; 800 EUR = 1000 USD.
    assert fx.usd_to_eur(1000.0, 1.25) == 800.0
    assert fx.eur_to_usd(800.0, 1.25) == 1000.0


def test_converters_reject_invalid_rate():
    with pytest.raises(fx.FxInvalid):
        fx.usd_to_eur(1000.0, 0.0)
    with pytest.raises(fx.FxInvalid):
        fx.eur_to_usd(1000.0, float("nan"))


def test_rate_not_used_for_other_candles_fixture_independent(series_a):
    # Guard: lookups at different times on the same series give the expected candle each.
    assert series_a.lookup(u(2026, 3, 2, 12, 30)).rate == 1.11
    assert series_a.lookup(u(2026, 3, 2, 13, 0)).rate == 1.12
