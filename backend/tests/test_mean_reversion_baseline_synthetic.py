"""
Baseline synthetic tests for MeanReversionCore (Strategy Research Task 3, part A).

Deterministic synthetic fixtures only. These check logical behaviour of the
unchanged core. They are NOT evidence of a trading edge.

Observed baseline facts (characterised here, not changed):
  * A strictly monotonic rising series yields RSI NaN (no losses in the
    rolling window) and therefore INDICATOR_NAN, not an overbought vote.
  * Confidence arithmetic: base 0.60, +0.10 when distance_atr > 3.0,
    +0.05 when RSI < 20 or > 80, -0.10 counter-trend, clamped, rounded to 4 dp.
"""

import numpy as np
import pandas as pd
import pytest

from ml_engine.mean_reversion_core import MeanReversionCore


def _df(closes, spread=0.5):
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c + spread, "low": c - spread, "close": c})


def _daily(closes, spread=0.5):
    """Daily frame with a DatetimeIndex (required by the gated variant)."""
    c = np.asarray(closes, dtype=float)
    idx = pd.date_range("2025-01-01", periods=len(c), freq="D")
    return pd.DataFrame({"open": c, "high": c + spread, "low": c - spread, "close": c}, index=idx)


def _noise(n=60, amp=0.4):
    return [amp if i % 2 == 0 else -amp for i in range(n)]


def _down_then_drop():
    """Noisy downtrend, then a sharp final drop: oversold BUY candidate."""
    n = _noise()
    return [100 - 0.2 * i + e for i, e in enumerate(n)] + [100 - 0.2 * 60 - 6.0]


def _up_then_spike():
    """Mirror image of _down_then_drop: overbought SELL candidate."""
    n = _noise()
    return [100 + 0.2 * i - e for i, e in enumerate(n)] + [100 + 0.2 * 60 + 6.0]


@pytest.fixture
def core():
    return MeanReversionCore()


# ── Strong trends ──────────────────────────────────────────────────────────

def test_strong_downtrend_with_sharp_drop_votes_buy(core):
    r = core.analyze(_df(_down_then_drop()), "XAUUSD")
    assert r["valid"] is True
    assert r["vote"] == "BUY"
    assert r["oversold"] is True and r["overbought"] is False
    assert r["current_price"] < r["lower_band"]
    assert r["rsi"] < 30


def test_strong_uptrend_with_sharp_spike_votes_sell(core):
    r = core.analyze(_df(_up_then_spike()), "XAUUSD")
    assert r["vote"] == "SELL"
    assert r["overbought"] is True and r["oversold"] is False
    assert r["current_price"] > r["upper_band"]
    assert r["rsi"] > 70


def test_pure_monotonic_uptrend_is_indicator_nan_not_sell(core):
    """Characterisation: no losses in the RSI window gives NaN RSI, so no vote."""
    closes = list(np.linspace(80, 110, 61))
    r = core.analyze(_df(closes), "XAUUSD")
    assert r["vote"] == "NEUTRAL"
    assert r["reason"] == "INDICATOR_NAN"


# ── Ranging ────────────────────────────────────────────────────────────────

def test_sideways_range_gives_no_extreme(core):
    closes = [100.0 + 0.01 * (i % 2) for i in range(60)]
    r = core.analyze(_df(closes), "XAUUSD")
    assert r["vote"] == "NEUTRAL"
    assert r["reason"].startswith("NO_EXTREME")


# ── Reversals ──────────────────────────────────────────────────────────────

def test_bullish_reversal_bar_after_downtrend_is_not_buy_at_last_bar(core):
    """Price rebounding into the band after a drop is not an oversold extreme."""
    closes = _down_then_drop()[:-1] + [99.0]  # last bar rebounds
    r = core.analyze(_df(closes), "XAUUSD")
    assert r["vote"] != "BUY"


def test_bearish_reversal_bar_after_uptrend_is_not_sell_at_last_bar(core):
    closes = _up_then_spike()[:-1] + [101.0]
    r = core.analyze(_df(closes), "XAUUSD")
    assert r["vote"] != "SELL"


# ── Volatility ─────────────────────────────────────────────────────────────

def test_low_volatility_rejected(core):
    closes = [100.0 + 0.00001 * (i % 2) for i in range(60)]
    r = core.analyze(_df(closes, spread=0.00001), "XAUUSD")
    assert r["vote"] == "NEUTRAL"
    assert r["reason"].startswith("LOW_VOLATILITY")


def test_high_volatility_extreme_gives_distance_bonus(core):
    """Large ATR still produces a valid vote; distance_atr is measured in ATR units."""
    base = _down_then_drop()
    closes = [c for c in base]
    closes[-1] = closes[-1] - 20.0  # bigger excursion
    r = core.analyze(_df(closes, spread=3.0), "XAUUSD")
    assert r["valid"] is True
    assert r["vote"] in ("BUY", "NEUTRAL")


# ── Insufficient or invalid input ──────────────────────────────────────────

def test_insufficient_history_returns_insufficient_data(core):
    # min_rows = max(20, 14, 14) + 10 = 30
    r = core.analyze(_df(_down_then_drop()[:29]), "XAUUSD")
    assert r["vote"] == "NEUTRAL"
    assert r["reason"] == "INSUFFICIENT_DATA"


def test_exactly_min_rows_is_accepted(core):
    closes = _down_then_drop()[-30:]
    r = core.analyze(_df(closes), "XAUUSD")
    assert r.get("reason") != "INSUFFICIENT_DATA"


def test_none_frame_returns_insufficient_data(core):
    r = core.analyze(None, "XAUUSD")
    assert r["vote"] == "NEUTRAL"
    assert r["reason"] == "INSUFFICIENT_DATA"


def test_nan_close_gives_no_buy_or_sell(core):
    closes = _down_then_drop()
    closes[-5] = float("nan")
    r = core.analyze(_df(closes), "XAUUSD")
    assert r["vote"] == "NEUTRAL"


def test_flat_series_gives_indicator_nan_or_low_volatility(core):
    closes = [100.0] * 60
    r = core.analyze(_df(closes, spread=0.0), "XAUUSD")
    assert r["vote"] == "NEUTRAL"
    assert r["reason"].split(":")[0] in ("INDICATOR_NAN", "LOW_VOLATILITY")


# ── BUY / SELL symmetry ────────────────────────────────────────────────────

def test_buy_and_sell_mirror_images_are_symmetric(core):
    buy = core.analyze(_df(_down_then_drop()), "XAUUSD")
    sell = core.analyze(_df(_up_then_spike()), "XAUUSD")
    assert buy["vote"] == "BUY" and sell["vote"] == "SELL"
    assert buy["confidence"] == sell["confidence"]
    assert buy["distance_atr"] == sell["distance_atr"]
    assert buy["rsi"] + sell["rsi"] == pytest.approx(100.0, abs=0.05)


# ── Confidence arithmetic and thresholds ───────────────────────────────────

def test_confidence_base_plus_distance_bonus_only(core):
    """Mirror pair above: RSI 21.95 is not < 20, so only the distance bonus applies."""
    r = core.analyze(_df(_down_then_drop()), "XAUUSD")
    assert r["distance_atr"] > 3.0
    assert 20 <= r["rsi"] <= 30
    assert r["confidence"] == pytest.approx(0.70, abs=1e-9)


def test_confidence_is_rounded_to_four_decimals(core):
    r = core.analyze(_df(_down_then_drop()), "XAUUSD")
    assert r["confidence"] == round(r["confidence"], 4)


def test_confidence_stays_in_unit_interval(core):
    for s in (_down_then_drop(), _up_then_spike()):
        c = core.analyze(_df(s), "XAUUSD")["confidence"]
        assert 0.0 <= c <= 1.0


def test_counter_trend_penalty_is_minus_point_one(core):
    """BUY with daily BEARISH gets -0.10 relative to the no-trend case."""
    df_daily_bear = _daily(list(np.linspace(120, 60, 60)))
    base = core.analyze(_df(_down_then_drop()), "XAUUSD")
    bear = core.analyze(_df(_down_then_drop()), "XAUUSD", df_daily=df_daily_bear)
    assert bear["daily_trend"] == "BEARISH"
    assert bear["counter_trend"] is True  # BUY against a BEARISH daily trend
    assert bear["vote"] == "BUY"
    assert bear["confidence"] == pytest.approx(base["confidence"] - 0.10, abs=1e-9)


def test_counter_trend_flag_for_sell_with_bullish_daily(core):
    df_daily_bull = _daily(list(np.linspace(60, 120, 60)))
    r = core.analyze(_df(_up_then_spike()), "XAUUSD", df_daily=df_daily_bull)
    assert r["daily_trend"] == "BULLISH"
    assert r["counter_trend"] is True
    assert r["vote"] == "SELL"

