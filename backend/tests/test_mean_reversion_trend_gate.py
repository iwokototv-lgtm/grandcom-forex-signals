"""
Tests for the research-only trend-gated mean-reversion variant (Task 3, part B/C).

Covers:
  * disabled variant returns the baseline output exactly;
  * BUY and SELL gating is symmetric;
  * equal, missing, invalid and short daily data are rejected explicitly;
  * only closed daily bars are used (no forming bar);
  * the gate does not change the core's entry conditions or confidence formula.

These tests are logical correctness checks on synthetic data. They are not
evidence of a trading edge.
"""

import numpy as np
import pandas as pd
import pytest

from ml_engine.mean_reversion_core import MeanReversionCore
from ml_engine.mean_reversion_trend_gated import (
    REJECT_BUY_NOT_BULLISH,
    REJECT_EQUAL_EMA,
    REJECT_INSUFFICIENT_HISTORY,
    REJECT_INVALID_CLOSE,
    REJECT_INVALID_INDEX,
    REJECT_NO_DAILY_DATA,
    REJECT_NO_DECISION_TS,
    REJECT_SELL_NOT_BEARISH,
    TrendGatedMeanReversion,
    closed_daily_bars,
    trend_gate,
)


def _df(closes, spread=0.5):
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c + spread, "low": c - spread, "close": c})


def _daily(closes, start="2025-01-01"):
    c = np.asarray(closes, dtype=float)
    idx = pd.date_range(start, periods=len(c), freq="D")
    return pd.DataFrame({"open": c, "high": c + 0.5, "low": c - 0.5, "close": c}, index=idx)


def _noise(n=60, amp=0.4):
    return [amp if i % 2 == 0 else -amp for i in range(n)]


def _down_then_drop():
    n = _noise()
    return [100 - 0.2 * i + e for i, e in enumerate(n)] + [100 - 0.2 * 60 - 6.0]


def _up_then_spike():
    n = _noise()
    return [100 + 0.2 * i - e for i, e in enumerate(n)] + [100 + 0.2 * 60 + 6.0]


# Daily series: rising means EMA20 > EMA50 (bullish); falling means bearish.
BULL_DAILY = list(np.linspace(60, 120, 80))
BEAR_DAILY = list(np.linspace(120, 60, 80))
FLAT_DAILY = [100.0] * 80


def _decision_ts(daily_df):
    # Decision time 12:00 on the day after the last daily bar, so the last
    # daily bar (open t, t + 1 day <= decision_ts) is closed.
    return daily_df.index[-1] + pd.Timedelta(days=1, hours=12)


# ── Disabled variant == baseline ──────────────────────────────────────────

@pytest.mark.parametrize("series", [_down_then_drop(), _up_then_spike()])
@pytest.mark.parametrize("daily", [None, BULL_DAILY, BEAR_DAILY])
def test_disabled_variant_reproduces_baseline_exactly(series, daily):
    df = _df(series)
    dd = None if daily is None else _daily(daily)
    ts = None if dd is None else _decision_ts(dd)
    base = MeanReversionCore().analyze(df, "XAUUSD", df_daily=dd)
    wrapped = TrendGatedMeanReversion(enabled=False).analyze(
        df, "XAUUSD", df_daily=dd, decision_ts=ts
    )
    assert wrapped == base


def test_default_is_disabled():
    assert TrendGatedMeanReversion().enabled is False


# ── Gate: symmetric BUY / SELL ─────────────────────────────────────────────

def test_buy_allowed_only_when_ema20_above_ema50():
    dd = _daily(BULL_DAILY)
    ok, reason, info = trend_gate("BUY", dd, _decision_ts(dd))
    assert ok is True and reason == "OK"
    assert info["ema_fast"] > info["ema_slow"]


def test_buy_rejected_on_bearish_daily():
    dd = _daily(BEAR_DAILY)
    ok, reason, info = trend_gate("BUY", dd, _decision_ts(dd))
    assert ok is False and reason == REJECT_BUY_NOT_BULLISH
    assert info["ema_fast"] < info["ema_slow"]


def test_sell_allowed_only_when_ema20_below_ema50():
    dd = _daily(BEAR_DAILY)
    ok, reason, info = trend_gate("SELL", dd, _decision_ts(dd))
    assert ok is True and reason == "OK"
    assert info["ema_fast"] < info["ema_slow"]


def test_sell_rejected_on_bullish_daily():
    dd = _daily(BULL_DAILY)
    ok, reason, _ = trend_gate("SELL", dd, _decision_ts(dd))
    assert ok is False and reason == REJECT_SELL_NOT_BEARISH


def test_gate_is_symmetric_for_mirror_daily_series():
    bull, bear = _daily(BULL_DAILY), _daily(BEAR_DAILY)
    ts_bull, ts_bear = _decision_ts(bull), _decision_ts(bear)
    assert trend_gate("BUY", bull, ts_bull)[0] is True
    assert trend_gate("SELL", bear, ts_bear)[0] is True
    assert trend_gate("BUY", bear, ts_bear)[0] is False
    assert trend_gate("SELL", bull, ts_bull)[0] is False


# ── Equal EMAs, missing, invalid and short data ────────────────────────────

def test_equal_emas_reject_both_directions():
    dd = _daily(FLAT_DAILY)
    ts = _decision_ts(dd)
    buy_ok, buy_reason, _ = trend_gate("BUY", dd, ts)
    sell_ok, sell_reason, _ = trend_gate("SELL", dd, ts)
    assert buy_ok is False and buy_reason == REJECT_EQUAL_EMA
    assert sell_ok is False and sell_reason == REJECT_EQUAL_EMA


def test_missing_daily_data_rejected():
    ok, reason, _ = trend_gate("BUY", None, pd.Timestamp("2025-03-01"))
    assert ok is False and reason == REJECT_NO_DAILY_DATA


def test_empty_daily_frame_rejected():
    empty = pd.DataFrame({"close": []}, index=pd.DatetimeIndex([]))
    ok, reason, _ = trend_gate("SELL", empty, pd.Timestamp("2025-03-01"))
    assert ok is False and reason == REJECT_NO_DAILY_DATA


def test_missing_decision_timestamp_rejected():
    dd = _daily(BULL_DAILY)
    ok, reason, _ = trend_gate("BUY", dd, None)
    assert ok is False and reason == REJECT_NO_DECISION_TS


def test_insufficient_daily_history_rejected():
    dd = _daily(BULL_DAILY[:40])  # fewer than min_bars=55
    ok, reason, _ = trend_gate("BUY", dd, _decision_ts(dd))
    assert ok is False and reason == REJECT_INSUFFICIENT_HISTORY


def test_nan_daily_close_rejected():
    closes = list(BULL_DAILY)
    closes[-3] = float("nan")
    dd = _daily(closes)
    ok, reason, _ = trend_gate("BUY", dd, _decision_ts(dd))
    assert ok is False and reason == REJECT_INVALID_CLOSE


def test_nonpositive_daily_close_rejected():
    closes = list(BULL_DAILY)
    closes[-3] = -1.0
    dd = _daily(closes)
    ok, reason, _ = trend_gate("SELL", dd, _decision_ts(dd))
    assert ok is False and reason == REJECT_INVALID_CLOSE


def test_non_datetime_index_rejected():
    dd = pd.DataFrame({"close": BULL_DAILY})
    ok, reason, _ = trend_gate("BUY", dd, pd.Timestamp("2025-06-01"))
    assert ok is False and reason == REJECT_INVALID_INDEX


def test_tz_mismatch_rejected():
    dd = _daily(BULL_DAILY)
    dd.index = dd.index.tz_localize("UTC")
    ok, reason, _ = trend_gate("BUY", dd, pd.Timestamp("2025-06-01"))
    assert ok is False and reason == REJECT_INVALID_INDEX


# ── No forming daily bar ───────────────────────────────────────────────────

def test_forming_daily_bar_is_excluded():
    """Bar opened at T is closed only at T + 1 day. At T + 12h it must not be used."""
    dd = _daily(BULL_DAILY)
    last_open = dd.index[-1]
    before_close = last_open + pd.Timedelta(hours=12)
    closed = closed_daily_bars(dd, before_close)
    assert last_open not in closed.index
    assert len(closed) == len(dd) - 1


def test_bar_is_eligible_exactly_at_its_close():
    dd = _daily(BULL_DAILY)
    last_open = dd.index[-1]
    at_close = last_open + pd.Timedelta(days=1)
    assert last_open in closed_daily_bars(dd, at_close).index


def test_gate_result_does_not_change_when_forming_bar_values_change():
    """Only the closed bars may influence the decision. Altering the forming
    bar's close must not change the gate outcome."""
    closes_a = list(BULL_DAILY)
    closes_b = list(BULL_DAILY)
    dd_a = _daily(closes_a)
    ts = dd_a.index[-1] + pd.Timedelta(hours=12)  # last bar still forming
    closes_b[-1] = 1.0  # extreme change to the forming bar
    dd_b = _daily(closes_b)
    a = trend_gate("BUY", dd_a, ts)
    b = trend_gate("BUY", dd_b, ts)
    assert a[0] == b[0] and a[1] == b[1]
    assert a[2]["ema_fast"] == b[2]["ema_fast"]


# ── Wrapper behaviour when enabled ─────────────────────────────────────────

def test_enabled_allows_buy_with_bullish_daily():
    dd = _daily(BULL_DAILY)
    r = TrendGatedMeanReversion(enabled=True).analyze(
        _df(_down_then_drop()), "XAUUSD", df_daily=dd, decision_ts=_decision_ts(dd)
    )
    assert r["vote"] == "BUY"
    assert r["trend_gate"]["allowed"] is True
    assert r["trend_gate"]["reason"] == "OK"


def test_enabled_rejects_buy_with_bearish_daily():
    dd = _daily(BEAR_DAILY)
    r = TrendGatedMeanReversion(enabled=True).analyze(
        _df(_down_then_drop()), "XAUUSD", df_daily=dd, decision_ts=_decision_ts(dd)
    )
    assert r["vote"] == "NEUTRAL"
    assert r["confidence"] == 0.0
    assert r["reason"] == REJECT_BUY_NOT_BULLISH
    assert r["gated_vote"] == "BUY"
    assert r["trend_gate"]["allowed"] is False


def test_enabled_allows_sell_with_bearish_daily_and_rejects_bullish():
    bear, bull = _daily(BEAR_DAILY), _daily(BULL_DAILY)
    w = TrendGatedMeanReversion(enabled=True)
    ok = w.analyze(_df(_up_then_spike()), "XAUUSD", df_daily=bear, decision_ts=_decision_ts(bear))
    no = w.analyze(_df(_up_then_spike()), "XAUUSD", df_daily=bull, decision_ts=_decision_ts(bull))
    assert ok["vote"] == "SELL"
    assert no["vote"] == "NEUTRAL" and no["reason"] == REJECT_SELL_NOT_BEARISH


def test_enabled_without_decision_ts_fails_closed():
    dd = _daily(BULL_DAILY)
    r = TrendGatedMeanReversion(enabled=True).analyze(
        _df(_down_then_drop()), "XAUUSD", df_daily=dd, decision_ts=None
    )
    assert r["vote"] == "NEUTRAL"
    assert r["reason"] == REJECT_NO_DECISION_TS


def test_enabled_neutral_base_vote_passes_through_unchanged():
    flat = [100.0 + 0.01 * (i % 2) for i in range(60)]
    dd = _daily(BULL_DAILY)
    base = MeanReversionCore().analyze(_df(flat), "XAUUSD", df_daily=dd)
    r = TrendGatedMeanReversion(enabled=True).analyze(
        _df(flat), "XAUUSD", df_daily=dd, decision_ts=_decision_ts(dd)
    )
    assert r["vote"] == base["vote"] == "NEUTRAL"
    assert "trend_gate" not in r


def test_enabled_keeps_entry_and_confidence_unchanged_when_allowed():
    """Allowed signals keep the core's vote and confidence exactly."""
    dd = _daily(BULL_DAILY)
    base = MeanReversionCore().analyze(_df(_down_then_drop()), "XAUUSD", df_daily=dd)
    r = TrendGatedMeanReversion(enabled=True).analyze(
        _df(_down_then_drop()), "XAUUSD", df_daily=dd, decision_ts=_decision_ts(dd)
    )
    assert r["vote"] == base["vote"]
    assert r["confidence"] == base["confidence"]
    assert r["rsi"] == base["rsi"] and r["atr"] == base["atr"]
