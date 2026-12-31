"""Tests for backtest_validation.py (research harness rules)."""

from datetime import datetime, timezone

import pytest

import backtest_validation as bv


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


# 1. Gate 2 boundaries -------------------------------------------------------

def test_gate2_rejects_just_below_60(monkeypatch):
    monkeypatch.delenv("MIN_CONFIDENCE", raising=False)
    assert bv.gate2_accepts("BUY", 59.9) is False


def test_gate2_accepts_exactly_60(monkeypatch):
    monkeypatch.delenv("MIN_CONFIDENCE", raising=False)
    assert bv.gate2_accepts("SELL", 60.0) is True


def test_gate2_neutral_always_rejected(monkeypatch):
    monkeypatch.delenv("MIN_CONFIDENCE", raising=False)
    assert bv.gate2_accepts("NEUTRAL", 99.0) is False


def test_gate2_reads_env(monkeypatch):
    monkeypatch.setenv("MIN_CONFIDENCE", "70")
    assert bv.gate2_accepts("BUY", 69.9) is False
    assert bv.gate2_accepts("BUY", 70.0) is True


def test_gate1_is_label_only_not_decision(monkeypatch):
    monkeypatch.delenv("MIN_CONFIDENCE", raising=False)
    # 65 is below gate 1 (75) but still accepted by gate 2 (60).
    assert bv.gate1_quality_label(65.0) == "below"
    assert bv.gate2_accepts("BUY", 65.0) is True


def test_gate1_boundary_label(monkeypatch):
    assert bv.gate1_quality_label(75.0) == "meets"
    assert bv.gate1_quality_label(74.9) == "below"


# 2. Lookahead: close-time masking, H1 and H4 boundaries --------------------

def test_h4_bar_opened_before_decision_but_not_closed_is_excluded():
    # decision at 08:00 UTC. 04:00 4H bar closes at 08:00 -> usable.
    # 08:00 4H bar is still forming at 08:00 -> not usable.
    opens = [utc(2026, 12, 14, 0), utc(2026, 12, 14, 4), utc(2026, 12, 14, 8)]
    assert bv.closed_bar_count(opens, "4h", utc(2026, 12, 14, 8)) == 2


def test_h4_one_minute_before_close_excludes_last_bar():
    opens = [utc(2026, 12, 14, 0), utc(2026, 12, 14, 4)]
    # 07:59 — the 04:00 bar closes at 08:00, so it is NOT closed yet.
    assert bv.closed_bar_count(opens, "4h", utc(2026, 12, 14, 7, 59)) == 1


def test_h1_boundary_uses_close_not_open():
    # H1 bar opened 09:00 closes 10:00. At 09:59 it must be excluded;
    # the open-time mask (open <= 09:59) would wrongly include it.
    opens = [utc(2026, 12, 14, 8), utc(2026, 12, 14, 9)]
    assert bv.closed_bar_count(opens, "1h", utc(2026, 12, 14, 9, 59)) == 1
    assert bv.closed_bar_count(opens, "1h", utc(2026, 12, 14, 10)) == 2


def test_decision_time_for_4h_is_bar_close():
    assert bv.decision_time_for_4h(utc(2026, 12, 14, 4)) == utc(2026, 12, 14, 8)


# 3. Execution -----------------------------------------------------------------

def test_entry_costs_are_adverse_both_sides():
    c = bv.CostModel(spread=0.30, commission=0.10, slippage=0.10)
    # half spread 0.15 + slippage 0.10 = 0.25 adverse on entry
    assert c.entry_price("BUY", 100.0) == pytest.approx(100.25)
    assert c.entry_price("SELL", 100.0) == pytest.approx(99.75)


def test_exit_costs_are_adverse_both_sides():
    c = bv.CostModel(spread=0.30, commission=0.10, slippage=0.10)
    assert c.exit_price("BUY", 100.0) == pytest.approx(99.75)
    assert c.exit_price("SELL", 100.0) == pytest.approx(100.25)


def test_round_trip_cost_counts_spread_slippage_and_commission():
    c = bv.CostModel(spread=0.30, commission=0.10, slippage=0.10)
    assert c.round_trip_cost() == pytest.approx(0.30 + 0.20 + 0.20)


def test_per_side_equals_fill_adjustment_plus_commission():
    # Fill helpers exclude commission; per_side (what the ledger charges) includes it.
    c = bv.CostModel(spread=0.30, commission=0.10, slippage=0.10)
    entry_adj = c.entry_price("BUY", 100.0) - 100.0
    exit_adj = 100.0 - c.exit_price("BUY", 100.0)
    entry_cost, exit_cost = c.per_side()
    assert entry_adj == pytest.approx(0.25)
    assert exit_adj == pytest.approx(0.25)
    assert entry_cost == pytest.approx(entry_adj + c.commission)
    assert exit_cost == pytest.approx(exit_adj + c.commission)


def test_round_trip_is_two_per_side_costs():
    c = bv.CostModel(spread=0.35, commission=0.10, slippage=0.12)  # XAUEUR values
    e, x = c.per_side()
    assert c.round_trip_cost() == pytest.approx(e + x)


def test_buy_stop_gap_fills_at_open_not_stop():
    # Long stop at 100; bar opens at 97 (gapped through). Fill is 97, worse than stop.
    assert bv.stop_fill_price("BUY", 100.0, 97.0, 96.5, 98.0) == 97.0


def test_buy_stop_no_gap_fills_at_stop():
    assert bv.stop_fill_price("BUY", 100.0, 101.0, 99.5, 101.5) == 100.0


def test_sell_stop_gap_fills_at_open_when_opened_above_stop():
    assert bv.stop_fill_price("SELL", 100.0, 103.0, 102.0, 103.5) == 103.0


def test_stop_before_target_when_both_touched():
    # Bar touches both stop (low 99) and target (high 106) for a BUY at stop 99 / target 105.
    assert bv.target_hit_first("BUY", 99.0, 105.0, 100.0, 98.0, 106.0) == "stop"


def test_target_only_when_stop_not_touched():
    assert bv.target_hit_first("BUY", 99.0, 105.0, 100.0, 100.0, 106.0) == "target"


def test_no_exit_when_neither_touched():
    assert bv.target_hit_first("SELL", 105.0, 95.0, 100.0, 96.0, 104.0) is None


# 4. Portfolio -----------------------------------------------------------------

def test_capacity_cap_rejects_overlap_and_counts():
    cands = [
        bv.OpenPosition(entry_index=10, exit_index=20, side="BUY"),
        bv.OpenPosition(entry_index=12, exit_index=18, side="SELL"),  # overlaps #1
        bv.OpenPosition(entry_index=14, exit_index=30, side="BUY"),   # overlaps #1, #2
    ]
    admitted, rej = bv.admit_with_cap(cands, max_concurrent=2)
    assert [a.entry_index for a in admitted] == [10, 12]
    assert rej.capacity == 1
    assert rej.counts["CAPACITY"] == 1


def test_cap_frees_after_exit():
    cands = [
        bv.OpenPosition(10, 12, "BUY"),
        bv.OpenPosition(13, 20, "SELL"),  # starts after #1 exits
    ]
    admitted, rej = bv.admit_with_cap(cands, max_concurrent=1)
    assert len(admitted) == 2 and rej.capacity == 0


def test_cap_must_be_positive():
    with pytest.raises(ValueError):
        bv.admit_with_cap([], max_concurrent=0)


# 5. Out-of-sample -----------------------------------------------------------

def test_purge_equals_max_trade_bars():
    assert bv.purge_embargo_bars(60) == 60


def test_split_drops_trades_straddling_boundary_and_embargo():
    # split at 100, embargo 10. Trade (90,105) straddles -> not train.
    # Trade (105,110) inside embargo -> not test.
    train, test = bv.split_keep_mask([10, 90, 105, 130], [20, 105, 110, 140], 100, 10)
    assert train == [True, False, False, False]
    assert test == [False, False, False, True]


# Regression: split_keep_mask previously used entry bounds that disagreed with
# classify_trade by one bar. Split S=100, embargo E=10 (decision = entry - 1).

def test_split_entry_at_split_index_is_boundary_open_when_exit_inside_embargo():
    # entry 100 -> decision 99 < 100, but exit 100 is not < 90 -> boundary_open, dropped.
    train, test = bv.split_keep_mask([100], [100], 100, 10)
    assert train == [False] and test == [False]


def test_split_last_entry_closed_before_embargo_is_train():
    # entry 85 -> decision 84 < 100; exit 88 < 90 -> train (entry is before S, not at S).
    train, _ = bv.split_keep_mask([85], [88], 100, 10)
    assert train == [True]


def test_split_entry_one_after_split_is_not_train():
    # entry 101 -> decision 100, not < 100 -> not train.
    train, _ = bv.split_keep_mask([101], [102], 100, 10)
    assert train == [False]


def test_split_entry_at_embargo_end_is_embargoed_not_test():
    # entry 110 -> decision 109 < 110 -> embargo, dropped.
    _, test = bv.split_keep_mask([110], [115], 100, 10)
    assert test == [False]


def test_split_entry_one_after_embargo_end_is_test():
    # entry 111 -> decision 110 >= 110 -> test.
    _, test = bv.split_keep_mask([111], [115], 100, 10)
    assert test == [True]


def test_split_mask_agrees_with_classify_trade_everywhere():
    # Exhaustive small grid: the mask must equal classify_trade for every case.
    S, E = 20, 5
    for entry in range(1, 60):
        for exit_ in range(entry, entry + 12):
            reason = bv.classify_trade(entry - 1, exit_, S, E)
            train, test = bv.split_keep_mask([entry], [exit_], S, E)
            assert train[0] == (reason == bv.PURGE_KEEP_TRAIN), (entry, exit_)
            assert test[0] == (reason == bv.PURGE_KEEP_TEST), (entry, exit_)


def test_rolling_windows_cover_range_contiguously():
    w = bv.rolling_windows(100, 4)
    assert w == [(0, 25), (25, 50), (50, 75), (75, 100)]


def test_pre_registered_rule_pass_and_fail_thresholds():
    ws = [bv.WindowResult(i, i + 1, 12, True, True) for i in range(6)]
    assert bv.evaluate_pre_registered_rule(ws)["verdict"] == "PASS"
    # 3 of 6 profitable = 50% < 60% -> FAIL
    ws2 = [bv.WindowResult(i, i + 1, 12, i < 3, True) for i in range(6)]
    assert bv.evaluate_pre_registered_rule(ws2)["verdict"] == "FAIL"


def test_windows_below_min_trades_are_not_counted():
    ws = [bv.WindowResult(i, i + 1, 9, True, True) for i in range(10)]  # all <10 trades
    r = bv.evaluate_pre_registered_rule(ws)
    assert r["counted"] == 0 and r["verdict"] == "NOT_EVALUABLE"


def test_fewer_than_six_counted_windows_not_evaluable():
    ws = [bv.WindowResult(i, i + 1, 12, True, True) for i in range(5)]
    assert bv.evaluate_pre_registered_rule(ws)["verdict"] == "NOT_EVALUABLE"


# 6. Attribution ---------------------------------------------------------------

def test_neutral_a_admit_tagged_explicitly():
    tags = bv.reason_tags("NEUTRAL", "BUY", "BUY", "BUY")
    assert bv.TAG_NEUTRAL_A_ADMIT in tags


def test_engine_a_confirmed_not_tagged_as_admit():
    tags = bv.reason_tags("BUY", "BUY", "BUY", "BUY")
    assert tags == [bv.TAG_ENGINE_A_CONFIRMED]


def test_opposite_a_is_other():
    assert bv.reason_tags("SELL", "BUY", "BUY", "BUY") == [bv.TAG_OTHER]
