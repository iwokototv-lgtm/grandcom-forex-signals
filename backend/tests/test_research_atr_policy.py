"""Research weekend policy: ATR must not consume filler (non-executable) bars.

Targeted checks for the ATR fix in backtest_production_signal.py:
- _atr_series_executable excludes filler rows from the Wilder recursion.
- Filler rows are NaN; original index labels and row count are preserved.
- With no filler, the policy ATR equals the legacy ATR.
- The legacy _compute_atr_series is unchanged (filler present -> differs).
"""
import numpy as np
import pandas as pd
import pytest

import backtest_production_signal as bps


def _frame(n, start="2025-01-06 00:00", freq="4h"):
    idx = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    rng = np.random.default_rng(7)
    close = 3000.0 + np.cumsum(rng.normal(0, 5, n))
    high = close + rng.uniform(1, 4, n)
    low = close - rng.uniform(1, 4, n)
    return pd.DataFrame({"datetime": idx, "open": close, "high": high,
                         "low": low, "close": close, "volume": 0.0}, index=idx)


def test_no_filler_matches_legacy():
    df = _frame(120)
    exec_arr = np.ones(len(df), dtype=bool)
    got = bps._atr_series_executable(df, exec_arr, 14)
    legacy = bps._compute_atr_series(df, 14)
    pd.testing.assert_series_equal(got, legacy, check_names=False)


def test_filler_rows_are_nan_and_excluded_from_recursion():
    df = _frame(120)
    exec_arr = np.ones(len(df), dtype=bool)
    exec_arr[40:52] = False  # a 12-bar filler block
    got = bps._atr_series_executable(df, exec_arr, 14)
    assert got.index.equals(df.index)
    assert len(got) == len(df)
    assert got.iloc[40:52].isna().all()
    # Equals ATR computed on the executable subsequence, mapped back.
    sub = df.loc[exec_arr].reset_index(drop=True)
    ref = bps._compute_atr_series(sub, 14).values
    np.testing.assert_allclose(got[exec_arr].values, ref, rtol=0, atol=0)


def test_legacy_full_frame_differs_when_filler_present():
    # Proves the defect: the legacy full-frame ATR is contaminated by filler bars.
    df = _frame(120)
    exec_arr = np.ones(len(df), dtype=bool)
    exec_arr[40:52] = False
    legacy = bps._compute_atr_series(df, 14)
    policy = bps._atr_series_executable(df, exec_arr, 14)
    post = policy.iloc[60:]
    assert not np.allclose(legacy.iloc[60:].values, post.values, equal_nan=True)


def test_length_mismatch_rejected():
    df = _frame(10)
    with pytest.raises(ValueError):
        bps._atr_series_executable(df, np.ones(9, dtype=bool), 14)


def test_runner_child_env_sets_weekend_policy_flag():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "compare_split", "/app/research/runner/compare_split.py")
    cs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cs)
    env = cs.child_env("H4", "date", Path("/tmp"), Path("/tmp/r.json"))
    assert env["BT_RESEARCH_WEEKEND_POLICY"] == "1"
    assert env["BT_SPLIT_POLICY"] == "date"
