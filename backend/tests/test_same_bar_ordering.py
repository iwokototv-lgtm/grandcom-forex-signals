"""Same-bar event ordering policy (regression pins).

Policy (current, deliberately kept): on bar i, ENTRIES are processed first (capacity,
size, exposure are checked against positions still open from earlier bars), THEN exits
realise at the bar close. So a position that exits on bar i still occupies its slot when
a new signal enters on bar i. This is conservative: it can reject a trade that a
exits-first ordering would have accepted. It cannot look ahead, because the exit bar's
outcome is not used to decide the entry.
"""
from datetime import datetime, timedelta

import backtest_production_signal as bp
import backtest_validation as bv


def _t(cid, entry_px, sl, exit_idx):
    return bp.Trade(
        pair="XAUUSD", direction="BUY", entry_price=entry_px,
        entry_time=datetime(2025, 1, 1) + timedelta(hours=4 * cid),
        sl_price=sl, tp1_price=entry_px + 1, tp2_price=entry_px + 2, tp3_price=entry_px + 3,
        atr_at_entry=1.0, cost_per_unit=0.2, candle_idx=cid, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.0, exit_cost_per_unit=0.0,
        exit_index=exit_idx, gross_pnl=1.0, net_pnl=1.0, result="WIN_TP1",
    )


def _run(cands, max_concurrent):
    return bv.simulate_portfolio(
        cands, [100.0] * 12, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=max_concurrent, max_exposure_pct=200.0,
        bar_start=0, bar_end=12, lot_spec=bp.LOT_SPECS["XAUUSD"],
    )


def test_exit_bar_position_still_blocks_same_bar_entry():
    # A: entry bar 1, exit bar 3.  B: entry bar 3 (same bar as A's exit).
    # max_concurrent=1: under the chosen policy B is rejected CAPACITY.
    a = _t(0, 100.0, 99.0, exit_idx=3)   # entry index 1
    b = _t(2, 100.0, 99.0, exit_idx=5)   # entry index 3
    pr = _run(bp._to_candidates([a, b]), max_concurrent=1)
    assert pr.rejections.get("CAPACITY", 0) == 1
    assert [x.cid for x in pr.accepted] == [0]


def test_entry_after_exit_bar_is_accepted():
    # B enters the bar AFTER A exits, so the slot is free.
    a = _t(0, 100.0, 99.0, exit_idx=3)   # entry index 1
    b = _t(3, 100.0, 99.0, exit_idx=6)   # entry index 4
    pr = _run(bp._to_candidates([a, b]), max_concurrent=1)
    assert pr.rejections.get("CAPACITY", 0) == 0
    assert sorted(x.cid for x in pr.accepted) == [0, 3]


def test_policy_does_not_use_exit_outcome_to_decide_entry():
    # The entry decision for B must be identical whatever A's outcome is.
    # Only capacity is checked, and the flag is the slot count, not A's P&L.
    a_win = _t(0, 100.0, 99.0, exit_idx=3)
    a_loss = _t(0, 100.0, 99.0, exit_idx=3)
    a_loss.gross_pnl = -5.0
    a_loss.result = "LOSS_SL"
    b = _t(2, 100.0, 99.0, exit_idx=5)
    pr_win = _run(bp._to_candidates([a_win, b]), max_concurrent=1)
    pr_loss = _run(bp._to_candidates([a_loss, b]), max_concurrent=1)
    assert pr_win.rejections == pr_loss.rejections
    assert [x.cid for x in pr_win.accepted] == [x.cid for x in pr_loss.accepted]
