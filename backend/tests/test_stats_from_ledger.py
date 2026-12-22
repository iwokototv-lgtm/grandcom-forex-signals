"""Reported split statistics must come only from the portfolio ledger."""
from datetime import datetime, timedelta

import backtest_production_signal as bp
import backtest_validation as bv


def _trade(cid, entry_px, sl, gross_per_unit, result, exit_idx):
    return bp.Trade(
        pair="XAUUSD", direction="BUY", entry_price=entry_px,
        entry_time=datetime(2025, 1, 1) + timedelta(hours=4 * cid),
        sl_price=sl, tp1_price=entry_px + 1, tp2_price=entry_px + 2, tp3_price=entry_px + 3,
        atr_at_entry=1.0, cost_per_unit=0.2, candle_idx=cid, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.1, exit_cost_per_unit=0.1,
        exit_index=exit_idx, gross_pnl=gross_per_unit, net_pnl=gross_per_unit - 0.2,
        result=result,
    )


def test_stats_match_ledger_exactly():
    # Two trades, one bar apart, same instrument. Cap of 1 forces a CAPACITY rejection.
    trades = [
        _trade(0, 100.0, 99.0, 2.0, "WIN_TP1", 3),
        _trade(1, 100.0, 99.0, -1.0, "LOSS_SL", 4),
    ]
    closes = [100.0] * 10
    cands = bp._to_candidates(trades)
    pr = bv.simulate_portfolio(
        cands, closes, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=1, max_exposure_pct=200.0, bar_start=0, bar_end=10, legacy_continuous=True,
    )
    s = bp._stats_from_ledger(trades, pr, "in-sample")

    # Headline numbers are the ledger's own numbers, not a recomputation.
    assert s.start_balance == pr.start_balance == 10_000.0
    assert s.final_balance == pr.final_balance
    assert s.return_pct == pr.net_return_pct
    assert s.max_drawdown_pct == pr.max_drawdown_pct
    assert s.equity_curve == pr.equity_curve

    # Trade counts: accepted plus rejected equals every candidate offered.
    assert s.accepted_trades == len(pr.accepted)
    assert s.rejected_trades == sum(pr.rejections.values())
    assert s.accepted_trades + s.rejected_trades == len(trades)
    assert s.total_trades == s.accepted_trades

    # Gross and net are separate: net = gross - (entry + exit costs).
    assert s.gross_pnl == pr.gross_usd
    assert abs(s.total_costs - (pr.entry_cost_usd + pr.exit_cost_usd)) < 1e-9
    assert abs(s.net_pnl - (s.gross_pnl - s.total_costs)) < 1e-9


def test_rejected_trades_do_not_count_toward_wins_or_losses():
    trades = [
        _trade(0, 100.0, 99.0, 2.0, "WIN_TP1", 3),
        _trade(1, 100.0, 99.0, 5.0, "WIN_TP1", 4),  # overlaps, rejected at cap 1
    ]
    closes = [100.0] * 10
    pr = bv.simulate_portfolio(
        bp._to_candidates(trades), closes, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=1, max_exposure_pct=200.0, bar_start=0, bar_end=10, legacy_continuous=True,
    )
    s = bp._stats_from_ledger(trades, pr, "x")
    assert s.rejections.get("CAPACITY", 0) == 1
    assert s.wins == 1
    assert s.total_trades == 1
