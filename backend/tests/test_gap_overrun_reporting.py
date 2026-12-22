"""Gap-overrun reporting. Reporting only: must not change cash, costs or execution.

Gap overrun = adverse distance from the stop level to the raw fill, per unit, times units.
It is separate from stop-distance risk (price_risk) and from transaction costs (cost_risk).
"""
from datetime import datetime, timedelta

import backtest_production_signal as bp
import backtest_validation as bv


def _trade(exit_price, stop_level, exit_is_stop=True, direction="BUY", pair="XAUUSD"):
    t = bp.Trade(
        pair=pair, direction=direction, entry_price=100.0,
        entry_time=datetime(2025, 1, 1),
        sl_price=99.0, tp1_price=101.0, tp2_price=102.0, tp3_price=103.0,
        atr_at_entry=1.0, cost_per_unit=0.2, candle_idx=0, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.1, exit_cost_per_unit=0.1,
        exit_index=3, gross_pnl=-1.0, net_pnl=-1.2, result="LOSS_SL",
    )
    t.exit_price = exit_price
    t.exit_is_stop = exit_is_stop
    t.stop_level = stop_level
    return t


def test_gap_through_stop_gives_overrun_per_unit():
    # BUY stop 99.0, gap fill at 97.5 -> 1.5 per unit beyond the stop.
    assert bp._gap_overrun_per_unit(_trade(97.5, 99.0)) == 1.5


def test_stop_fill_at_stop_level_has_zero_overrun():
    assert bp._gap_overrun_per_unit(_trade(99.0, 99.0)) == 0.0


def test_break_even_or_non_stop_exit_has_zero_overrun():
    assert bp._gap_overrun_per_unit(_trade(100.0, 100.0, exit_is_stop=True)) == 0.0
    assert bp._gap_overrun_per_unit(_trade(97.5, 99.0, exit_is_stop=False)) == 0.0


def test_sell_gap_overrun_is_adverse_upwards():
    # SELL stop 101.0, gap fill at 102.5 -> 1.5 per unit beyond the stop.
    assert bp._gap_overrun_per_unit(_trade(102.5, 101.0, direction="SELL")) == 1.5


def test_gap_loss_is_reported_separately_and_not_in_cash():
    # One trade gapped through the stop; the other is a normal stop fill.
    gapped = _trade(97.5, 99.0)
    normal = _trade(99.0, 99.0)
    trades = []
    for i, t in enumerate([gapped, normal]):
        t.candle_idx = i
        t.entry_time = datetime(2025, 1, 1) + timedelta(hours=4 * i)
        trades.append(t)
    cands = bp._to_candidates(trades)
    closes = [100.0] * 10
    base = dict(start_balance=10_000.0, risk_pct=1.0, max_concurrent=3,
                max_exposure_pct=200.0, bar_start=0, bar_end=10)
    pr = bv.simulate_portfolio(cands, closes, lot_spec=bp.LOT_SPECS["XAUUSD"], **base)
    summ = pr.risk_summary()

    assert summ["gap_stop_exits"] == 1
    # Gap loss = units(gapped) * 1.5. Units = lots * 100.
    gapped_booked = next(b for b in pr.accepted if b.gap_stop_exit)
    assert abs(gapped_booked.gap_loss_usd - gapped_booked.units * 1.5) < 1e-9
    assert abs(summ["gap_loss"] - gapped_booked.units * 1.5) < 1e-9

    # Gap loss is NOT part of price_risk or cost_risk.
    assert summ["price_risk"] == sum(b.price_risk for b in pr.accepted)
    assert summ["cost_risk"] == sum(b.cost_risk for b in pr.accepted)

    # Cash path unchanged: gross is the raw gross (no extra gap debit).
    assert abs(pr.gross_usd - sum(b.gross_usd for b in pr.accepted)) < 1e-9


def test_gap_loss_is_zero_when_no_gap():
    t = _trade(99.0, 99.0)
    trades = [t]
    pr = bv.simulate_portfolio(bp._to_candidates(trades), [100.0] * 10,
                               start_balance=10_000.0, risk_pct=1.0, max_concurrent=3,
                               max_exposure_pct=200.0, bar_start=0, bar_end=10,
                               lot_spec=bp.LOT_SPECS["XAUUSD"])
    s = pr.risk_summary()
    assert s["gap_stop_exits"] == 0
    assert s["gap_loss"] == 0.0


def test_printed_gap_block_uses_pair_currency(capsys):
    t = _trade(97.5, 99.0, pair="XAUEUR")
    pr = bv.simulate_portfolio(bp._to_candidates([t]), [100.0] * 10,
                               start_balance=10_000.0, risk_pct=1.0, max_concurrent=3,
                               max_exposure_pct=200.0, bar_start=0, bar_end=10,
                               lot_spec=bp.LOT_SPECS["XAUEUR"])
    s = bp._stats_from_ledger([t], pr, "in-sample", "XAUEUR")
    bp._print_split(s, "In-Sample", "EUR")
    out = capsys.readouterr().out
    assert "Gap-through-stop exits" in out
    assert "Additional gap loss (beyond stop risk): EUR" in out
    assert "USD" not in out
