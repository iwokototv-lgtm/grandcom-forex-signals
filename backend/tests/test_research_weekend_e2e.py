"""Synthetic integration tests for the research weekend policy (Data Task 6B).

Covers: daily EMA20/50 gate index, deferred timeout interaction with SL/TP on the
executable bar, filler bars never checked for exits, legacy identity with no mask,
and frozen-config constants. No CSV writes, no API, no historical backtest.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backtest_production_signal as bps  # noqa: E402
from ml_engine import research_weekend_policy as rwp  # noqa: E402

TF = bps.TF_4H
T0 = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)


def _frame(n, base=100.0, hl=0.1):
    ts = [T0 + timedelta(hours=4 * k) for k in range(n)]
    return pd.DataFrame({
        "datetime": ts,
        "open": [base] * n,
        "high": [base + hl] * n,
        "low": [base - hl] * n,
        "close": [base] * n,
        "volume": [1.0] * n,
    })


def _trade(direction="BUY", entry=100.0, sl=95.0, tp=110.0):
    return bps.Trade(
        pair="XAUUSD", direction=direction, entry_price=entry, entry_time=T0,
        sl_price=sl, tp1_price=tp, tp2_price=tp + 1, tp3_price=tp + 2,
        atr_at_entry=1.0, cost_per_unit=0.0, candle_idx=0, confidence=50.0,
        signal_source="strategy",
    )


def _atr(n):
    return pd.Series([1.0] * n)


# ── frozen configuration constants ────────────────────────────────────────────

def test_warmup_and_timeout_constants_unchanged():
    assert bps.WARMUP_CANDLES == 100
    assert bps.TIMEOUT_CANDLES == 60


def test_daily_gate_constant_is_55_closed_rows():
    assert rwp.DAILY_GATE_MIN_CLOSED == 55


# ── daily EMA20/50 gate index ─────────────────────────────────────────────────

def _daily_frame(n):
    ts = [datetime(2024, 1, 1, 20, 0, tzinfo=timezone.utc) + timedelta(days=k) for k in range(n)]
    return pd.DataFrame({"datetime": ts, "open": [1.0] * n, "high": [1.0] * n,
                         "low": [1.0] * n, "close": [1.0] * n})


def test_daily_gate_close_is_55th_open_plus_one_day():
    d = _daily_frame(60)
    close = rwp.daily_gate_close(d)
    assert close == pd.Timestamp(d["datetime"].iloc[54]) + pd.Timedelta(days=1)


def test_daily_gate_index_first_decision_with_close_at_or_after_gate():
    h4 = pd.DataFrame({"datetime": [datetime(2024, 3, 18, 16, 0, tzinfo=timezone.utc)
                                    + timedelta(hours=4 * k) for k in range(4)]})
    gate = pd.Timestamp("2024-03-18 20:00", tz="UTC")
    # open 16:00 + 4h = 20:00 >= gate -> index 0
    assert rwp.daily_gate_index(h4, "H4", gate) == 0
    # bar open 20:00 closes 00:00 on 03-19 -> first bar whose close >= gate is index 1
    gate2 = pd.Timestamp("2024-03-19 00:00", tz="UTC")
    assert rwp.daily_gate_index(h4, "H4", gate2) == 1


# ── deferred timeout vs SL/TP on the executable bar ───────────────────────────

def test_deferred_timeout_sl_on_executable_bar_wins_over_timeout():
    n = 200
    df = _frame(n)
    # horizon row 70 is filler; first executable after due is 71
    m = np.ones(n, dtype=bool)
    m[70] = False
    # bar 71 breaches SL (low <= 95)
    df.loc[71, "low"] = 94.0
    df.loc[71, "open"] = 100.0
    tr = bps._simulate_trade(_trade(), df, 10, _atr(n), TF, executable=m)
    assert tr.result == "LOSS_SL"
    assert tr.exit_time == df["datetime"].iloc[71]


def test_deferred_timeout_no_hit_times_out_at_executable_close():
    n = 200
    df = _frame(n)
    m = np.ones(n, dtype=bool)
    m[70] = False
    tr = bps._simulate_trade(_trade(), df, 10, _atr(n), TF, executable=m)
    assert tr.result == "TIMEOUT"
    assert tr.exit_time == df["datetime"].iloc[71]


def test_filler_bar_price_cannot_trigger_exit():
    n = 200
    df = _frame(n)
    m = np.ones(n, dtype=bool)
    m[20] = False
    df.loc[20, "low"] = 50.0  # synthetic filler spike through SL
    tr = bps._simulate_trade(_trade(), df, 10, _atr(n), TF, executable=m)
    assert tr.result == "TIMEOUT"
    assert tr.exit_time == df["datetime"].iloc[70]


def test_legacy_identity_without_mask_times_out_at_row_horizon():
    n = 200
    df = _frame(n)
    tr = bps._simulate_trade(_trade(), df, 10, _atr(n), TF)
    assert tr.result == "TIMEOUT"
    assert tr.exit_time == df["datetime"].iloc[70]


def test_deferred_timeout_sl_on_filler_bar_not_applied():
    n = 200
    df = _frame(n)
    m = np.ones(n, dtype=bool)
    m[70] = False
    df.loc[70, "low"] = 50.0  # filler bar, must be ignored
    tr = bps._simulate_trade(_trade(), df, 10, _atr(n), TF, executable=m)
    assert tr.result == "TIMEOUT"
    assert tr.exit_time == df["datetime"].iloc[71]
