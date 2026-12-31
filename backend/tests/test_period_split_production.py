"""
Task 60: three-period timestamp split (train / validation / OOS) tests.

Boundaries (UTC): B1 = 2025-07-01 00:00, B2 = 2025-10-01 00:00, interval end 2026-12-01 (exclusive).
Embargo: decision close in [B-240h, B) for B1 and B2 is never simulated (240h = 10 days).
A trade is classified by its decision close (scheduled) and its final-fill bar close instant.
Crossing: final exit close >= period end is PURGE_CROSSING (not truncated, not reassigned).

Production wiring (backtest_production_signal._run_walkforward) is exercised by the module
import and by these shared helpers; the open-trade blocking loop itself is not unit tested.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

import backtest_validation as bv
from d1_session import d1_close_utc, d1_open_utc

UTC = timezone.utc


def u(*a):
    return datetime(*a, tzinfo=UTC)


B1 = u(2025, 7, 1)
B2 = u(2025, 10, 1)
H = timedelta(hours=1)
H4 = timedelta(hours=4)


# ── period_index_windows (bar windows by OPEN instant) ───────────────────────

def _h4_opens(start, end):
    out, t = [], start
    while t < end:
        out.append(t)
        t += H4
    return out


def test_windows_are_contiguous_and_cover_all_bars():
    opens = _h4_opens(u(2025, 6, 1), u(2025, 11, 1))
    w = bv.period_index_windows(opens, warmup_index=0)
    tr, va, oos = w[bv.PERIOD_TRAIN], w[bv.PERIOD_VALIDATION], w[bv.PERIOD_OOS]
    assert tr[1] == va[0] and va[1] == oos[0]
    assert oos[1] == len(opens)
    assert opens[va[0]] >= B1 and opens[va[0] - 1] < B1
    assert opens[oos[0]] >= B2 and opens[oos[0] - 1] < B2


def test_warmup_trims_start_of_train_only():
    opens = _h4_opens(u(2025, 6, 1), u(2025, 11, 1))
    w = bv.period_index_windows(opens, warmup_index=100)
    assert w[bv.PERIOD_TRAIN][0] == 100
    assert w[bv.PERIOD_VALIDATION][0] == w[bv.PERIOD_TRAIN][1]


def test_warmup_longer_than_train_gives_empty_train():
    opens = _h4_opens(B1 - 2 * H4, u(2025, 11, 1))  # only two bars before B1
    w = bv.period_index_windows(opens, warmup_index=100)
    tr = w[bv.PERIOD_TRAIN]
    assert tr[0] == tr[1] == 2


def test_h1_bars_split_on_open_instant():
    opens = [B1 - H, B1, B1 + H]
    w = bv.period_index_windows(opens, warmup_index=0)
    assert w[bv.PERIOD_TRAIN] == (0, 1)
    assert w[bv.PERIOD_VALIDATION] == (1, 3)


# ── period_sample_status floors (spec 14), per period ────────────────────────

def test_oos_below_30_is_insufficient():
    assert bv.period_sample_status(bv.PERIOD_OOS, 29, 500, 100) == bv.SAMPLE_STATUS_INSUFFICIENT


def test_oos_at_30_with_interval_100_is_ok():
    assert bv.period_sample_status(bv.PERIOD_OOS, 30, 100, 100) == bv.SAMPLE_STATUS_OK


def test_interval_below_100_is_insufficient_for_every_period():
    for p in (bv.PERIOD_TRAIN, bv.PERIOD_VALIDATION, bv.PERIOD_OOS):
        assert bv.period_sample_status(p, 50, 99, 100) == bv.SAMPLE_STATUS_INSUFFICIENT


def test_zero_bars_is_insufficient():
    assert bv.period_sample_status(bv.PERIOD_TRAIN, 200, 300, 0) == bv.SAMPLE_STATUS_INSUFFICIENT


def test_train_has_no_per_period_trade_floor():
    assert bv.period_sample_status(bv.PERIOD_TRAIN, 0, 100, 50) == bv.SAMPLE_STATUS_OK


# ── decision_period: embargo edges and period membership ─────────────────────

@pytest.mark.parametrize("close,expected", [
    (B1 - timedelta(hours=240), bv.PURGE_EMBARGO),                       # embargo start inclusive
    (B1 - timedelta(hours=240) - timedelta(seconds=1), bv.PERIOD_TRAIN), # one second earlier: train
    (B1 - timedelta(seconds=1), bv.PURGE_EMBARGO),
    (B1, bv.PERIOD_VALIDATION),                                          # boundary close is validation
    (B2 - timedelta(hours=240), bv.PURGE_EMBARGO),
    (B2 - timedelta(hours=240) - timedelta(seconds=1), bv.PERIOD_VALIDATION),
    (B2 - timedelta(seconds=1), bv.PURGE_EMBARGO),
    (B2, bv.PERIOD_OOS),
    (u(2024, 1, 1), bv.PURGE_OUTSIDE),
    (u(2026, 12, 1), bv.PURGE_OUTSIDE),
])
def test_decision_period_edges(close, expected):
    assert bv.decision_period(close) == expected


# ── classify_trade_ts: H1, H4, D1 final-fill close instants ──────────────────

def test_h4_final_fill_bar_closing_exactly_at_b1_crosses():
    # decision in train; final-fill H4 bar opens B1-4h so its close is B1 -> crossing
    decision = B1 - timedelta(days=30)
    exit_close = (B1 - H4) + H4
    assert bv.classify_trade_ts(decision, exit_close) == bv.PURGE_CROSSING


def test_h4_final_fill_bar_closing_before_b1_is_kept_train():
    decision = B1 - timedelta(days=30)
    exit_close = (B1 - 2 * H4) + H4
    assert bv.classify_trade_ts(decision, exit_close) == bv.PURGE_KEEP_TRAIN


def test_h1_final_fill_crossing_b2_from_validation():
    decision = B2 - timedelta(days=20)
    exit_close = (B2 - H) + H  # H1 bar opening B2-1h closes at B2
    assert bv.classify_trade_ts(decision, exit_close) == bv.PURGE_CROSSING


def test_validation_trade_fully_inside_is_validation():
    decision = B1 + timedelta(days=5)
    assert bv.classify_trade_ts(decision, decision + H4) == bv.PERIOD_VALIDATION


def test_oos_trade_fully_inside_is_keep_test():
    decision = B2 + timedelta(days=5)
    assert bv.classify_trade_ts(decision, decision + H4) == bv.PURGE_KEEP_TEST


def test_oos_exit_at_interval_end_is_crossing():
    end = bv.INTERVAL_END_UTC
    decision = end - timedelta(days=2)
    assert bv.classify_trade_ts(decision, end) == bv.PURGE_CROSSING


def test_embargoed_decision_is_never_classified_as_kept():
    decision = B1 - timedelta(hours=10)  # inside 240h embargo before B1
    assert bv.classify_trade_ts(decision, decision + H4) == bv.PURGE_EMBARGO


def test_exit_before_decision_raises():
    with pytest.raises(ValueError):
        bv.classify_trade_ts(B2 + H, B2)


def test_missing_exit_raises_not_silently_kept():
    with pytest.raises(ValueError):
        bv.classify_trade_ts(B2 + H, None)


# ── D1 Sydney session close and DST ──────────────────────────────────────────

def test_d1_label_2025_06_30_closes_21_utc_on_06_30():
    # AEST (UTC+10) in winter: session 2025-06-30 07:00 AEST = 2025-06-29 21:00 UTC open,
    # close 2025-07-01 07:00 AEST = 2025-06-30 21:00 UTC.
    assert d1_close_utc(d1_open_utc(date(2025, 6, 30))) == u(2025, 6, 30, 21)


def test_d1_session_open_is_07_sydney_across_dst_start():
    # AEDT (UTC+11) from 2025-10-05: session open 07:00 AEDT = 2025-10-04 20:00 UTC.
    assert d1_open_utc(date(2025, 10, 5)) == u(2025, 10, 4, 20)
    # Day before DST start, AEST: 07:00 AEST = 2025-10-02 21:00 UTC.
    assert d1_open_utc(date(2025, 10, 3)) == u(2025, 10, 2, 21)


def test_d1_close_near_b2_falls_in_embargo():
    close = d1_close_utc(d1_open_utc(date(2025, 9, 30)))
    # AEST: close 2025-10-01 07:00 AEST = 2025-09-30 21:00 UTC, inside [B2-240h, B2)
    assert close == u(2025, 9, 30, 21)
    assert bv.decision_period(close) == bv.PURGE_EMBARGO


def test_d1_close_just_before_b2_embargo_is_validation():
    close = d1_close_utc(d1_open_utc(date(2025, 9, 20)))
    # AEST: close 2025-09-21 07:00 AEST = 2025-09-20 21:00 UTC, before embargo start 2025-09-21 00:00
    assert close == u(2025, 9, 20, 21)
    assert bv.classify_trade_ts(close, close + H4) == bv.PERIOD_VALIDATION


def test_d1_trade_closing_at_or_after_b2_crosses():
    # Label 2025-10-01 (AEST): close 2025-10-02 07:00 AEST = 2025-10-01 21:00 UTC, after B2.
    close = d1_close_utc(d1_open_utc(date(2025, 10, 1)))
    assert close >= B2
    assert bv.classify_trade_ts(B2 - timedelta(days=20), close) == bv.PURGE_CROSSING


def test_d1_close_uses_aedt_after_dst_start():
    # Label 2025-10-06 (AEDT): open 2025-10-05 20:00 UTC, close 2025-10-06 20:00 UTC
    close = d1_close_utc(d1_open_utc(date(2025, 10, 6)))
    assert close == u(2025, 10, 6, 20)


# ── consistency: one routing rule for production and validation ──────────────

def test_production_routing_matches_helper_over_sweep():
    # Production routes on classify_trade_ts(decision_close, exit_close) and skips on
    # decision_period. The two must agree on embargo and outside decisions.
    t = B1 - timedelta(days=12)
    while t < B2 + timedelta(days=2):
        p = bv.decision_period(t)
        c = bv.classify_trade_ts(t, t + H4)
        if p in (bv.PURGE_EMBARGO, bv.PURGE_OUTSIDE):
            assert c == p
        else:
            assert c != bv.PURGE_EMBARGO and c != bv.PURGE_OUTSIDE
        t += H
