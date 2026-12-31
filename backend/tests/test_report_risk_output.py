"""Printed pair report and JSON must show risk figures with correct currency labels.

Risk figures are CUMULATIVE over accepted trades: not max drawdown, not realised loss.
PROVISIONAL: contract_size 100 is a USER-REPORTED MT5 value; unit UNCONFIRMED.
"""
from datetime import datetime, timedelta

import backtest_production_signal as bp
import backtest_validation as bv


def _trade(pair, cid, entry_px, sl, gross_per_unit, result, exit_idx):
    return bp.Trade(
        pair=pair, direction="BUY", entry_price=entry_px,
        entry_time=datetime(2025, 1, 1) + timedelta(hours=4 * cid),
        sl_price=sl, tp1_price=entry_px + 1, tp2_price=entry_px + 2, tp3_price=entry_px + 3,
        atr_at_entry=1.0, cost_per_unit=0.2, candle_idx=cid, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.1, exit_cost_per_unit=0.1,
        exit_index=exit_idx, gross_pnl=gross_per_unit, net_pnl=gross_per_unit - 0.2,
        result=result,
    )


def _stats(pair):
    # dist 1.0 -> 1.0 lot (100 units); one accepted trade, plus one BELOW_MIN_LOT rejection.
    trades = [
        _trade(pair, 0, 100.0, 99.0, 2.0, "WIN_TP1", 3),
        _trade(pair, 1, 100.0, 0.001, 0.0, "LOSS_SL", 4),   # dist 99.999 -> raw 0.001 lots
    ]
    pr = bv.simulate_portfolio(
        bp._to_candidates(trades), [100.0] * 10,
        start_balance=10_000.0, risk_pct=1.0, max_concurrent=3, max_exposure_pct=200.0,
        bar_start=0, bar_end=10, lot_spec=bp.LOT_SPECS[pair],
    )
    return bp._stats_from_ledger(trades, pr, "in-sample", pair), pr


def test_risk_block_labels_usd_for_xauusd(capsys):
    s, pr = _stats("XAUUSD")
    bp._print_split(s, "In-Sample", "USD")
    out = capsys.readouterr().out
    assert "RISK (In-Sample) cumulative, USD" in out
    assert "not max drawdown, not realised loss" in out
    assert "Intended risk (sum)" in out
    assert "Price-distance risk (lots)" in out
    assert "Est. transaction-cost risk" in out
    assert "Intended minus price risk" in out
    assert "Rejected BELOW_MIN_LOT       : 1" in out
    assert "Rejected ABOVE_MAX_LOT       : 0" in out
    assert "EUR" not in out


def test_risk_block_labels_eur_for_xaueur(capsys):
    s, _ = _stats("XAUEUR")
    bp._print_split(s, "In-Sample", "EUR")
    out = capsys.readouterr().out
    assert "RISK (In-Sample) cumulative, EUR" in out
    assert "USD" not in out


def test_printed_values_match_risk_summary(capsys):
    s, pr = _stats("XAUUSD")
    summ = pr.risk_summary()
    bp._print_split(s, "In-Sample", "USD")
    out = capsys.readouterr().out
    assert f"{summ['intended_risk']:>12,.2f}" in out
    assert f"{summ['price_risk']:>12,.2f}" in out
    assert f"{summ['cost_risk']:>12,.2f}" in out
    assert f"{summ['intended_minus_price']:>12,.2f}" in out


def test_stats_risk_dict_carries_currency_and_summary_values():
    s, pr = _stats("XAUEUR")
    assert s.risk["ccy"] == "EUR"
    summ = pr.risk_summary()
    for k in ("accepted", "intended_risk", "price_risk", "cost_risk",
              "intended_minus_price", "below_min_lot", "above_max_lot"):
        assert s.risk[k] == summ[k]
    assert s.risk["below_min_lot"] == 1


def test_json_split_contains_risk_block_with_currency():
    s, pr = _stats("XAUUSD")
    d = bp._split_to_dict(s)
    assert d["risk"]["ccy"] == "USD"
    assert d["risk"]["below_min_lot"] == 1
    assert d["risk"]["above_max_lot"] == 0
    assert d["risk"]["price_risk"] == round(pr.risk_summary()["price_risk"], 4)
    assert d["risk"]["intended_risk"] == round(pr.risk_summary()["intended_risk"], 4)


def test_unknown_pair_gives_empty_currency_not_a_guess():
    trades = [_trade("XAUUSD", 0, 100.0, 99.0, 2.0, "WIN_TP1", 3)]
    pr = bv.simulate_portfolio(
        bp._to_candidates(trades), [100.0] * 10, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=3, max_exposure_pct=200.0, bar_start=0, bar_end=10,
        lot_spec=bp.LOT_SPECS["XAUUSD"],
    )
    s = bp._stats_from_ledger(trades, pr, "x", "BOGUS")
    assert s.risk["ccy"] == ""
    rep = bp._reporting_block(s, "BOGUS", bp.ACCOUNTING_LEGACY)
    assert rep["account_currency"] is None and rep["monetary_unit"] is None
    assert rep["quote_currency"] is None
    assert rep["legacy_usd_fields_hold_native_quote"] is False


def _ccy_split(ccy):
    s = bp.SplitStats(label="in-sample")
    s.risk = {"ccy": ccy}
    return s


def test_currency_contract_four_supported_scenarios_and_unknown():
    """quote_currency (instrument) and account_currency (ledger monetary) are separate fields.
    The ledger currency is what the ledger reports; it is not derived from the quote."""
    # XAUUSD legacy: quote USD, ledger USD.
    r = bp._reporting_block(_ccy_split("USD"), "XAUUSD", bp.ACCOUNTING_LEGACY)
    assert (r["quote_currency"], r["account_currency"]) == ("USD", "USD")
    assert r["legacy_usd_fields_hold_native_quote"] is False
    # XAUUSD corrected: quote USD, ledger USD.
    r = bp._reporting_block(_ccy_split("USD"), "XAUUSD", bp.ACCOUNTING_USD_CORRECTED)
    assert (r["quote_currency"], r["account_currency"]) == ("USD", "USD")
    assert r["legacy_usd_fields_hold_native_quote"] is False
    # XAUEUR legacy: quote EUR, ledger EUR (native EUR fields).
    r = bp._reporting_block(_ccy_split("EUR"), "XAUEUR", bp.ACCOUNTING_LEGACY)
    assert (r["quote_currency"], r["account_currency"]) == ("EUR", "EUR")
    assert r["legacy_usd_fields_hold_native_quote"] is True
    # XAUEUR corrected: quote EUR, ledger USD (corrected USD results must not be labelled EUR).
    r = bp._reporting_block(_ccy_split("USD"), "XAUEUR", bp.ACCOUNTING_USD_CORRECTED)
    assert (r["quote_currency"], r["account_currency"]) == ("EUR", "USD")
    assert r["legacy_usd_fields_hold_native_quote"] is False
    # Unknown instrument: raw risk currency is "" (no guessed fallback); the
    # external reporting block carries None (JSON null).
    trades = [_trade("XAUUSD", 0, 100.0, 99.0, 2.0, "WIN_TP1", 3)]
    pr = bv.simulate_portfolio(
        bp._to_candidates(trades), [100.0] * 10, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=3, max_exposure_pct=200.0, bar_start=0, bar_end=10,
        lot_spec=bp.LOT_SPECS["XAUUSD"],
    )
    raw = bp._stats_from_ledger(trades, pr, "x", "BOGUS")
    assert raw.risk["ccy"] == ""
    r = bp._reporting_block(raw, "BOGUS", bp.ACCOUNTING_LEGACY)
    assert r["quote_currency"] is None and r["account_currency"] is None
