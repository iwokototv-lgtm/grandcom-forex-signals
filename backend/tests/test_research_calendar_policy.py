"""Calendar-only research weekend policy (Task 6C, final option i).

Small deterministic fixtures. Proves: exclusion depends only on the bar-open timestamp,
never on OHLC; prefix invariance (appending later bars never changes earlier mask values or
timeout/warm-up indices); DST edges; Monday fully executable; no blanket Sat/Sun exclusion;
timeout deferral; flag-off default.
"""
import numpy as np
import pandas as pd
import pytest
from ml_engine import research_weekend_policy as p


def _frame(start, n, tf, price_fn=None):
    step = pd.Timedelta(hours=1) if tf == "H1" else pd.Timedelta(hours=4)
    ts = pd.date_range(start, periods=n, freq=step, tz="UTC")
    px = [3000.0 + (price_fn(i) if price_fn else 0.0) for i in range(n)]
    return pd.DataFrame({"datetime": ts, "open": px, "high": px, "low": px, "close": px, "volume": 0})


def _excluded_stamps(df, tf):
    m = p.calendar_mask(df, tf)
    return [str(t) for t, ok in zip(df["datetime"], m) if not ok]


# ---- flag default -------------------------------------------------------------------------
def test_policy_flag_off_by_default(monkeypatch):
    monkeypatch.delenv(p.ENV_FLAG, raising=False)
    assert p.policy_enabled() is False


# ---- DST edges (bar open instants) --------------------------------------------------------
@pytest.mark.parametrize("ts,excluded", [
    ("2025-01-10 20:00", False),  # Fri AEDT before window start
    ("2025-01-10 21:00", True),   # Fri AEDT window start (inclusive)
    ("2025-01-12 19:00", True),   # Sun AEDT last in-window open
    ("2025-01-12 20:00", False),  # Sun AEDT end (exclusive) kept
    ("2025-07-11 21:00", False),  # Fri AEST before window start
    ("2025-07-11 22:00", True),   # Fri AEST window start
    ("2025-07-13 20:00", True),   # Sun AEST last in-window open
    ("2025-07-13 21:00", False),  # Sun AEST end kept
])
def test_dst_window_edges(ts, excluded):
    df = _frame(pd.Timestamp(ts, tz="UTC"), 1, "H1")
    assert p.calendar_mask(df, "H1")[0] == (not excluded)


def test_monday_and_thursday_fully_executable():
    df = _frame(pd.Timestamp("2025-07-14 00:00", tz="UTC"), 24, "H1")  # Monday
    assert p.calendar_mask(df, "H1").all()
    df2 = _frame(pd.Timestamp("2025-07-10 00:00", tz="UTC"), 24, "H1")  # Thursday
    assert p.calendar_mask(df2, "H1").all()


def test_no_blanket_saturday_exclusion_before_window():
    # Fri 20:00 UTC (AEST) is a real trading hour: must stay executable even though the
    # bar label is Friday evening, and Saturday rows are inside the window only by timestamp.
    df = _frame(pd.Timestamp("2025-07-11 20:00", tz="UTC"), 2, "H1")
    assert p.calendar_mask(df, "H1").tolist() == [True, True]


# ---- OHLC independence (no data dependence) -----------------------------------------------
def test_mask_independent_of_ohlc():
    flat = _frame(pd.Timestamp("2025-07-11 00:00", tz="UTC"), 200, "H1")
    noisy = _frame(pd.Timestamp("2025-07-11 00:00", tz="UTC"), 200, "H1",
                   price_fn=lambda i: (i * 37 % 11) * 0.5)
    assert p.calendar_mask(flat, "H1").tolist() == p.calendar_mask(noisy, "H1").tolist()


# ---- prefix invariance / no look-ahead ----------------------------------------------------
def test_mask_prefix_invariant_appending_future_bars():
    full = _frame(pd.Timestamp("2025-07-10 00:00", tz="UTC"), 24 * 10, "H1")
    k = 24 * 5
    pre = full.iloc[:k].reset_index(drop=True)
    assert p.calendar_mask(full, "H1")[:k].tolist() == p.calendar_mask(pre, "H1").tolist()


def test_timeout_and_warmup_prefix_invariant():
    full = _frame(pd.Timestamp("2025-07-10 00:00", tz="UTC"), 24 * 10, "H1")
    m_full = p.calendar_mask(full, "H1")
    k = 24 * 5
    m_pre = m_full[:k]
    entry = 30
    t_full = p.timeout_index(m_full, entry, 12)
    t_pre = p.timeout_index(m_pre, entry, 12)
    # a timeout decided inside the prefix must not change when more bars are appended
    if t_pre < k:
        assert t_full == t_pre
    w_pre = p.warmup_start_index(m_pre, 5)
    if w_pre < k:
        assert p.warmup_start_index(m_full, 5) == w_pre


# ---- timeout deferral and warm-up ---------------------------------------------------------
def test_timeout_defers_past_window():
    # Entry Fri 20:00 UTC (AEST); horizon 2 bars later (Fri 22:00) is inside the window, so the
    # timeout defers to the first executable row after it (Sun 21:00 UTC).
    df = _frame(pd.Timestamp("2025-07-11 20:00", tz="UTC"), 72, "H1")
    m = p.calendar_mask(df, "H1")
    t = p.timeout_index(m, 0, 2)
    assert m[t]
    assert t == 2 + int(np.flatnonzero(m[2:])[0])


def test_warmup_counts_only_executable_rows():
    m = np.array([True, False, False, True, True, True])
    # executable rows are 0,3,4,5: 3rd is index 4 -> loop starts at 5; 2nd is index 3 -> starts at 4
    assert p.warmup_start_index(m, 3) == 5
    assert p.warmup_start_index(m, 2) == 4


def test_h4_calendar_uses_open_label():
    # H4 mask uses the bar open label only: open Fri 20:00 UTC kept, open Fri 22:00 UTC excluded.
    df = _frame(pd.Timestamp("2025-07-11 20:00", tz="UTC"), 2, "H4")
    assert p.calendar_mask(df, "H4").tolist() == [True, False]
    df2 = _frame(pd.Timestamp("2025-07-11 22:00", tz="UTC"), 1, "H4")
    assert p.calendar_mask(df2, "H4").tolist() == [False]


def test_unsupported_tf_rejected():
    df = _frame(pd.Timestamp("2025-07-11 00:00", tz="UTC"), 2, "H1")
    with pytest.raises(ValueError):
        p.calendar_mask(df, "D1")
