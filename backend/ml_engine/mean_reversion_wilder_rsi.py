"""
Research-only Wilder RSI variant for the mean-reversion core (Task 7).

STATUS: research only. Not imported by live production. The default RSI is still
MeanReversionCore._calc_rsi (simple rolling mean, protected file, unchanged).
This module is NOT wired into the four registered historical configurations
(ml_engine/mean_reversion_research_config.py). Selecting it requires a separate decision.

METHOD (Wilder, 1978)
  delta_t  = close_t - close_{t-1}
  gain_t   = max(delta_t, 0),  loss_t = max(-delta_t, 0)
  seed     : avg_gain = mean(gain over first `period` deltas), same for loss
  recursion: avg_t = (avg_{t-1} * (period - 1) + x_t) / period
  RS       = avg_gain / avg_loss
  RSI      = 100 - 100 / (1 + RS)

ZERO-LOSS CONVENTION (explicit, no NaN from division)
  avg_loss == 0 and avg_gain > 0  -> RSI 100
  avg_loss == 0 and avg_gain == 0 -> RSI 50 (no movement; never below rsi_oversold)
  avg_loss > 0                    -> standard formula (RSI 0 when avg_gain == 0)

INSUFFICIENT HISTORY
  Fewer than period + 1 closes -> NaN (the seed needs period deltas).

NO LOOK-AHEAD
  Each value uses only closes at or before its own index. The last value is the decision value.
"""
from typing import Optional

import numpy as np
import pandas as pd

from ml_engine.mean_reversion_core import MeanReversionCore

RSI_METHOD_SIMPLE = "simple"   # default: MeanReversionCore._calc_rsi
RSI_METHOD_WILDER = "wilder"   # this module
RSI_METHODS = (RSI_METHOD_SIMPLE, RSI_METHOD_WILDER)


def resolve_rsi_method(name: Optional[str]) -> str:
    """Validate an RSI method name. None or "" -> simple (default). Unknown -> ValueError."""
    if name is None or name == "":
        return RSI_METHOD_SIMPLE
    if name not in RSI_METHODS:
        raise ValueError(f"RSI method={name!r} is not valid; choose one of {list(RSI_METHODS)}")
    return name


def _rsi_from_averages(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def wilder_rsi_series(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder RSI for every bar. NaN until `period` deltas exist (index >= period)."""
    if period < 1:
        raise ValueError(f"period must be >= 1, got {period}")
    values = close.astype(float).to_numpy()
    n = len(values)
    out = np.full(n, np.nan)
    if n < period + 1:
        return pd.Series(out, index=close.index)
    delta = np.diff(values)                      # delta[k] = values[k+1] - values[k]
    gain = np.clip(delta, 0.0, None)
    loss = np.clip(-delta, 0.0, None)
    avg_gain = gain[:period].mean()
    avg_loss = loss[:period].mean()
    out[period] = _rsi_from_averages(avg_gain, avg_loss)
    for k in range(period, len(delta)):
        avg_gain = (avg_gain * (period - 1) + gain[k]) / period
        avg_loss = (avg_loss * (period - 1) + loss[k]) / period
        out[k + 1] = _rsi_from_averages(avg_gain, avg_loss)
    return pd.Series(out, index=close.index)


def wilder_rsi_last(close: pd.Series, period: int = 14) -> float:
    """Last Wilder RSI value, or NaN when history is insufficient."""
    s = wilder_rsi_series(close, period)
    return float(s.iloc[-1]) if len(s) else float("nan")


class WilderRSICore(MeanReversionCore):
    """MeanReversionCore with the Wilder RSI substituted. All other logic is inherited unchanged."""

    def _calc_rsi(self, close: pd.Series) -> float:  # type: ignore[override]
        return wilder_rsi_last(close, self.rsi_period)
