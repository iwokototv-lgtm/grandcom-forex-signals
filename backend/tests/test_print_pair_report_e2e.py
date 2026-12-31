"""End-to-end: print_pair_report prints risk blocks with the correct currency for each pair.

Uses real ledger output (lot_spec sizing, one stop-gap trade) and prints the whole report,
not just _print_split. Risk figures are CUMULATIVE, not max drawdown or realised loss.
"""
from datetime import datetime, timedelta

import backtest_production_signal as bp
import backtest_validation as bv


def _trade(pair, cid, sl, exit_price, stop_level, result):
    t = bp.Trade(
        pair=pair, direction="BUY", entry_price=100.0,
        entry_time=datetime(2025, 1, 1) + timedelta(hours=4 * cid),
        sl_price=sl, tp1_price=101.0, tp2_price=102.0, tp3_price=103.0,
        atr_at_entry=1.0, cost_per_unit=0.2, candle_idx=cid, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.1, exit_cost_per_unit=0.1,
        exit_index=cid + 2, gross_pnl=exit_price - 100.0, net_pnl=0.0, result=result,
    )
    t.exit_price = exit_price
    t.exit_is_stop = result == "LOSS_SL"
    t.stop_level = stop_level
    return t


def _pair_result(pair):
    # Trade 0: normal stop at 99.0. Trade 1: gaps through the stop to 97.5.
    trades = [
        _trade(pair, 0, 99.0, 99.0, 99.0, "LOSS_SL"),
        _trade(pair, 1, 99.0, 97.5, 99.0, "LOSS_SL"),
    ]
    pr = bv.simulate_portfolio(
        bp._to_candidates(trades), [100.0] * 12, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=3, max_exposure_pct=200.0, bar_start=0, bar_end=12,
        lot_spec=bp.LOT_SPECS[pair],
    )
    stats = bp._stats_from_ledger(trades, pr, "in-sample", pair)
    res = bp.PairResult(pair=pair, data_source="test", candles_4h=12, split_idx=6)
    res.in_sample = stats
    res.out_sample = bp._stats_from_ledger(trades, pr, "out-of-sample", pair)
    res.random_is = bp._stats_from_ledger(trades, pr, "random-in-sample", pair)
    res.random_oos = bp._stats_from_ledger(trades, pr, "random-out-of-sample", pair)
    res.strategy_mode = "original"
    res.confidence_threshold = 70.0
    return res, pr


def test_print_pair_report_xauusd_shows_usd_risk_block(capsys):
    res, pr = _pair_result("XAUUSD")
    bp.print_pair_report(res)
    out = capsys.readouterr().out
    assert "cumulative, USD \u2014 not max drawdown, not realised loss" in out
    assert "EUR" not in out
    assert "Gap-through-stop exits" in out
    assert "Additional gap loss (beyond stop risk): USD" in out
    assert "PROVISIONAL \u2014 USER-REPORTED MT5 VALUE; UNIT UNCONFIRMED" in out


def test_print_pair_report_xaueur_shows_eur_risk_block(capsys):
    res, pr = _pair_result("XAUEUR")
    bp.print_pair_report(res)
    out = capsys.readouterr().out
    assert "cumulative, EUR \u2014 not max drawdown, not realised loss" in out
    assert "USD" not in out
    assert "Additional gap loss (beyond stop risk): EUR" in out


def test_printed_gap_count_and_value_match_ledger(capsys):
    res, pr = _pair_result("XAUUSD")
    summ = pr.risk_summary()
    bp.print_pair_report(res)
    out = capsys.readouterr().out
    assert summ["gap_stop_exits"] == 1
    assert f"Gap-through-stop exits       : {summ['gap_stop_exits']}" in out
    assert f"{summ['gap_loss']:>12,.2f}" in out
    assert f"{summ['price_risk']:>12,.2f}" in out
