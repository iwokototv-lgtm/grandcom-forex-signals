"""
Focused regression tests for the exit scheduled-close change in backtest_production_signal.

NOT EXECUTED in this task. Test execution requires separate authorisation.

Covers:
  T1  H1 exit timestamps: scheduled close = open + 1h, exit_bar_tf "1h", no H4 flags
  T2  H4 exit timestamps: standard 4h bar, and the deterministic 3h DST example
      (open 2026-10-03 13:00 UTC, close 16:00 UTC, nonstandard flag present)
  T3  H1 isolation: H1 exits never call the H4 validator, even if it would raise
  T4  Invalid H4 timestamps raise H4ScheduledCloseError (naive, NaT, non-datetime, off-grid)
  T5  Invalid H4 exit inside _simulate_trade propagates (no fallback); H1 equivalent does not raise
  T6  exit_time keeps bar-open semantics; exit_bar_close_utc is a separate field
  T7  Date-policy boundary classification uses the elapsed-time boundaries in backtest_validation
  T8  Random-baseline classification: covered by code path only (see report; no unit test)
  T9  Behavioural: serialized pair-level result document carries the H4 fields, nulls for H1
"""
import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import backtest_production_signal as bp
import backtest_validation as bv

UTC = timezone.utc


def _trade(direction="BUY", entry=100.0, sl=99.0, tp1=101.0, tp2=102.0, tp3=103.0):
    return bp.Trade(
        pair="XAUUSD", direction=direction, entry_price=entry,
        entry_time=datetime(2026, 1, 1, tzinfo=UTC),
        sl_price=sl, tp1_price=tp1, tp2_price=tp2, tp3_price=tp3,
        atr_at_entry=1.0, cost_per_unit=0.0, candle_idx=0, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.0, exit_cost_per_unit=0.0,
        exit_index=None, gross_pnl=0.0, net_pnl=0.0, result="ACTIVE",
    )


def _frame(opens_utc, bars):
    """bars: list of (open, high, low, close); opens_utc: list of tz-aware UTC datetimes."""
    rows = [{"datetime": dt, "open": o, "high": h, "low": l, "close": c}
            for dt, (o, h, l, c) in zip(opens_utc, bars)]
    return pd.DataFrame(rows)


# T1 ─────────────────────────────────────────────────────────────────────────

def test_T1_h1_exit_close_is_open_plus_one_hour():
    open_utc = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
    assert bp._exit_close_utc(open_utc, "1h") - open_utc == timedelta(hours=1)


def test_T1_h1_exit_record_has_no_h4_flags():
    open_utc = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
    t = _trade()
    t.exit_time = open_utc
    bp._set_exit_close(t, open_utc, "1h")
    assert t.exit_bar_tf == "1h"
    assert t.exit_bar_close_utc - open_utc == timedelta(hours=1)
    d = bp._trade_to_dict(t)
    assert d["exit_bar_elapsed_h"] == 1.0
    assert d["exit_bar_flags"] == []


# T2 ─────────────────────────────────────────────────────────────────────────

def test_T2_h4_standard_bar_close_is_open_plus_four_hours():
    open_utc = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
    assert bp._exit_close_utc(open_utc, "4h") - open_utc == timedelta(hours=4)


def test_T2_h4_three_hour_dst_example():
    # Deterministic: Sydney spring transition, 2026-10-03.
    open_utc = datetime(2026, 10, 3, 13, 0, tzinfo=UTC)
    close_utc = datetime(2026, 10, 3, 16, 0, tzinfo=UTC)
    assert bp._exit_close_utc(open_utc, "4h") == close_utc
    t = _trade()
    t.exit_time = open_utc
    bp._set_exit_close(t, open_utc, "4h")
    d = bp._trade_to_dict(t)
    assert d["exit_bar_elapsed_h"] == 3.0
    assert d["exit_bar_flags"] == ["h4_nonstandard_duration"]


def test_T2_h4_five_hour_dst_bar():
    open_utc = datetime(2026, 4, 4, 12, 0, tzinfo=UTC)
    assert bp._exit_close_utc(open_utc, "4h") == datetime(2026, 4, 4, 17, 0, tzinfo=UTC)


# T3 ─────────────────────────────────────────────────────────────────────────

def test_T3_h1_exit_never_calls_h4_validator(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("H4 validator must not run for H1 exits")
    monkeypatch.setattr(bv, "h4_scheduled_end", _boom)
    open_utc = datetime(2026, 4, 4, 12, 0, tzinfo=UTC)   # on the H1 grid
    assert bp._exit_close_utc(open_utc, "1h") == open_utc + timedelta(hours=1)
    t = _trade()
    t.exit_time = open_utc
    bp._set_exit_close(t, open_utc, "1h")
    assert t.exit_bar_tf == "1h"


def test_H1_off_grid_open_keeps_pre_change_close_convention():
    # Existing H1 convention (unchanged from pre-change _get_bar_close_time): the close
    # is taken from the candle_utils H1 close, so a 12:30 open closes at 13:00.
    open_utc = datetime(2026, 4, 4, 12, 30, tzinfo=UTC)
    assert bp._exit_close_utc(open_utc, "1h") == datetime(2026, 4, 4, 13, 0, tzinfo=UTC)


# T4 ─────────────────────────────────────────────────────────────────────────

def test_T4_naive_h4_timestamp_raises_not_assumed_utc():
    with pytest.raises(bp.H4ScheduledCloseError):
        bp._exit_close_utc(datetime(2026, 1, 5, 4, 0), "4h")


def test_T4_nat_h4_timestamp_raises():
    with pytest.raises(bp.H4ScheduledCloseError):
        bp._exit_close_utc(pd.NaT, "4h")


def test_T4_non_datetime_h4_timestamp_raises():
    with pytest.raises(bp.H4ScheduledCloseError):
        bp._exit_close_utc("2026-01-05 04:00", "4h")


def test_T4_off_grid_h4_open_raises():
    with pytest.raises(bp.H4ScheduledCloseError):
        bp._exit_close_utc(datetime(2026, 1, 5, 1, 30, tzinfo=UTC), "4h")


def test_T4_h4_validator_error_message_names_the_open():
    with pytest.raises(bp.H4ScheduledCloseError, match="2026-01-05"):
        bp._exit_close_utc(datetime(2026, 1, 5, 1, 30, tzinfo=UTC), "4h")


# T5 ─────────────────────────────────────────────────────────────────────────

def test_T5_invalid_h4_exit_propagates_from_simulate_trade():
    # Entry on bar 0; the stop is hit on bar 1, whose open is off the H4 grid.
    opens = [datetime(2026, 1, 5, 0, 0, tzinfo=UTC), datetime(2026, 1, 5, 1, 30, tzinfo=UTC)]
    df = _frame(opens, [(100.0, 100.2, 99.8, 100.0), (100.0, 100.1, 98.5, 99.0)])
    atr = pd.Series([1.0, 1.0])
    with pytest.raises(bp.H4ScheduledCloseError):
        bp._simulate_trade(_trade(), df, 0, atr, exit_tf="4h")


def test_T5_same_bars_on_h1_do_not_raise():
    opens = [datetime(2026, 1, 5, 0, 0, tzinfo=UTC), datetime(2026, 1, 5, 1, 0, tzinfo=UTC)]
    df = _frame(opens, [(100.0, 100.2, 99.8, 100.0), (100.0, 100.1, 98.5, 99.0)])
    atr = pd.Series([1.0, 1.0])
    t = bp._simulate_trade(_trade(), df, 0, atr, exit_tf="1h")
    assert t.exit_bar_tf == "1h"
    assert t.exit_bar_close_utc == t.exit_time + timedelta(hours=1)


# T6 ─────────────────────────────────────────────────────────────────────────

def test_T6_exit_time_is_bar_open_and_close_is_separate_field():
    opens = [datetime(2026, 10, 3, 9, 0, tzinfo=UTC), datetime(2026, 10, 3, 13, 0, tzinfo=UTC)]
    df = _frame(opens, [(100.0, 100.2, 99.8, 100.0), (100.0, 100.1, 98.5, 99.0)])
    atr = pd.Series([1.0, 1.0])
    t = bp._simulate_trade(_trade(), df, 0, atr, exit_tf="4h")
    assert t.exit_time == datetime(2026, 10, 3, 13, 0, tzinfo=UTC)          # bar OPEN, unchanged
    assert t.exit_bar_close_utc == datetime(2026, 10, 3, 16, 0, tzinfo=UTC)  # scheduled close
    assert t.exit_bar_close_utc != t.exit_time


# T7 ─────────────────────────────────────────────────────────────────────────

def test_T7_decision_in_train_exit_before_b1_is_kept():
    decision = bv.B1_UTC - timedelta(hours=300)
    exit_close = bv.B1_UTC - timedelta(hours=1)
    assert bv.classify_trade_ts(decision, exit_close) == bv.PURGE_KEEP_TRAIN


def test_T7_exit_exactly_at_b1_is_not_kept_in_train():
    decision = bv.B1_UTC - timedelta(hours=300)
    assert bv.classify_trade_ts(decision, bv.B1_UTC) != bv.PURGE_KEEP_TRAIN


def test_T7_decision_inside_embargo_is_embargo():
    decision = bv.B1_UTC - timedelta(hours=10)
    assert bv.classify_trade_ts(decision, bv.B1_UTC + timedelta(hours=4)) == bv.PURGE_EMBARGO


# T8 ─────────────────────────────────────────────────────────────────────────
# Random-baseline classification is called with _exit_close_utc(t.exit_time, primary_tf)
# (backtest_production_signal.py, _random_baseline_cells). No focused unit test is written:
# the function needs the full cell fixture. Not covered by this file.


# T9 ─────────────────────────────────────────────────────────────────────────

def _pair_result(trades=None, h4_rejected=None):
    r = bp.PairResult(pair="XAUUSD", data_source="csv", candles_4h=500, split_idx=300)
    r.oos_start_idx = 300
    r.sample_status = {"in_sample": "ok", "out_sample": "ok"}
    r.macro_counts = {k: 0 for k in bp.MACRO_BUCKETS}
    r.calendar_mode = "disabled"
    r.calendar_status = "disabled"
    r.h4_rejected_bar_count = h4_rejected
    r.in_sample.trades = list(trades or [])
    return r


def _h4_trade(open_utc, tf="4h"):
    t = _trade()
    t.exit_time = open_utc
    bp._set_exit_close(t, open_utc, tf)
    return t


def test_T9_serialized_pair_document_carries_h4_fields():
    nonstd = _h4_trade(datetime(2026, 10, 3, 13, 0, tzinfo=UTC))
    std = _h4_trade(datetime(2026, 1, 5, 4, 0, tzinfo=UTC))
    r = _pair_result(trades=[nonstd, std], h4_rejected=3)
    doc = json.loads(json.dumps(bp.build_result_document([r])))
    pair = doc["pairs"][0]
    assert pair["h4_rejected_bar_count"] == 3
    assert pair["h4_nonstandard_bar_count"] == 1
    assert pair["h4_nonstandard_bars"][0]["exit_bar_close_utc"].startswith("2026-10-03T16:00")
    assert pair["h4_nonstandard_bars"][0]["elapsed_h"] == 3.0
    assert "exit_bar_flags" in pair["strategy_trades"][0]


def test_T9_h1_pair_reports_null_rejected_count_and_no_h4_flags():
    h1 = _h4_trade(datetime(2026, 10, 3, 13, 0, tzinfo=UTC), tf="1h")
    r = _pair_result(trades=[h1], h4_rejected=None)
    doc = json.loads(json.dumps(bp.build_result_document([r])))
    pair = doc["pairs"][0]
    assert pair["h4_rejected_bar_count"] is None
    assert pair["h4_nonstandard_bar_count"] == 0
    assert pair["h4_nonstandard_bars"] == []
    assert pair["strategy_trades"][0]["exit_bar_flags"] == []
