"""Absolute P&L in the printed report must carry the pair's quote currency.

XAUEUR amounts are EUR (account of the XAU/EUR pair), XAUUSD amounts are USD.
Only labels are tested here; the numbers printed are not changed by this check.
"""
import io
import contextlib

import backtest_production_signal as bp


def _stats():
    return bp.SplitStats(
        label="t", total_trades=3, accepted_trades=3, wins=2, losses=1,
        gross_pnl=120.0, net_pnl=100.0, total_costs=20.0,
        start_balance=10_000.0, final_balance=10_100.0, return_pct=1.0,
        max_drawdown_pct=2.0, max_drawdown_usd=200.0, win_rate=66.7,
        profit_factor=2.0, sharpe_ratio=0.5,
    )


def _render(ccy):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bp._print_split(_stats(), "In-Sample", ccy)
    return buf.getvalue()


def test_xaueur_split_block_labels_absolute_amounts_eur_not_usd():
    out = _render("EUR")
    assert "EUR 10,000.00 start -> EUR 10,100.00 end" in out
    assert "(EUR 10,100.00 final)" in out
    assert "(EUR 200.00)" in out
    assert "Net P&L" in out and "(EUR, ledger)" in out
    assert "USD" not in out
    assert "$" not in out


def test_xauusd_split_block_still_labelled_usd():
    out = _render("USD")
    assert "(USD, ledger)" in out
    assert "EUR" not in out


def test_pair_currency_derived_from_symbol_matches_pair_names():
    # print_pair_report derives the currency from the pair symbol; check that mapping.
    assert bp.PAIRS["XAUEUR"]["symbol"].split("/")[1] == "EUR"
    assert bp.PAIRS["XAUUSD"]["symbol"].split("/")[1] == "USD"
