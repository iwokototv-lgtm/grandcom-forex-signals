"""
Stage 4B synthetic tests for partial-exit accounting (partial_exit_accounting="per_fill").
Not executed as part of the implementation step; expected values are hand-computed below.

Reference position (EUR quote, USD account), BUY, entry candle 1, exit candle 4:
  entry raw 2000.00, stop 1992.50 (initial stop distance 7.50), gross per unit (price points)
  TP1 2.50 on 50 %, TP2 5.00 on 30 %, TP3 7.50 on 20 % -> candidate gross_per_unit 4.25.
  Cost per unit 0.395 entry and 0.395 exit (spread+slippage+commission, proportional to units).
  FX (USD per EUR): entry event 01:00 UTC = close of candle 0 (1.10); TP1 event = close of candle 2 (1.12),
  candle 3 1.14 (TP2), candle 4 1.16 (TP3 and exit).
  Sizing: equity 10000, risk 0.85 % -> intended 85 USD -> 77.27 EUR -> 0.10 lots -> 10 units.
"""
from datetime import datetime, timedelta, timezone

import pytest

import backtest_validation as bv
from fx_conversion import EurUsdH1Series, FxError, FxInvalid, FxMissing, FX_RATE_INVALID


UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
H1_OPEN = [T0 + timedelta(hours=i) for i in range(6)]
H1_CLOSE = [T0 + timedelta(hours=i + 1) for i in range(6)]
# Index k = FX candle that closes at H1_CLOSE[k]. Entry event H1_OPEN[1] (01:00) is the close of
# candle 0, so candle 0 carries the entry rate 1.10; candle 1 is not eligible for the entry.
EX_RATES = [1.10, 1.105, 1.12, 1.14, 1.16, 1.16]
FLAT = [2000.0] * 6
TOL = 1e-4


def _eur_spec():
    return bv.LotSpec(symbol="XAU/EUR", quote_ccy="EUR", contract_size=100.0,
                      min_lot=0.01, lot_step=0.01, max_lot=100.0)


def _usd_spec():
    return bv.LotSpec(symbol="XAU/USD", quote_ccy="USD", contract_size=100.0,
                      min_lot=0.01, lot_step=0.01, max_lot=100.0)


def _fx(rates=None, opens=None):
    return EurUsdH1Series(H1_OPEN if opens is None else opens,
                          EX_RATES if rates is None else rates, source_name="synthetic-stage4b")


def _fill(ft, idx, price, closed, remaining, gpu):
    return {"fill_type": ft, "candle_index": idx, "scheduled_close_utc": H1_CLOSE[idx],
            "price": price, "closed_fraction": closed, "remaining_fraction": remaining,
            "gross_per_unit": gpu}


def _tp_fills():
    return [_fill("TP1", 2, 2002.5, 0.5, 0.5, 2.5),
            _fill("TP2", 3, 2005.0, 0.3, 0.2, 5.0),
            _fill("TP3", 4, 2007.5, 0.2, 0.0, 7.5)]


def _cand(fills=None, exit_index=4, gross=4.25, exit_close=None, cid=1):
    return bv.Candidate(
        cid=cid, entry_index=1, exit_index=exit_index, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=gross,
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[1],
        exit_close_utc=H1_CLOSE[exit_index] if exit_close is None else exit_close,
        fills=_tp_fills() if fills is None else fills,
    )


def _run(cands, mode="per_fill", closes=FLAT, fx="default", lot=None, risk=0.85):
    return bv.simulate_portfolio(
        cands, closes, 10000.0, risk, 3, 300.0,
        lot_spec=_eur_spec() if lot is None else lot,
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
        fx=_fx() if fx == "default" else fx,
        partial_exit_accounting=mode,
    )


# ---------------------------------------------------------------------------
# Reference example: per-fill net 39.6757 USD; legacy net 40.373 USD
# ---------------------------------------------------------------------------

def test_per_fill_reference_net_and_r():
    # Entry: 10 x 0.395 = 3.95 EUR x 1.10 = 4.345 USD.
    # TP1: 5 x 2.5 = 12.5 EUR x 1.12 = 14.000; exit 5 x 0.395 = 1.975 EUR x 1.12 = 2.212.
    # TP2: 3 x 5.0 = 15 EUR x 1.14 = 17.100; exit 3 x 0.395 = 1.185 EUR x 1.14 = 1.3509.
    # TP3: 2 x 7.5 = 15 EUR x 1.16 = 17.400; exit 2 x 0.395 = 0.79 EUR x 1.16 = 0.9164.
    # Gross 48.500; exit 4.4793; net 48.5 - 4.345 - 4.4793 = 39.6757 USD.
    # R denominator: 10 x 7.5 x 1.10 = 82.5 USD -> R = 39.6757 / 82.5 = 0.48092.
    res = _run([_cand()])
    assert len(res.accepted) == 1
    b = res.accepted[0]
    assert b.units == pytest.approx(10.0)
    assert b.gross_usd == pytest.approx(48.5, abs=TOL)
    assert b.entry_cost_usd == pytest.approx(4.345, abs=TOL)
    assert b.exit_cost_usd == pytest.approx(4.4793, abs=TOL)
    assert b.net_usd == pytest.approx(39.6757, abs=TOL)
    assert b.price_risk == pytest.approx(82.5, abs=TOL)
    assert b.r_multiple == pytest.approx(0.48092, abs=1e-4)
    assert res.final_balance == pytest.approx(10039.6757, abs=TOL)


def test_legacy_reference_net_is_unchanged():
    # Legacy: all 10 units gross 4.25 x 1.16 = 49.30; exit 3.95 x 1.16 = 4.582; entry 4.345.
    # Net 49.30 - 4.345 - 4.582 = 40.373 USD.
    res = _run([_cand()], mode="legacy")
    b = res.accepted[0]
    assert b.net_usd == pytest.approx(40.373, abs=TOL)
    assert b.gross_usd == pytest.approx(49.30, abs=TOL)


def test_legacy_mode_ignores_fill_records():
    # Legacy must not validate or use fills: a candidate with broken fills still runs legacy.
    bad = _cand(fills=[_fill("TP1", 2, 2002.5, 0.4, 0.6, 2.5)])
    res = _run([bad], mode="legacy")
    assert res.accepted[0].net_usd == pytest.approx(40.373, abs=TOL)


def test_default_mode_is_legacy():
    res = bv.simulate_portfolio(
        [_cand()], FLAT, 10000.0, 0.85, 3, 300.0,
        lot_spec=_eur_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE, fx=_fx(),
    )
    assert res.accepted[0].net_usd == pytest.approx(40.373, abs=TOL)


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        _run([_cand()], mode="bogus")


# ---------------------------------------------------------------------------
# Fill sequences
# ---------------------------------------------------------------------------

def test_tp1_then_stop_loss_at_break_even():
    # TP1 2.5 on 50 % at 1.12, then BE fill at candle 3 for remaining 50 % with gross 0.
    # Gross 12.5 x 1.12 = 14.000. Exit costs: 1.975 x 1.12 = 2.212 and 1.975 x 1.14 = 2.2515.
    # Net 14.000 - 4.345 - 2.212 - 2.2515 = 5.1915 USD.
    fills = [_fill("TP1", 2, 2002.5, 0.5, 0.5, 2.5), _fill("BE", 3, 2000.0, 0.5, 0.0, 0.0)]
    res = _run([_cand(fills=fills, exit_index=3, gross=1.25)])
    b = res.accepted[0]
    assert b.net_usd == pytest.approx(5.1915, abs=TOL)
    assert b.exit_index == 3


def test_tp1_tp2_then_tp3_fill_sequence_and_cash():
    res = _run([_cand()])
    assert res.accepted[0].exit_index == 4
    # Cash after each fill: 10000 - 4.345 = 9995.655; +14.000 - 2.212 = 10007.443;
    # +17.100 - 1.3509 = 10023.192; +17.400 - 0.9164 = 10039.6756 (rounding of 4 dp).
    assert res.final_balance == pytest.approx(10039.6757, abs=TOL)


def test_remaining_position_marked_only_on_remaining_units():
    # Closes: bar 2 close 2010. After TP1 at bar 2, 5 units remain.
    # Mark at bar 2: 5 x (2010 - 2000) = 50 EUR x 1.12 = 56.0 USD.
    # Cash after TP1 at bar 2: 10000 - 4.345 + 14.000 - 2.212 = 10007.443.
    # Equity at end of bar 2 = 10007.443 + 56.0 = 10063.443; curve index 3.
    closes = [2000.0, 2000.0, 2010.0, 2010.0, 2010.0, 2010.0]
    res = _run([_cand()], closes=closes)
    assert res.equity_curve[3] == pytest.approx(10063.443, abs=TOL)


def test_same_candle_fills_keep_sequence_and_share_timestamp():
    # TP1 and TP2 both on candle 3; TP3 on candle 4.
    fills = [_fill("TP1", 3, 2002.5, 0.5, 0.5, 2.5),
             _fill("TP2", 3, 2005.0, 0.3, 0.2, 5.0),
             _fill("TP3", 4, 2007.5, 0.2, 0.0, 7.5)]
    res = _run([_cand(fills=fills)])
    # Candle 3 (FX 1.14): TP1 closes 5 units x 2.5 = 12.5 EUR, TP2 closes 3 units x 5.0 = 15 EUR;
    # both share candle 3's scheduled close, so both convert at 1.14: 27.5 EUR x 1.14 = 31.35 USD.
    # Candle 4 (FX 1.16): TP3 closes 2 units x 7.5 = 15 EUR x 1.16 = 17.40 USD.
    # Total gross 48.75 USD (same gross as the reference case, different per-fill FX).
    b = res.accepted[0]
    assert b.gross_usd == pytest.approx(27.5 * 1.14 + 15.0 * 1.16, abs=TOL)


def test_different_fx_at_each_fill_is_applied_per_fill():
    # Changing only the candle-2 rate changes only the TP1 contribution:
    # TP1 gross 12.5 x rate2 and exit 1.975 x rate2 (other fills unchanged).
    # Candle 0 keeps the entry rate 1.10 so sizing stays at 10 units (a 1.25 entry rate gives 9 units).
    rates = [1.10, 1.105, 1.20, 1.14, 1.16, 1.16]
    res = _run([_cand()], fx=_fx(rates=rates))
    # Gross: 12.5 x 1.20 + 15 x 1.14 + 15 x 1.16 = 15.0 + 17.1 + 17.4 = 49.5.
    assert res.accepted[0].gross_usd == pytest.approx(49.5, abs=TOL)


# ---------------------------------------------------------------------------
# Sizing, exposure, R denominator
# ---------------------------------------------------------------------------

def test_initial_stop_denominator_unchanged_by_partials():
    res = _run([_cand()])
    assert res.accepted[0].price_risk == pytest.approx(10 * 7.5 * 1.10, abs=TOL)


def test_exposure_cap_uses_original_entry_notional():
    # Entry notional 10 x 2000 x 1.10 = 22000 USD. Cap 300 % of equity = 30000 USD.
    # A second candidate with the same notional would need 44000 > 30000 and is rejected.
    res = _run([_cand(cid=1), _cand(cid=2)])
    assert len(res.accepted) == 1


# ---------------------------------------------------------------------------
# Validation of fill records (fail explicitly)
# ---------------------------------------------------------------------------

def test_fractions_not_summing_to_one_rejected():
    bad = _cand(fills=[_fill("TP1", 2, 2002.5, 0.5, 0.5, 2.5), _fill("TP2", 3, 2005.0, 0.3, 0.2, 5.0)],
                exit_index=3, gross=1.25 + 1.5)
    with pytest.raises(ValueError):
        _run([bad])


def test_inconsistent_remaining_fraction_rejected():
    bad = _cand(fills=[_fill("TP1", 2, 2002.5, 0.5, 0.4, 2.5), _fill("TP2", 3, 2005.0, 0.5, 0.0, 5.0)],
                exit_index=3, gross=1.25 + 2.5)
    with pytest.raises(ValueError):
        _run([bad])


def test_gross_not_reconciling_rejected():
    with pytest.raises(ValueError):
        _run([_cand(gross=4.0)])


def test_timestamp_not_matching_bar_rejected():
    fills = _tp_fills()
    fills[0] = {**fills[0], "scheduled_close_utc": H1_CLOSE[2] + timedelta(minutes=1)}
    with pytest.raises(ValueError):
        _run([_cand(fills=fills)])


def test_last_fill_must_be_on_exit_candle():
    fills = _tp_fills()
    fills[-1] = {**fills[-1], "candle_index": 3, "scheduled_close_utc": H1_CLOSE[3]}
    with pytest.raises(ValueError):
        _run([_cand(fills=fills)])


def test_missing_fills_rejected_in_per_fill_mode():
    with pytest.raises(ValueError):
        _run([_cand(fills=[])])


# ---------------------------------------------------------------------------
# XAUUSD identity
# ---------------------------------------------------------------------------

class _RaisingFx:
    """Any FX lookup on the USD path is a failure."""

    def lookup(self, event):
        raise AssertionError("USD path accessed the FX provider at %s" % event)


def test_usd_identity_per_fill_never_accesses_fx_provider():
    # USD quote: no conversion. Gross 4.25 x 10 = 42.5; entry 3.95; exit 3.95. Net 34.6.
    # Risk 0.80 % so intended 80 USD -> 0.10 lots -> 10 units.
    # The simulator refuses any FX provider for a USD quote, so the provider cannot be touched.
    with pytest.raises(ValueError):
        bv.simulate_portfolio(
            [_cand()], FLAT, 10000.0, 0.80, 3, 300.0,
            lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
            fx=_RaisingFx(), partial_exit_accounting="per_fill",
        )
    res = bv.simulate_portfolio(
        [_cand()], FLAT, 10000.0, 0.80, 3, 300.0,
        lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
        fx=None, partial_exit_accounting="per_fill",
    )
    b = res.accepted[0]
    assert b.net_usd == pytest.approx(34.6, abs=TOL)
    assert res.fx_audit == []
    assert res.fx_stale_conversions == 0


def test_partial_exit_accounting_metadata_default_and_per_fill_tag():
    # Backwards-compatible default: legacy. Explicit corrected mode is tagged on the result.
    default_field = bv.PortfolioResult.__dataclass_fields__['partial_exit_accounting']
    assert default_field.default == "legacy"
    legacy = _run([_cand()], mode="legacy")
    assert legacy.partial_exit_accounting == "legacy"
    per_fill = _run([_cand()], mode="per_fill")
    assert per_fill.partial_exit_accounting == "per_fill"


# ---------------------------------------------------------------------------
# Direct _simulate_trade fill records (strategy simulator, exit_tf="1h")
# ---------------------------------------------------------------------------

_FILL_BAR = (2002.0, 2002.2, 2001.9, 2002.0)  # open, high, low, close: no SL, no TP, trail = 2000


def _bps():
    import backtest_production_signal as m
    return m


def _bps_trade(source="strategy"):
    bps = _bps()
    return bps.Trade(
        pair="XAUUSD", direction="BUY", entry_price=2000.0, entry_time=T0,
        sl_price=1992.5, tp1_price=2002.5, tp2_price=2005.0, tp3_price=2007.5,
        atr_at_entry=2.0, cost_per_unit=0.0, candle_idx=0, confidence=80.0,
        signal_source=source, entry_cost_per_unit=0.0, exit_cost_per_unit=0.0,
        exit_index=None, gross_pnl=0.0, net_pnl=0.0, result="ACTIVE",
    )


def _sim(rows, source="strategy"):
    # rows[i] = (open, high, low, close) for bar i opening at T0+i h. Entry at bar 0 (open 2000).
    import pandas as pd
    df = pd.DataFrame([{"datetime": T0 + timedelta(hours=i), "open": o, "high": h, "low": l, "close": c}
                       for i, (o, h, l, c) in enumerate(rows)])
    atr = pd.Series([2.0] * len(rows))
    return _bps()._simulate_trade(_bps_trade(source), df, 0, atr, exit_tf="1h")


def _close(idx):
    # Scheduled close of a 1h candle opening at T0+idx h.
    return T0 + timedelta(hours=idx + 1)


def _f(ft, idx, price, closed, rem, gpu):
    return {"fill_type": ft, "candle_index": idx, "scheduled_close_utc": _close(idx),
            "price": price, "closed_fraction": closed, "remaining_fraction": rem,
            "gross_per_unit": gpu}


def _check_fills(fills, expected):
    assert len(fills) == len(expected)
    for got, exp in zip(fills, expected):
        for k in ("fill_type", "candle_index", "scheduled_close_utc"):
            assert got[k] == exp[k], k
        for k in ("price", "closed_fraction", "remaining_fraction", "gross_per_unit"):
            assert got[k] == pytest.approx(exp[k], abs=1e-9), k


def _check_reconciliation(trade):
    # Exit fractions sum to one; fraction-weighted gross sums to the trade's aggregate gross.
    assert sum(f["closed_fraction"] for f in trade.fills) == pytest.approx(1.0, abs=1e-9)
    gross = sum(f["closed_fraction"] * f["gross_per_unit"] for f in trade.fills)
    assert gross == pytest.approx(trade.gross_pnl, abs=1e-9)


def test_partial_scheduled_policy_constants_are_as_approved():
    bps = _bps()
    assert bps.PARTIAL_SIZES["TP1"] == 0.5
    assert bps.PARTIAL_SIZES["TP2"] == 0.3


def test_fill_records_tp1_then_sl_break_even_exit():
    # Bar 1 reaches TP1 (2002.5) and activates BE; bar 2 gaps to the BE stop 2000.
    t = _sim([_FILL_BAR, (2002.0, 2003.0, 2001.0, 2002.0), (2001.0, 2001.0, 1999.0, 1999.5)])
    assert t.result == "BE_EXIT"
    _check_fills(t.fills, [
        _f("TP1", 1, 2002.5, 0.5, 0.5, 2.5),
        _f("BE", 2, 2000.0, 0.5, 0.0, 0.0),
    ])
    _check_reconciliation(t)
    assert t.gross_pnl == pytest.approx(1.25, abs=1e-9)  # 2.5 x 0.5 + 0 x 0.5


def test_fill_records_tp1_tp2_then_tp3():
    # Bar 2 reaches TP2 (2005) and trails stop to 2003; bar 3 reaches TP3 (2007.5).
    t = _sim([_FILL_BAR,
              (2002.0, 2003.0, 2001.0, 2002.0),
              (2003.0, 2006.0, 2003.0, 2005.0),
              (2005.0, 2008.0, 2004.0, 2007.0)])
    assert t.result == "WIN_TP3"
    _check_fills(t.fills, [
        _f("TP1", 1, 2002.5, 0.5, 0.5, 2.5),
        _f("TP2", 2, 2005.0, 0.3, 0.2, 5.0),
        _f("TP3", 3, 2007.5, 0.2, 0.0, 7.5),
    ])
    _check_reconciliation(t)
    # 2.5 x 0.5 + 5.0 x 0.3 + 7.5 x 0.2 = 4.25 per original unit
    assert t.gross_pnl == pytest.approx(4.25, abs=1e-9)


def test_fill_records_multiple_fills_in_one_candle_share_close():
    # One bar reaches TP1, TP2 and TP3. Fills keep the simulator order and one scheduled close.
    t = _sim([_FILL_BAR, (2002.0, 2008.0, 2001.0, 2006.0)])
    assert t.result == "WIN_TP3"
    _check_fills(t.fills, [
        _f("TP1", 1, 2002.5, 0.5, 0.5, 2.5),
        _f("TP2", 1, 2005.0, 0.3, 0.2, 5.0),
        _f("TP3", 1, 2007.5, 0.2, 0.0, 7.5),
    ])
    _check_reconciliation(t)
    assert t.gross_pnl == pytest.approx(4.25, abs=1e-9)


def test_fill_records_partial_then_timeout():
    # TP1 on bar 1, nothing else; timeout closes the remaining 0.5 at the last bar close (2002.0).
    bps = _bps()
    n = bps.TIMEOUT_CANDLES + 1
    rows = [_FILL_BAR, (2002.0, 2003.0, 2001.0, 2002.0)] + [_FILL_BAR] * (n - 2)
    t = _sim(rows)
    assert t.result == "TIMEOUT"
    last = bps.TIMEOUT_CANDLES
    _check_fills(t.fills, [
        _f("TP1", 1, 2002.5, 0.5, 0.5, 2.5),
        _f("TIMEOUT", last, 2002.0, 0.5, 0.0, 2.0),
    ])
    _check_reconciliation(t)
    assert t.gross_pnl == pytest.approx(2.25, abs=1e-9)  # 1.25 + 2.0 x 0.5


def test_random_trade_uses_identical_fill_mechanics():
    rows = [_FILL_BAR, (2002.0, 2008.0, 2001.0, 2006.0)]
    strat = _sim(rows, source="strategy")
    rand = _sim(rows, source="random")
    assert strat.fills == rand.fills
    assert strat.gross_pnl == pytest.approx(rand.gross_pnl, abs=1e-12)


# ---------------------------------------------------------------------------
# Overlapping positions and subsequent sizing (USD quote, no FX provider)
#   Arithmetic (independent of the simulator):
#   start equity 10000; risk 0.85 % -> intended 85 USD; stop distance 7.5; contract 100
#   raw lots = 85 / (7.5 x 100) = 0.11333 -> 0.11 lots -> 11 units.
#   Entry cost 11 x 0.395 = 4.345 USD, deducted once at entry.
# ---------------------------------------------------------------------------

_USD_RISK = 0.85


def _cand_at(cid, entry_index, fills, exit_index):
    return bv.Candidate(
        cid=cid, entry_index=entry_index, exit_index=exit_index, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=sum(f["closed_fraction"] * f["gross_per_unit"] for f in fills),
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[entry_index], exit_close_utc=H1_CLOSE[exit_index], fills=fills,
    )


def _run_usd(cands, closes=FLAT, risk=_USD_RISK, max_exposure_pct=300.0):
    return bv.simulate_portfolio(
        cands, closes, 10000.0, risk, 3, max_exposure_pct,
        lot_spec=_usd_spec(),
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
        fx=None, partial_exit_accounting="per_fill",
    )


def test_same_candle_close_cannot_change_entry_sizing_at_open():
    # A's TP1 fills at candle 2 (its partial). B enters at candle 2's open. Only the candle-2 close
    # differs between the two runs. B's units must not change, because entry sizing precedes
    # candle 2's fills and marks.
    fills_b = [_fill("TP1", 4, 2002.5, 0.5, 0.5, 2.5), _fill("TP3", 4, 2007.5, 0.5, 0.0, 7.5)]
    a = _cand_at(1, 1, _tp_fills(), 4)
    b = _cand_at(2, 2, fills_b, 4)
    # Cap raised to 1000 %: A and B entry notionals (22000 each) would otherwise hit EXPOSURE.
    flat = _run_usd([a, b], closes=FLAT, max_exposure_pct=1000.0)
    moved = _run_usd([a, b], closes=[2000.0, 2000.0, 2100.0, 2000.0, 2000.0, 2000.0], max_exposure_pct=1000.0)
    units_flat = [p.units for p in flat.accepted if p.cid == 2]
    units_moved = [p.units for p in moved.accepted if p.cid == 2]
    # Independent: equity at candle 1 close = 10000 - 4.345 = 9995.655; risk 0.85 % = 84.963;
    # raw lots = 84.963 / 750 = 0.11328 -> 0.11 lots -> 11 units.
    assert units_flat == [11.0]
    assert units_moved == units_flat


def test_later_entry_sized_from_equity_after_earlier_partial():
    # A: entry candle 1, TP1 realised at candle 2 (5.5 units x 2.5 = 13.75 USD gross,
    #    exit cost 5.5 x 0.395 = 2.1725 USD). Cash after candle 2:
    #    10000 - 4.345 + 13.75 - 2.1725 = 10007.2325. A's remaining 5.5 units are flat at 2000: unrealised 0.
    # C enters candle 3 open. Risk 0.8995 %: 10007.2325 x 0.008995 = 90.015 -> raw 0.12002 -> 0.12 lots -> 12 units.
    # Exposure cap uses original entry notional: A 11 x 2000 = 22000; C 12 x 2000 = 24000;
    # 46000 > 3 x 10007.2325 = 30021.7 -> EXPOSURE at 300 %, accepted at 1000 %.
    a = _cand_at(1, 1, _tp_fills(), 4)
    fills_c = [_fill("TP1", 4, 2002.5, 0.5, 0.5, 2.5), _fill("TP3", 5, 2007.5, 0.5, 0.0, 2.5)]
    c = _cand_at(2, 3, fills_c, 5)
    capped = _run_usd([a, c], risk=0.8995, max_exposure_pct=300.0)
    assert capped.rejections.get("EXPOSURE", 0) == 1
    assert [p.units for p in capped.accepted if p.cid == 1] == [11.0]
    free = _run_usd([a, c], risk=0.8995, max_exposure_pct=1000.0)
    c_acc = [p for p in free.accepted if p.cid == 2]
    assert len(c_acc) == 1
    assert c_acc[0].units == 12.0
    assert c_acc[0].lots == pytest.approx(0.12, abs=1e-12)
    # Original R denominator of A is unchanged by its partial: 11 x 7.5 = 82.5 USD.
    assert free.accepted[0].price_risk == pytest.approx(82.5, abs=TOL)
    # Equity after candle 2 equals the independently computed 10007.2325 USD.
    assert any(abs(v - 10007.2325) < TOL for v in free.equity_curve)


# ---------------------------------------------------------------------------
# FX failure rules (controlled stub provider for fatal lookup failures)
# ---------------------------------------------------------------------------

class _StubFx:
    """Delegates to a real series except for lookups whose event equals `fail_at`."""

    def __init__(self, fail_at, exc, base=None):
        self._fail_at = fail_at
        self._exc = exc
        self._base = base if base is not None else _fx()

    def lookup(self, event):
        if event == self._fail_at:
            raise self._exc
        return self._base.lookup(event)


def test_entry_fx_missing_rejects_with_fx_missing():
    res = _run([_cand()], fx=_StubFx(H1_OPEN[1], FxMissing('synthetic missing')))
    assert res.accepted == []
    assert res.rejections.get("FX_MISSING", 0) == 1


def test_entry_fx_invalid_rejects_with_fx_invalid():
    res = _run([_cand()], fx=_StubFx(H1_OPEN[1], FxInvalid(FX_RATE_INVALID, 'synthetic invalid')))
    assert res.accepted == []
    assert res.rejections.get("FX_INVALID", 0) == 1


@pytest.mark.parametrize("fail_event", [H1_CLOSE[2], H1_CLOSE[3], H1_CLOSE[4]])
@pytest.mark.parametrize("kind", ["missing", "invalid"])
def test_fill_or_exit_fx_failure_is_fatal(fail_event, kind):
    # H1_CLOSE[2]=TP1 scheduled close, [3]=TP2, [4]=TP3 and final exit.
    exc = FxMissing('synthetic missing') if kind == "missing" else FxInvalid(FX_RATE_INVALID, 'synthetic invalid')
    with pytest.raises(FxError):
        _run([_cand()], fx=_StubFx(fail_event, exc))


def test_mark_fx_missing_is_fatal():
    # Mark of the remaining position at end of bar 2 uses H1_CLOSE[2]; exit is later.
    # Make the mark lookup fail only at the bar-2 mark event (distinct from the TP1 fill event).
    closes = [2000.0, 2000.0, 2010.0, 2010.0, 2010.0, 2010.0]
    with pytest.raises(FxError):
        _run([_cand()], closes=closes, fx=_StubFx(H1_CLOSE[2], FxMissing('synthetic missing')))


def test_mark_fx_invalid_is_fatal():
    closes = [2000.0, 2000.0, 2010.0, 2010.0, 2010.0, 2010.0]
    with pytest.raises(FxError):
        _run([_cand()], closes=closes, fx=_StubFx(H1_CLOSE[2], FxInvalid(FX_RATE_INVALID, 'synthetic invalid')))


def test_stale_boundary_120_minutes_not_stale_121_stale():
    # Bar opens T0-3h, closes T0-2h. Lookup at T0 is exactly 120 min after the close: not stale.
    s = EurUsdH1Series([T0 - timedelta(hours=3)], [1.10], source_name='synthetic-stage4b')
    at_120 = s.lookup(T0)
    assert at_120.age_minutes == pytest.approx(120.0, abs=1e-9)
    assert at_120.stale is False
    at_121 = s.lookup(T0 + timedelta(minutes=1))
    assert at_121.age_minutes == pytest.approx(121.0, abs=1e-9)
    assert at_121.stale is True


def test_weekend_closed_window_is_not_stale():
    # Bar closes Fri 2026-01-09 15:00 UTC (10:00 NY). Sat 2026-01-10 00:00 UTC is Fri 19:00 NY, market closed.
    fri_open = datetime(2026, 1, 9, 14, 0, tzinfo=UTC)
    s = EurUsdH1Series([fri_open], [1.10], source_name='synthetic-stage4b')
    r = s.lookup(datetime(2026, 1, 10, 0, 0, tzinfo=UTC))
    assert r.age_minutes == pytest.approx(540.0, abs=1e-9)
    assert r.in_trading_window is False
    assert r.stale is False


def test_stale_valid_rates_retained_and_flagged_in_simulator():
    # Single FX bar opened T0-4h (closed T0-3h). Every event from 01:00 UTC Monday is in the
    # trading window and more than 120 min after the last close, so every conversion is stale.
    # Trade is retained (not rejected) and every conversion is flagged.
    fx = _fx(rates=[1.10], opens=[T0 - timedelta(hours=4)])
    res = _run([_cand()], fx=fx)
    assert len(res.accepted) == 1
    assert sum(res.rejections.values()) == 0
    stages = [a['stage'] for a in res.fx_audit]
    # Entry (1), three fills at candles 2,3,4 (TP1, TP2, TP3), marks at bars 1,2,3 while units remain.
    assert stages.count('entry') == 1
    assert stages.count('fill') == 3
    assert stages.count('mark') == 3
    assert stages.count('exit') == 0
    assert all(a['fx_stale'] is True for a in res.fx_audit)
    assert all(a['fx_in_trading_window'] is True for a in res.fx_audit)
    assert res.fx_stale_conversions == 7
    entry = next(a for a in res.fx_audit if a['stage'] == 'entry')
    assert entry['fx_event_utc'] == H1_OPEN[1].isoformat()
    assert entry['fx_age_minutes'] == pytest.approx(240.0, abs=1e-9)
    assert entry['fx_rate'] == pytest.approx(1.10, abs=1e-12)
    fill_types = [a['fill_type'] for a in res.fx_audit if a['stage'] == 'fill']
    assert fill_types == ['TP1', 'TP2', 'TP3']
    fill_events = [a['fx_event_utc'] for a in res.fx_audit if a['stage'] == 'fill']
    assert fill_events == [H1_CLOSE[2].isoformat(), H1_CLOSE[3].isoformat(), H1_CLOSE[4].isoformat()]
    # Ages = fill event minus FX bar close (T0-3h): TP1 T0+3h -> 360, TP2 T0+4h -> 420, TP3 T0+5h -> 480.
    fill_ages = [a['fx_age_minutes'] for a in res.fx_audit if a['stage'] == 'fill']
    assert fill_ages == [360.0, 420.0, 480.0]


def test_exact_close_timestamp_is_eligible():
    # The rate for event H1_CLOSE[k] must come from bar k (closed exactly at that instant).
    s = _fx()
    assert s.lookup(H1_CLOSE[2]).rate == pytest.approx(EX_RATES[2], abs=1e-12)


def test_one_second_before_close_uses_previous_bar():
    # One second before bar k's close, bar k is not yet closed; bar k-1 is the latest closed bar.
    s = _fx()
    ev = H1_CLOSE[2] - timedelta(seconds=1)
    assert s.lookup(ev).rate == pytest.approx(EX_RATES[1], abs=1e-12)


def test_no_look_ahead_uses_only_closed_bars():
    # A fill at H1_CLOSE[2] must not use the bar-3 rate even though it is in the series.
    s = _fx()
    assert s.lookup(H1_CLOSE[2]).rate != pytest.approx(EX_RATES[3], abs=1e-12)
