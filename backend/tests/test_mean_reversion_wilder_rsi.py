"""Task 7 A: Wilder RSI research variant vs an independent loop reference, plus default pin."""
import math

import numpy as np
import pandas as pd
import pytest

from ml_engine.mean_reversion_core import MeanReversionCore
from ml_engine.mean_reversion_wilder_rsi import (
    RSI_METHOD_SIMPLE,
    RSI_METHOD_WILDER,
    WilderRSICore,
    resolve_rsi_method,
    wilder_rsi_last,
    wilder_rsi_series,
)


def _reference_wilder(closes, period):
    """Independent plain-loop Wilder RSI: returns the last value (NaN if insufficient)."""
    n = len(closes)
    if n < period + 1:
        return float("nan")
    deltas = [closes[i] - closes[i - 1] for i in range(1, n)]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
    if al == 0.0:
        return 100.0 if ag > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + ag / al)


def _series(values):
    return pd.Series(np.asarray(values, dtype=float))


RISING = [float(x) for x in range(1, 40)]
FALLING = [float(100 - x) for x in range(40)]
FLAT = [5.0] * 40
MIXED = list(np.round(10 + np.cumsum(np.random.default_rng(7).normal(0, 0.5, 80)), 6))
VOLATILE = [100.0 * (1.0 + (0.5 if i % 2 else -0.45)) ** 1 for i in range(60)]
VOLATILE = list(np.round(np.array([100.0, 150.0, 60.0, 180.0, 40.0] * 12), 6))


@pytest.mark.parametrize("name,closes", [
    ("rising", RISING), ("falling", FALLING), ("flat", FLAT),
    ("mixed", MIXED), ("volatile", VOLATILE),
])
@pytest.mark.parametrize("period", [2, 14])
def test_series_matches_independent_reference_at_every_bar(name, closes, period):
    got = wilder_rsi_series(_series(closes), period).to_numpy()
    for k in range(len(closes)):
        ref = _reference_wilder(closes[: k + 1], period)
        if math.isnan(ref):
            assert math.isnan(got[k]), f"{name} bar {k}"
        else:
            assert got[k] == pytest.approx(ref, abs=1e-9), f"{name} bar {k}"


def test_hand_worked_values():
    # closes 10,11,10,12 period 2: deltas +1,-1,+2. Seed (+1,-1): avg_gain=0.5, avg_loss=0.5 -> 50.
    # Next +2: avg_gain=(0.5+2)/2=1.25, avg_loss=0.25 -> RS=5 -> 83.3333...
    s = wilder_rsi_series(_series([10.0, 11.0, 10.0, 12.0]), 2).to_numpy()
    assert math.isnan(s[0]) and math.isnan(s[1])
    assert s[2] == pytest.approx(50.0)
    assert s[3] == pytest.approx(100.0 - 100.0 / 6.0, abs=1e-9)


def test_rising_is_100_falling_is_0_flat_is_50():
    assert wilder_rsi_last(_series(RISING), 14) == pytest.approx(100.0)
    assert wilder_rsi_last(_series(FALLING), 14) == pytest.approx(0.0)
    assert wilder_rsi_last(_series(FLAT), 14) == pytest.approx(50.0)


def test_insufficient_history_is_nan():
    assert math.isnan(wilder_rsi_last(_series(RISING[:14]), 14))   # needs period + 1 closes
    assert not math.isnan(wilder_rsi_last(_series(RISING[:15]), 14))


def test_no_look_ahead_prefix_stable():
    full = wilder_rsi_series(_series(MIXED), 14).to_numpy()
    for k in (20, 40, 60):
        pref = wilder_rsi_series(_series(MIXED[: k + 1]), 14).to_numpy()
        assert pref[k] == pytest.approx(full[k], abs=1e-12)


def test_no_nan_or_inf_on_zero_loss_windows():
    vals = wilder_rsi_series(_series(RISING + FLAT), 14).dropna().to_numpy()
    assert np.isfinite(vals).all()


def test_invalid_period_raises():
    with pytest.raises(ValueError):
        wilder_rsi_series(_series(RISING), 0)


def test_resolve_rsi_method_defaults_and_rejects():
    assert resolve_rsi_method(None) == RSI_METHOD_SIMPLE
    assert resolve_rsi_method("") == RSI_METHOD_SIMPLE
    assert resolve_rsi_method("wilder") == RSI_METHOD_WILDER
    with pytest.raises(ValueError, match="RSI method"):
        resolve_rsi_method("Wilder")
    with pytest.raises(ValueError):
        resolve_rsi_method("ema")


def test_default_core_rsi_unchanged_and_defect_pinned():
    # Default simple RSI on a rising series is NaN (zero rolling loss -> NaN). Pinned, not changed.
    assert math.isnan(MeanReversionCore()._calc_rsi(_series(RISING)))


def test_wilder_core_overrides_only_rsi():
    core = WilderRSICore()
    assert core._calc_rsi(_series(RISING)) == pytest.approx(100.0)
    assert core.rsi_period == MeanReversionCore().rsi_period
    assert core.rsi_oversold == MeanReversionCore().rsi_oversold
