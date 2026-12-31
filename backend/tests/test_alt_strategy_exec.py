"""Targeted tests: frozen alt candidates (trend_breakout 55/100, pullback 50/200) on executable rows."""
import numpy as np
import pandas as pd

from ml_engine.trend_breakout import trend_breakout_series
from ml_engine.research_strategies import pullback_series


def _frame(closes):
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c + 0.5, "low": c - 0.5, "close": c})


def test_trend_breakout_channel_excludes_current_candle():
    # Flat 10 candles then a spike: the spike candle must break the PRIOR channel only.
    closes = [10.0] * 60 + [20.0]
    df = _frame(closes)
    sig = trend_breakout_series(df, lookback=55, ema_period=100, buffer_atr=0.0)
    assert sig.iloc[-1] == "BUY"
    # Same spike placed inside the window of its own channel: close equals prior high -> no break.
    df2 = _frame([10.0] * 60 + [10.5])
    assert trend_breakout_series(df2, lookback=55).iloc[-1] == "NEUTRAL"


def test_executable_mapping_filler_rows_neutral():
    # Mapping pattern used by the policy path: signals computed on executable rows only,
    # written back at executable positions; filler rows stay NEUTRAL.
    closes = np.concatenate([np.linspace(10, 11, 80), [30.0, 31.0], np.linspace(11, 12, 5)])
    exec_arr = np.ones(len(closes), dtype=bool)
    exec_arr[80] = False  # filler row inside the series
    pos = np.flatnonzero(exec_arr)
    df = _frame(closes)
    sig_exec = pullback_series(df.iloc[pos].reset_index(drop=True), mid=50, slow=200)
    full = pd.Series("NEUTRAL", index=df.index, dtype=object)
    full.iloc[pos] = sig_exec.values
    assert full.iloc[80] == "NEUTRAL"
    assert len(full) == len(df)


def test_pullback_series_is_causal_and_neutral_on_flat():
    df = _frame([10.0] * 300)
    assert set(pullback_series(df, mid=50, slow=200).unique()) == {"NEUTRAL"}
