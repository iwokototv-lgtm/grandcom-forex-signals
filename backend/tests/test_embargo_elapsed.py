"""
Elapsed-time embargo tests (spec section 5, Task 57).

Boundaries are UTC instants: B1 = 2025-07-01 00:00 UTC, B2 = 2025-10-01 00:00 UTC.
A decision whose scheduled close lies in [B-240h, B) is embargoed. 240h is 10 days.
  embargo before B1: [2025-06-21 00:00, 2025-07-01 00:00) UTC
  embargo before B2: [2025-09-21 00:00, 2025-10-01 00:00) UTC
"""

from datetime import datetime, timedelta, timezone

import pytest

import backtest_validation as bv
from d1_session import d1_close_utc, d1_open_utc

UTC = timezone.utc


def u(*a):
    return datetime(*a, tzinfo=UTC)


# ── boundary arithmetic ──────────────────────────────────────────────────────

def test_embargo_is_240_elapsed_hours_before_each_boundary():
    assert bv.EMBARGO_HOURS == 240
    assert bv.embargo_start(bv.B1_UTC) == u(2025, 6, 21, 0)
    assert bv.embargo_start(bv.B2_UTC) == u(2025, 9, 21, 0)
    assert bv.B1_UTC - bv.embargo_start(bv.B1_UTC) == timedelta(hours=240)


# ── H1 boundaries (decision close = open + 1h) ───────────────────────────────

@pytest.mark.parametrize("close, expected", [
    (u(2025, 6, 20, 23), bv.PERIOD_TRAIN),        # 1h before embargo start: train
    (u(2025, 6, 21, 0), bv.PURGE_EMBARGO),        # exactly 240h before B1: embargoed
    (u(2025, 6, 30, 23), bv.PURGE_EMBARGO),       # last H1 close before B1: embargoed
    (u(2025, 7, 1, 0), bv.PERIOD_VALIDATION),     # exactly B1: validation, not embargoed
    (u(2025, 9, 20, 23), bv.PERIOD_VALIDATION),   # 1h before B2 embargo: validation
    (u(2025, 9, 21, 0), bv.PURGE_EMBARGO),        # exactly 240h before B2: embargoed
    (u(2025, 9, 30, 23), bv.PURGE_EMBARGO),
    (u(2025, 10, 1, 0), bv.PERIOD_OOS),           # exactly B2: OOS
])
def test_h1_decision_close_boundaries(close, expected):
    assert bv.decision_period(close) == expected


# ── H4 boundaries (decision close = open + 4h) ───────────────────────────────

def test_h4_boundaries_use_elapsed_hours_not_bar_count():
    # H4 bar closing 2025-06-21 00:00 is the first embargoed close; 60 H4 bars = 240h.
    assert bv.decision_period(u(2025, 6, 20, 20)) == bv.PERIOD_TRAIN
    assert bv.decision_period(u(2025, 6, 21, 0)) == bv.PURGE_EMBARGO
    assert bv.decision_period(u(2025, 7, 1, 0)) == bv.PERIOD_VALIDATION


# ── D1 boundaries (Sydney session close) ─────────────────────────────────────

def test_d1_label_2025_06_30_closes_21_utc_and_is_embargoed():
    close = d1_close_utc(d1_open_utc(datetime(2025, 6, 30).date()))
    assert close == u(2025, 6, 30, 21)
    assert bv.decision_period(close) == bv.PURGE_EMBARGO


def test_d1_label_2025_06_20_closes_before_embargo_is_train():
    close = d1_close_utc(d1_open_utc(datetime(2025, 6, 20).date()))
    assert close == u(2025, 6, 20, 21)
    assert bv.decision_period(close) == bv.PERIOD_TRAIN


def test_d1_label_2025_06_21_closes_inside_embargo():
    close = d1_close_utc(d1_open_utc(datetime(2025, 6, 21).date()))
    assert close == u(2025, 6, 21, 21)
    assert bv.decision_period(close) == bv.PURGE_EMBARGO


def test_d1_label_2025_09_20_is_validation_and_2025_09_21_is_embargoed():
    c_0920 = d1_close_utc(d1_open_utc(datetime(2025, 9, 20).date()))
    c_0921 = d1_close_utc(d1_open_utc(datetime(2025, 9, 21).date()))
    assert c_0920 == u(2025, 9, 20, 21)
    assert c_0921 == u(2025, 9, 21, 21)
    assert bv.decision_period(c_0920) == bv.PERIOD_VALIDATION
    assert bv.decision_period(c_0921) == bv.PURGE_EMBARGO


def test_d1_label_2025_09_30_is_embargoed_and_2025_10_01_is_oos():
    c_0930 = d1_close_utc(d1_open_utc(datetime(2025, 9, 30).date()))
    c_1001 = d1_close_utc(d1_open_utc(datetime(2025, 10, 1).date()))
    assert c_0930 == u(2025, 9, 30, 21)
    assert bv.decision_period(c_0930) == bv.PURGE_EMBARGO
    assert c_1001 == u(2025, 10, 1, 21)
    assert bv.decision_period(c_1001) == bv.PERIOD_OOS


# ── D1 DST-transition sessions near the boundaries ───────────────────────────

def test_d1_spring_dst_session_23h_close_classified_oos():
    # Label 2025-10-04 is the 23h session (AEST to AEDT). Close 2025-10-04 20:00 UTC.
    open_ = d1_open_utc(datetime(2025, 10, 4).date())
    close = d1_close_utc(open_)
    assert close - open_ == timedelta(hours=23)
    assert close == u(2025, 10, 4, 20)
    assert bv.decision_period(close) == bv.PERIOD_OOS


def test_d1_autumn_dst_session_25h_close_classified_oos():
    # Label 2026-04-04 is the 25h session (AEDT to AEST). Close 2026-04-04 21:00 UTC.
    open_ = d1_open_utc(datetime(2026, 4, 4).date())
    close = d1_close_utc(open_)
    assert close - open_ == timedelta(hours=25)
    assert close == u(2026, 4, 4, 21)
    assert bv.decision_period(close) == bv.PERIOD_OOS


# ── interval edges ───────────────────────────────────────────────────────────

def test_outside_interval_is_not_assigned():
    assert bv.decision_period(u(2024, 1, 1, 23)) == bv.PURGE_OUTSIDE
    assert bv.decision_period(u(2026, 12, 1, 0)) == bv.PURGE_OUTSIDE
    assert bv.decision_period(u(2026, 11, 30, 23)) == bv.PERIOD_OOS


# ── trade classification: before, at and after the 240h line ─────────────────

def test_decision_one_hour_before_embargo_with_exit_before_b1_is_train():
    assert bv.classify_trade_ts(u(2025, 6, 20, 23), u(2025, 6, 20, 23)) == bv.PURGE_KEEP_TRAIN


def test_decision_at_embargo_start_is_embargoed_regardless_of_exit():
    assert bv.classify_trade_ts(u(2025, 6, 21, 0), u(2025, 6, 21, 4)) == bv.PURGE_EMBARGO


def test_decision_at_b1_is_validation():
    assert bv.classify_trade_ts(u(2025, 7, 1, 0), u(2025, 7, 1, 4)) == bv.PERIOD_VALIDATION


# ── crossing rule ────────────────────────────────────────────────────────────

def test_train_trade_exiting_at_b1_is_crossing_excluded():
    # Exit strictly before the period end counts; exit == B1 does not.
    assert bv.classify_trade_ts(u(2025, 6, 20, 12), u(2025, 7, 1, 0)) == bv.PURGE_CROSSING


def test_train_trade_exiting_one_second_before_b1_counts():
    assert bv.classify_trade_ts(u(2025, 6, 20, 12), u(2025, 6, 30, 23, 59, 59)) == bv.PURGE_KEEP_TRAIN


def test_validation_trade_crossing_b2_is_excluded():
    assert bv.classify_trade_ts(u(2025, 9, 20, 0), u(2025, 10, 1, 4)) == bv.PURGE_CROSSING


def test_oos_trade_exiting_after_interval_end_is_excluded():
    assert bv.classify_trade_ts(u(2026, 11, 30, 20), u(2026, 12, 1, 4)) == bv.PURGE_CROSSING
    assert bv.classify_trade_ts(u(2026, 11, 30, 20), u(2026, 11, 30, 23, 59, 59)) == bv.PURGE_KEEP_TEST


def test_d1_trade_crossing_b1_by_session_close_is_excluded():
    # Label 2025-06-20 decision, exit on the label 2025-07-01 session close (21:00 UTC 06-30).
    # The exit bar closes before B1, so it counts as train.
    decision = d1_close_utc(d1_open_utc(datetime(2025, 6, 20).date()))
    exit_close = d1_close_utc(d1_open_utc(datetime(2025, 7, 1).date()))  # 2025-07-01 21:00 UTC
    assert bv.classify_trade_ts(decision, exit_close) == bv.PURGE_CROSSING


def test_exit_before_decision_raises():
    with pytest.raises(ValueError):
        bv.classify_trade_ts(u(2025, 6, 20, 12), u(2025, 6, 20, 11))


def test_missing_exit_raises():
    with pytest.raises(ValueError):
        bv.classify_trade_ts(u(2025, 6, 20, 12), None)


# ── consistency: bar close helper and elapsed classification ─────────────────

def test_bar_close_time_feeds_the_same_classification():
    d1_open = d1_open_utc(datetime(2025, 6, 30).date())
    assert bv.decision_period(bv.bar_close_time(d1_open, "1day")) == bv.PURGE_EMBARGO
    h1_open = u(2025, 6, 20, 22)
    assert bv.decision_period(bv.bar_close_time(h1_open, "1h")) == bv.PERIOD_TRAIN


def test_bar_count_embargo_is_240_hours_only_for_h1_and_h4():
    # Documents why bar counts cannot stand in for the rule: 240 bars equals 240h on H1,
    # 60 bars equals 240h on H4, but 240 D1 sessions is not 240 hours.
    assert bv.purge_embargo_bars(240) == 240  # H1 bars
    assert timedelta(hours=1) * bv.purge_embargo_bars(240) == timedelta(hours=240)
    assert timedelta(hours=4) * 60 == timedelta(hours=240)
    assert timedelta(days=1) * 240 != timedelta(hours=240)
