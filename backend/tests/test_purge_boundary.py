"""Boundary tests for the exit-bar purge (backtest_validation.classify_trade).

Convention under test (see classify_trade docstring):
  decision bar d = candle_idx; entry at open of d+1; trade occupies d+1 .. exit (inclusive).
  Split S = 1000, embargo E = 60.
  Train kept only if d < S and exit < S - E (= 940): exit 939 kept, 940 and 941 dropped.
"""
import pytest

import backtest_validation as bv

S = 1000
E = 60


def test_exit_one_bar_before_train_cutoff_is_kept_as_train():
    # exit 939 < S-E = 940: fully closed before the embargo starts
    assert bv.classify_trade(938, 939, S, E) == bv.PURGE_KEEP_TRAIN


def test_exit_exactly_on_train_cutoff_is_boundary_open():
    # exit 940 == S-E: still open at the embargo line, so dropped (not train)
    assert bv.classify_trade(900, 940, S, E) == bv.PURGE_BOUNDARY_OPEN


def test_exit_one_bar_after_train_cutoff_is_boundary_open():
    assert bv.classify_trade(900, 941, S, E) == bv.PURGE_BOUNDARY_OPEN


def test_decision_one_bar_before_split_exiting_at_split_is_boundary_open():
    # d = S-1, entry at S, exit at S: straddles the split
    assert bv.classify_trade(S - 1, S, S, E) == bv.PURGE_BOUNDARY_OPEN


def test_decision_exactly_on_split_is_embargo():
    assert bv.classify_trade(S, S + 10, S, E) == bv.PURGE_EMBARGO


def test_decision_last_embargo_bar_is_embargo():
    assert bv.classify_trade(S + E - 1, S + E + 5, S, E) == bv.PURGE_EMBARGO


def test_decision_exactly_at_test_start_is_test():
    assert bv.classify_trade(S + E, S + E + 1, S, E) == bv.PURGE_KEEP_TEST


def test_test_trade_exiting_one_bar_before_window_end_is_kept():
    assert bv.classify_trade(1060, 1199, S, E, window_end=1200) == bv.PURGE_KEEP_TEST


def test_test_trade_exiting_exactly_at_window_end_is_exit_beyond_window():
    # exit 1200 is not inside [.., 1200): cannot settle in the window
    assert bv.classify_trade(1060, 1200, S, E, window_end=1200) == bv.PURGE_EXIT_BEYOND_WINDOW


def test_exit_beyond_window_is_not_test_and_not_train():
    reason = bv.classify_trade(1100, 1500, S, E, window_end=1200)
    assert reason == bv.PURGE_EXIT_BEYOND_WINDOW
    assert reason not in (bv.PURGE_KEEP_TEST, bv.PURGE_KEEP_TRAIN)


def test_missing_exit_raises_instead_of_guessing():
    with pytest.raises(ValueError):
        bv.classify_trade(500, None, S, E)


def test_exit_before_entry_raises():
    with pytest.raises(ValueError):
        bv.classify_trade(500, 500, S, E)  # entry bar is 501


def test_every_decision_gets_exactly_one_reason():
    # sweep decisions and exits around the boundary; each must map to one known reason
    for d in range(S - 80, S + E + 5):
        for x in range(d + 1, S + E + 80):
            r = bv.classify_trade(d, x, S, E)
            assert r in bv.PURGE_REASONS


def test_simulate_checked_raises_on_missing_candidate(monkeypatch):
    cands = [bv.Candidate(cid=1, entry_index=5, exit_index=8, side="BUY",
                          entry_raw=100.0, stop=99.0, gross_per_unit=1.0,
                          entry_cost=0.0, exit_cost=0.0)]
    closes = [100.0] * 20
    real = bv.simulate_portfolio

    def dropping(*a, **k):
        pr = real(*a, **k)
        pr.accepted = []
        pr.rejections = {}
        return pr

    monkeypatch.setattr(bv, "simulate_portfolio", dropping)
    with pytest.raises(RuntimeError):
        bv.simulate_checked(cands, closes, 0, 20, start_balance=1000.0, risk_pct=1.0,
        max_concurrent=3, max_exposure_pct=200.0, legacy_continuous=True)
