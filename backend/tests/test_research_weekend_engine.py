"""Synthetic engine tests for the research weekend policy (Data Task 6A).

Covers: deferred timeout vs SL/TP, filler bars never checked for exits, legacy identity when
no mask is passed, timeout index helper, warm-up start helper, and policy activation flag.
No historical data, no API, no CSV reads.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backtest_production_signal as bps  # noqa: E402
from ml_engine import research_weekend_policy as rwp  # noqa: E402

TF = bps.TF_4H
T0 = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)


def _frame(n, base=100.0, hl=0.1):
    """Flat synthetic frame: open=close=base, high=base+hl, low=base-hl.
    hl=0.1 keeps flat bars below the BE trigger (entry + 0.5*ATR = 100.5)."""
    ts = [T0 + timedelta(hours=4 * k) for k in range(n)]
    return pd.DataFrame({
        "datetime": ts,
        "open": [base] * n,
        "high": [base + hl] * n,
        "low": [base - hl] * n,
        "close": [base] * n,
        "volume": [1.0] * n,
    })


def _bar(k):
    return T0 + timedelta(hours=4 * k)


def _atr(n):
    return pd.Series([1.0] * n)


def _trade(direction="BUY", entry=100.0, sl=95.0, tp=110.0):
    return bps.Trade(
        pair="XAUUSD", direction=direction, entry_price=entry, entry_time=T0,
        sl_price=sl, tp1_price=tp, tp2_price=tp + 1, tp3_price=tp + 2,
        atr_at_entry=1.0, cost_per_unit=0.0, candle_idx=0, confidence=50.0,
        signal_source="strategy",
    )


def _exec_all_but(n, filler_rows):
    m = np.ones(n, dtype=bool)
    for r in filler_rows:
        m[r] = False
    return m


# ── index helpers ─────────────────────────────────────────────────────────────

def test_timeout_index_legacy_when_no_filler():
    m = np.ones(200, dtype=bool)
    assert rwp.timeout_index(m, 10, 60) == 70


def test_timeout_index_defers_to_first_executable_after_due():
    m = _exec_all_but(200, [70, 71, 72])
    assert rwp.timeout_index(m, 10, 60) == 73


def test_timeout_index_executable_due_bar_is_not_deferred():
    m = _exec_all_but(200, [69])
    assert rwp.timeout_index(m, 10, 60) == 70


def test_timeout_index_data_ends_before_horizon():
    m = np.ones(50, dtype=bool)
    assert rwp.timeout_index(m, 10, 60) == 49


def test_warmup_start_without_filler_equals_warmup():
    assert rwp.warmup_start_index(np.ones(300, dtype=bool), 100) == 100


def test_warmup_start_moves_past_filler_inside_warmup():
    m = np.ones(300, dtype=bool)
    m[50:60] = False
    assert rwp.warmup_start_index(m, 100) == 110


# ── _simulate_trade: legacy identity ─────────────────────────────────────────

def test_legacy_none_mask_matches_no_argument():
    n = 120
    df = _frame(n)
    a = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF)
    b = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=None)
    assert a.result == b.result == "TIMEOUT"
    assert a.exit_time == b.exit_time == _bar(70)
    assert a.exit_price == b.exit_price
    assert a.exit_time == b.exit_time


def test_all_executable_mask_equals_legacy_timeout():
    n = 120
    df = _frame(n)
    legacy = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF)
    masked = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF,
                                 executable=np.ones(n, dtype=bool))
    assert masked.result == legacy.result == "TIMEOUT"
    assert masked.exit_time == legacy.exit_time == _bar(70)


# ── _simulate_trade: deferred timeout ────────────────────────────────────────

def test_deferred_timeout_exits_at_first_executable_bar():
    n = 120
    df = _frame(n)  # flat bars never hit SL or TP
    m = _exec_all_but(n, [70, 71])
    t = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=m)
    assert t.result == "TIMEOUT"
    assert t.exit_time == _bar(72)


def test_filler_stop_is_not_checked():
    n = 120
    df = _frame(n)
    # bar 40 would hit the stop, but it is filler: must be ignored
    df.loc[40, "low"] = 80.0
    m = _exec_all_but(n, [40])
    t = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=m)
    assert t.result == "TIMEOUT"
    assert t.exit_time == _bar(70)


def test_executable_stop_still_hits_with_mask():
    n = 120
    df = _frame(n)
    df.loc[40, "low"] = 80.0
    m = _exec_all_but(n, [41, 42])  # bar 40 is executable
    t = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=m)
    assert t.result in ("LOSS_SL", "BE_EXIT")
    assert t.exit_time == _bar(40)


def test_deferred_due_bar_sl_checked_before_timeout():
    """Timeout due at 70 (filler). First executable bar is 71, where SL is hit: stop wins."""
    n = 120
    df = _frame(n)
    df.loc[71, "low"] = 80.0
    m = _exec_all_but(n, [70])
    t = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=m)
    assert t.result == "LOSS_SL"
    assert t.exit_time == _bar(71)


def test_deferred_due_bar_tp_checked_before_timeout():
    n = 120
    df = _frame(n)
    df.loc[71, "high"] = 120.0
    m = _exec_all_but(n, [70])
    t = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=m)
    assert t.exit_time == _bar(71)
    assert t.tp1_hit is True
    assert t.result != "TIMEOUT"


def test_filler_tp_is_not_checked_before_deferred_timeout():
    n = 120
    df = _frame(n)
    df.loc[70, "high"] = 120.0  # filler TP spike
    m = _exec_all_but(n, [70, 71])
    t = bps._simulate_trade(_trade(), df, 10, _atr(n), exit_tf=TF, executable=m)
    assert t.tp1_hit is False
    assert t.result == "TIMEOUT"
    assert t.exit_time == _bar(72)


# ── policy activation via environment flag ───────────────────────────────────

def test_policy_flag_default_off(monkeypatch):
    monkeypatch.delenv(rwp.ENV_FLAG, raising=False)
    assert rwp.policy_enabled() is False


def test_policy_flag_on_only_for_exact_one(monkeypatch):
    monkeypatch.setenv(rwp.ENV_FLAG, "1")
    assert rwp.policy_enabled() is True
    monkeypatch.setenv(rwp.ENV_FLAG, "true")
    assert rwp.policy_enabled() is False
