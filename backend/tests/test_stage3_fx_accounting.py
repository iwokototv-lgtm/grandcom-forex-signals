"""
Stage 3 synthetic USD accounting tests. Not executed as part of the implementation step.

Covers: XAUUSD identity conversion, XAUEUR sizing with entry FX, lot rounding and
min/max limits, separate entry, exit and mark FX, BUY and SELL, exposure caps with
overlapping positions, cash and equity reconciliation, cost deduction once, FX failure
handling (missing, invalid, stale), no look-ahead, and H1 and H4 scheduled-close valuation.

Every expected value below is computed by hand in the comments, not taken from the code.
"""
from datetime import datetime, timedelta, timezone

import pytest

import backtest_validation as bv
from fx_conversion import EurUsdH1Series, FxError, FxMissing


UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)          # Monday 00:00 UTC = Sunday 19:00 New York (in window)

H1_OPEN = [T0 + timedelta(hours=i) for i in range(6)]
H1_CLOSE = [T0 + timedelta(hours=i + 1) for i in range(6)]
H4_OPEN = [T0 + timedelta(hours=4 * i) for i in range(6)]
H4_CLOSE = [T0 + timedelta(hours=4 * (i + 1)) for i in range(6)]

FX_H1_RATES = [1.25, 9.9, 1.30, 1.20, 1.20, 1.20]   # candle opening T0+i h
FLAT = [2000.0] * 6


def _eur_spec(**kw):
    base = dict(symbol="XAU/EUR", quote_ccy="EUR", contract_size=100.0,
                min_lot=0.01, lot_step=0.01, max_lot=100.0)
    base.update(kw)
    return bv.LotSpec(**base)


def _usd_spec(**kw):
    base = dict(symbol="XAU/USD", quote_ccy="USD", contract_size=100.0,
                min_lot=0.01, lot_step=0.01, max_lot=100.0)
    base.update(kw)
    return bv.LotSpec(**base)


def _fx_h1(rates=None, opens=None):
    opens = H1_OPEN if opens is None else opens
    rates = FX_H1_RATES if rates is None else rates
    return EurUsdH1Series(opens, rates, source_name="synthetic-stage3")


def _cand(cid=1, entry=1, exit_=3, side="BUY", gross=3.0, opens=None, closes_ts=None):
    """Entry 2000, stop 1990 (stop distance 10), costs 0.5 per unit each side."""
    opens = H1_OPEN if opens is None else opens
    closes_ts = H1_CLOSE if closes_ts is None else closes_ts
    return bv.Candidate(
        cid=cid, entry_index=entry, exit_index=exit_, side=side,
        entry_raw=2000.0, stop=1990.0, gross_per_unit=gross,
        entry_cost=0.5, exit_cost=0.5,
        entry_open_utc=opens[entry] if opens is not None else None,
        exit_close_utc=closes_ts[exit_] if closes_ts is not None else None,
    )


def _run_eur(cands, closes=FLAT, fx=None, lot=None, equity=10000.0, max_conc=3,
             max_exp=200.0, opens=None, closes_ts=None, risk=1.0):
    opens = H1_OPEN if opens is None else opens
    closes_ts = H1_CLOSE if closes_ts is None else closes_ts
    return bv.simulate_portfolio(
        cands, closes, equity, risk, max_conc, max_exp,
        lot_spec=_eur_spec() if lot is None else lot,
        entry_open_utc=opens, scheduled_close_utc=closes_ts,
        fx=_fx_h1() if fx is None else fx,
    )


# ---------------------------------------------------------------------------
# 1. XAUUSD identity: no provider, legacy arithmetic
# ---------------------------------------------------------------------------

class _SpyFx:
    """Counts lookups. A USD run must never reach it."""
    def __init__(self):
        self.calls = 0

    def lookup(self, event):
        self.calls += 1
        raise AssertionError("USD path accessed the FX provider")


def test_usd_identity_hand_values_and_no_provider_access():
    # Intended 1% of 10000 = 100 USD. Stop distance 10 -> raw 100/(10*100)=0.1 lots -> 0.1 lots, 10 units.
    # Entry cost 10*0.5 = 5.0. Gross 10*3.0 = 30.0. Exit cost 10*0.5 = 5.0. Net 20.0. Final 10020.0.
    # Mark at bar 2 (close 2005, no FX): 10*5 = 50 -> equity 9995+50 = 10045.
    closes = [2000, 2000, 2005, 2000, 2000, 2000]
    res = bv.simulate_portfolio(
        [_cand()], closes, 10000.0, 1.0, 3, 200.0,
        lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
    )
    assert len(res.accepted) == 1
    b = res.accepted[0]
    assert b.lots == pytest.approx(0.1)
    assert b.units == pytest.approx(10.0)
    assert b.entry_cost_usd == pytest.approx(5.0)
    assert b.gross_usd == pytest.approx(30.0)
    assert b.exit_cost_usd == pytest.approx(5.0)
    assert b.net_usd == pytest.approx(20.0)
    assert b.r_multiple == pytest.approx(0.2)
    assert res.final_balance == pytest.approx(10020.0)
    # Curve[3] is the end of bar 2: cash 9995 + unrealised 50 = 10045.
    assert res.equity_curve[3] == pytest.approx(10045.0)
    assert res.quote_ccy == "USD"
    assert res.fx_audit == []
    assert res.fx_stale_conversions == 0


def test_usd_identity_with_and_without_timestamps_is_identical():
    closes = [2000, 2000, 2005, 2000, 2000, 2000]
    legacy = bv.simulate_portfolio(
        [_cand(opens=None, closes_ts=None)], closes, 10000.0, 1.0, 3, 200.0,
        lot_spec=_usd_spec(),
    )
    stamped = bv.simulate_portfolio(
        [_cand()], closes, 10000.0, 1.0, 3, 200.0,
        lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
    )
    assert legacy.equity_curve == stamped.equity_curve
    assert legacy.final_balance == stamped.final_balance
    assert legacy.gross_usd == stamped.gross_usd
    assert legacy.entry_cost_usd == stamped.entry_cost_usd
    assert legacy.exit_cost_usd == stamped.exit_cost_usd


def test_usd_path_rejects_fx_provider():
    with pytest.raises(ValueError):
        bv.simulate_portfolio(
            [_cand()], FLAT, 10000.0, 1.0, 3, 200.0,
            lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
            fx=_SpyFx(),
        )


# ---------------------------------------------------------------------------
# 2. XAUEUR H1 scenario: entry, mark and exit at three different FX rates
# ---------------------------------------------------------------------------
# Rates: entry candle T0 = 1.25; mark at bar 2 (scheduled close T0+3h) uses candle T0+2h = 1.30;
# exit at T0+4h uses candle T0+3h = 1.20. Candle T0+1h = 9.9 is NOT visible at entry (no look-ahead).
# Intended 100 USD -> 80.0 EUR -> raw 80/1000 = 0.08 lots -> 8 units.
# Entry cost 8*0.5 = 4 EUR * 1.25 = 5.0 USD. Entry notional 8*2000*1.25 = 20000 USD (= 200% of 10000, accepted).
# Bar 2 mark: 8*(2005-2000) = 40 EUR * 1.30 = 52.0 USD. Cash after entry 9995 -> equity 10047.
# Exit: gross 8*3 = 24 EUR * 1.20 = 28.8 USD. Exit cost 4 EUR * 1.20 = 4.8 USD.
# Net 28.8 - 5.0 - 4.8 = 19.0 USD. r = 19/100 = 0.19. Final 9995 + 28.8 - 4.8 = 10019.0.
EUR_CLOSES = [2000, 2000, 2005, 2000, 2000, 2000]


def test_xaueur_sizing_and_three_rate_valuation():
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    assert len(res.accepted) == 1
    b = res.accepted[0]
    assert b.lots == pytest.approx(0.08)
    assert b.units == pytest.approx(8.0)
    assert b.entry_cost_usd == pytest.approx(5.0)
    assert b.gross_usd == pytest.approx(28.8)
    assert b.exit_cost_usd == pytest.approx(4.8)
    assert b.net_usd == pytest.approx(19.0)
    assert b.r_multiple == pytest.approx(0.19)
    assert b.entry_fx_rate == pytest.approx(1.25)
    assert b.exit_fx_rate == pytest.approx(1.20)
    assert b.quote_ccy == "EUR"
    assert res.quote_ccy == "EUR"
    assert res.final_balance == pytest.approx(10019.0)
    # Curve[0]=start balance; curve[k+1]=equity at end of bar k. Entry fills at bar 1 open, so bar 0 end
    # is still 10000 (curve[1]); bar 1 end = 9995 after the entry cost (curve[2]); bar 2 mark 10047 (curve[3]).
    assert res.equity_curve == pytest.approx([10000.0, 10000.0, 9995.0, 10047.0, 10019.0, 10019.0, 10019.0])


def test_xaueur_mark_uses_scheduled_close_fx_not_exit_fx():
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    mark_recs = [r for r in res.fx_audit if r["stage"] == "mark"]
    mark_rates = {r["fx_event_utc"]: r["fx_rate"] for r in mark_recs}
    # Mark events are scheduled closes of bars 1 and 2 (T0+2h, T0+3h). Bar 1 candle T0+1h = 9.9
    # (unrealised is zero there). Bar 2 candle T0+2h = 1.30.
    assert mark_rates[(T0 + timedelta(hours=3)).isoformat()] == pytest.approx(1.30)


def test_xaueur_fx_audit_records_each_conversion():
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    stages = [r["stage"] for r in res.fx_audit]
    assert stages == ["entry", "mark", "mark", "exit"]
    entry = res.fx_audit[0]
    assert entry["fx_rate"] == pytest.approx(1.25)
    assert entry["fx_bar_open_utc"] == T0.isoformat()
    assert entry["fx_event_utc"] == (T0 + timedelta(hours=1)).isoformat()
    assert entry["fx_age_minutes"] == pytest.approx(0.0)
    assert entry["fx_stale"] is False
    assert entry["fx_source_sha256"]
    exit_rec = res.fx_audit[-1]
    assert exit_rec["fx_rate"] == pytest.approx(1.20)
    assert exit_rec["fx_bar_open_utc"] == (T0 + timedelta(hours=3)).isoformat()


def test_no_lookahead_entry_uses_candle_opened_before_entry():
    # Candle T0+1h has rate 9.9 and closes at T0+2h, after the entry at T0+1h. It must not be used.
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    assert res.accepted[0].entry_fx_rate == pytest.approx(1.25)
    assert res.fx_audit[0]["fx_bar_open_utc"] == T0.isoformat()


def test_reconciliation_and_costs_once():
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    assert sum(b.entry_cost_usd for b in res.accepted) == pytest.approx(5.0)
    assert sum(b.exit_cost_usd for b in res.accepted) == pytest.approx(4.8)
    assert res.final_balance == pytest.approx(10000.0 + sum(b.net_usd for b in res.accepted))
    assert res.final_balance == pytest.approx(res.equity_curve[-1])


def test_intended_and_rounded_risk_recorded_separately():
    # Intended 100 USD (equity 10000 * 1%). Rounded lots give 8 units. Stop-distance risk at entry FX:
    # 8*10*1.25 = 100.0 USD (exact, no rounding loss here).
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    b = res.accepted[0]
    assert b.intended_risk == pytest.approx(100.0)
    assert b.price_risk == pytest.approx(100.0)


def test_sell_mark_sign_inverts():
    # SELL: close 1995 at bar 2 -> 8*(-1)*(1995-2000) = 40 EUR * 1.30 = 52.0 USD. Equity 10047 as for BUY.
    closes = [2000, 2000, 1995, 2000, 2000, 2000]
    res = _run_eur([_cand(side="SELL")], closes=closes)
    assert res.equity_curve[3] == pytest.approx(10047.0)
    assert res.final_balance == pytest.approx(10019.0)


def test_losing_trade():
    # Gross -2*8 = -16 EUR * 1.20 = -19.2 USD. Net -19.2 - 5.0 - 4.8 = -29.0. r = -0.29. Final 9971.0.
    res = _run_eur([_cand(gross=-2.0)], closes=EUR_CLOSES)
    b = res.accepted[0]
    assert b.gross_usd == pytest.approx(-19.2)
    assert b.net_usd == pytest.approx(-29.0)
    assert b.r_multiple == pytest.approx(-0.29)
    assert res.final_balance == pytest.approx(9971.0)


# ---------------------------------------------------------------------------
# 3. H4 scheduled close valuation
# ---------------------------------------------------------------------------
# H4 candles open T0+k h, rate 1.10 + 0.01*k (k = 0..15 hours). Entry at H4_OPEN[1] = T0+4h
# uses candle T0+3h = 1.13. Exit at scheduled close T0+16h uses candle T0+15h = 1.25.
# Intended 100 USD -> 100/1.13 = 88.4956 EUR -> raw lots 0.0885 -> floored 0.08 lots = 8 units.
# Stop-distance risk at entry FX = 8*10*1.13 = 90.4 USD, separate from the 100 USD intended risk.
# Gross 8*3 = 24 EUR * 1.25 = 30.0. Entry cost 4 EUR * 1.13 = 4.52. Exit cost 4 EUR * 1.25 = 5.0.
# Net 30.0 - 4.52 - 5.0 = 20.48. r = 0.2048. Final 10020.48.

def _h4_fx():
    opens = [T0 + timedelta(hours=k) for k in range(16)]
    rates = [round(1.10 + 0.01 * k, 10) for k in range(16)]
    return EurUsdH1Series(opens, rates, source_name="synthetic-stage3-h4")


def test_h4_scheduled_close_valuation_and_rounded_risk():
    cand = _cand(entry=1, exit_=3, gross=3.0, opens=H4_OPEN, closes_ts=H4_CLOSE)
    res = bv.simulate_portfolio(
        [cand], FLAT, 10000.0, 1.0, 3, 200.0,
        lot_spec=_eur_spec(), entry_open_utc=H4_OPEN, scheduled_close_utc=H4_CLOSE,
        fx=_h4_fx(),
    )
    assert len(res.accepted) == 1
    b = res.accepted[0]
    assert b.lots == pytest.approx(0.08)
    assert b.units == pytest.approx(8.0)
    assert b.entry_fx_rate == pytest.approx(1.13)
    assert b.exit_fx_rate == pytest.approx(1.25)
    assert b.gross_usd == pytest.approx(30.0)
    assert b.entry_cost_usd == pytest.approx(4.52)
    assert b.exit_cost_usd == pytest.approx(5.0)
    assert b.net_usd == pytest.approx(20.48)
    assert b.r_multiple == pytest.approx(20.48 / 90.4)   # 0.2265486726: stop-distance denominator, not intended 100
    assert b.intended_risk == pytest.approx(100.0)
    assert b.price_risk == pytest.approx(90.4)     # rounded-down lots, not the intended 100
    assert res.final_balance == pytest.approx(10020.48)
    exit_rec = [r for r in res.fx_audit if r["stage"] == "exit"][0]
    assert exit_rec["fx_bar_open_utc"] == (T0 + timedelta(hours=15)).isoformat()


# ---------------------------------------------------------------------------
# 4. Lot constraints
# ---------------------------------------------------------------------------

def test_min_lot_rejects_below_minimum():
    res = _run_eur([_cand()], closes=EUR_CLOSES, lot=_eur_spec(min_lot=1.0))
    assert res.accepted == []
    assert res.rejections == {"BELOW_MIN_LOT": 1}
    assert res.final_balance == pytest.approx(10000.0)


def test_max_lot_rejects_above_maximum():
    res = _run_eur([_cand()], closes=EUR_CLOSES, lot=_eur_spec(max_lot=0.05))
    assert res.accepted == []
    assert res.rejections == {"ABOVE_MAX_LOT": 1}


# ---------------------------------------------------------------------------
# 5. Exposure caps and overlapping positions
# ---------------------------------------------------------------------------

def test_exposure_cap_rejects_entry_notional_over_limit():
    # Notional 20000 USD; limit 10000 * 100% = 10000 -> EXPOSURE.
    res = _run_eur([_cand()], closes=EUR_CLOSES, max_exp=100.0)
    assert res.accepted == []
    assert res.rejections == {"EXPOSURE": 1}


def test_overlapping_positions_both_accepted_under_limit():
    # Two positions, each notional 20000 USD. Limit 10000 * 500% = 50000. Total 40000 -> both accepted.
    # Cash: 10000 - 5 - 5 = 9990. Each exit: 28.8 - 4.8 = 24.0 -> 9990 + 48 = 10038.0.
    cands = [_cand(cid=1), _cand(cid=2)]
    res = _run_eur(cands, closes=EUR_CLOSES, max_exp=500.0)
    assert len(res.accepted) == 2
    assert sum(b.net_usd for b in res.accepted) == pytest.approx(38.0)
    assert res.final_balance == pytest.approx(10038.0)


def test_overlapping_positions_second_rejected_by_cumulative_exposure():
    # Limit 10000 * 300% = 30000. First 20000 accepted; cumulative 40000 > 30000 -> second EXPOSURE.
    cands = [_cand(cid=1), _cand(cid=2)]
    res = _run_eur(cands, closes=EUR_CLOSES, max_exp=300.0)
    assert [b.cid for b in res.accepted] == [1]
    assert res.rejections == {"EXPOSURE": 1}


# ---------------------------------------------------------------------------
# 6. FX failures
# ---------------------------------------------------------------------------

def test_missing_entry_fx_rejects_with_reason_code():
    # FX series starts at T0+5h: no candle has closed by the entry at T0+1h -> FX_MISSING.
    late = EurUsdH1Series([T0 + timedelta(hours=5)], [1.20], source_name="late")
    res = _run_eur([_cand()], closes=EUR_CLOSES, fx=late)
    assert res.accepted == []
    assert res.rejections == {"FX_MISSING": 1}


def test_invalid_fx_rate_fails_at_construction():
    with pytest.raises(FxError) as exc:
        EurUsdH1Series(H1_OPEN, [1.25, 0.0, 1.30, 1.20, 1.20, 1.20], source_name="bad")
    assert exc.value.code == "FX_RATE_INVALID"


class _ExitFailingFx:
    """Wraps a real series; raises FxMissing only for the exit event (scheduled close T0+4h)."""
    def __init__(self, inner, fail_at):
        self._inner = inner
        self._fail_at = fail_at

    def lookup(self, event):
        if event == self._fail_at:
            raise FxMissing("stub: exit FX unavailable")
        return self._inner.lookup(event)


def test_exit_fx_failure_raises_explicitly():
    stub = _ExitFailingFx(_fx_h1(), fail_at=H1_CLOSE[3])
    with pytest.raises(FxMissing):
        _run_eur([_cand()], closes=EUR_CLOSES, fx=stub)


def test_stale_exit_fx_is_retained_and_flagged():
    # Only candle T0 (rate 1.25). Exit event T0+4h: age 180 min > 120 and in window -> stale.
    # Marks: T0+2h (age 60) fresh; T0+3h (age 120, not > 120) fresh. Entry fresh.
    # Rate 1.25 throughout: gross 30.0, costs 5.0 and 5.0, net 20.0, final 10020.0.
    only = EurUsdH1Series([T0], [1.25], source_name="stale")
    res = _run_eur([_cand()], closes=EUR_CLOSES, fx=only)
    b = res.accepted[0]
    assert b.exit_fx_stale is True
    assert b.entry_fx_stale is False
    assert res.fx_stale_conversions == 1
    assert b.gross_usd == pytest.approx(30.0)
    assert res.final_balance == pytest.approx(10020.0)


# ---------------------------------------------------------------------------
# 7. Provider misuse
# ---------------------------------------------------------------------------

def test_eur_without_fx_provider_is_native_eur_legacy():
    # No fx, no account_currency: legacy native EUR accounting (see section 9 for the numbers).
    res = bv.simulate_portfolio(
        [_cand()], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
        lot_spec=_eur_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
    )
    assert res.account_currency == "EUR"
    assert res.quote_ccy == "EUR"
    assert res.accepted[0].account_currency == "EUR"
    assert res.accepted[0].entry_fx_rate is None


def test_explicit_usd_account_without_fx_fails_immediately():
    with pytest.raises(ValueError, match="requires an fx provider"):
        bv.simulate_portfolio(
            [_cand()], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
            lot_spec=_eur_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
            account_currency="USD",
        )


def test_eur_without_timestamps_raises():
    with pytest.raises(ValueError):
        bv.simulate_portfolio(
            [_cand(opens=None, closes_ts=None)], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
            lot_spec=_eur_spec(), fx=_fx_h1(),
        )


# ---------------------------------------------------------------------------
# 8. R denominator: stop-distance risk at entry FX (costs excluded)
# ---------------------------------------------------------------------------

def _cand_stop(stop, gross=3.0, cid=1):
    """Like _cand but with an explicit initial stop (entry 2000, costs 0.5 per unit each side)."""
    return bv.Candidate(
        cid=cid, entry_index=1, exit_index=3, side="BUY",
        entry_raw=2000.0, stop=stop, gross_per_unit=gross,
        entry_cost=0.5, exit_cost=0.5,
        entry_open_utc=H1_OPEN[1], exit_close_utc=H1_CLOSE[3],
    )


def _h4_fx_with_exit_rate(rate_k15):
    opens = [T0 + timedelta(hours=k) for k in range(16)]
    rates = [round(1.10 + 0.01 * k, 10) for k in range(16)]
    rates[15] = rate_k15           # candle T0+15h = exit FX for the H4 trade
    return EurUsdH1Series(opens, rates, source_name="synthetic-stage3-h4-exit")


def _run_h4(cand, fx):
    return bv.simulate_portfolio(
        [cand], FLAT, 10000.0, 1.0, 3, 200.0,
        lot_spec=_eur_spec(), entry_open_utc=H4_OPEN, scheduled_close_utc=H4_CLOSE, fx=fx,
    )


def test_exact_rounding_denominators_agree():
    # H1: intended 100 USD == rounded stop risk 8*10*1.25 = 100 USD. Exact lots, so both denominators are 100.
    res = _run_eur([_cand()], closes=EUR_CLOSES)
    b = res.accepted[0]
    assert b.price_risk == pytest.approx(100.0)
    assert b.price_risk == pytest.approx(b.intended_risk)
    assert b.r_multiple == pytest.approx(19.0 / 100.0)


def test_inexact_rounding_denominators_differ_and_intended_kept():
    # H4: intended 100 USD, rounded stop risk 8*10*1.13 = 90.4 USD. R = 20.48 / 90.4.
    res = _run_h4(_cand(entry=1, exit_=3, gross=3.0, opens=H4_OPEN, closes_ts=H4_CLOSE), _h4_fx())
    b = res.accepted[0]
    assert b.intended_risk == pytest.approx(100.0)       # kept as a separate metric
    assert b.price_risk == pytest.approx(90.4)
    assert b.r_multiple == pytest.approx(20.48 / 90.4)
    assert b.r_multiple == pytest.approx(0.2265486726, abs=1e-9)


def test_negative_net_pnl_with_stop_denominator():
    # H4 losing trade: gross -2*8 = -16 EUR * 1.25 = -20.0 USD. Costs 4.52 + 5.0.
    # Net -20.0 - 4.52 - 5.0 = -29.52. R = -29.52 / 90.4 = -0.3265486726.
    cand = _cand(entry=1, exit_=3, gross=-2.0, opens=H4_OPEN, closes_ts=H4_CLOSE)
    b = _run_h4(cand, _h4_fx()).accepted[0]
    assert b.gross_usd == pytest.approx(-20.0)
    assert b.net_usd == pytest.approx(-29.52)
    assert b.r_multiple == pytest.approx(-29.52 / 90.4)


def test_exit_fx_affects_numerator_only():
    # Same trade, exit candle rate 1.35 instead of 1.25. Entry FX 1.13 unchanged, so price risk stays 90.4.
    # Gross 24*1.35 = 32.4. Exit cost 4*1.35 = 5.4. Net 32.4 - 4.52 - 5.4 = 22.48. R = 22.48 / 90.4.
    cand = _cand(entry=1, exit_=3, gross=3.0, opens=H4_OPEN, closes_ts=H4_CLOSE)
    b = _run_h4(cand, _h4_fx_with_exit_rate(1.35)).accepted[0]
    assert b.exit_fx_rate == pytest.approx(1.35)
    assert b.entry_fx_rate == pytest.approx(1.13)
    assert b.price_risk == pytest.approx(90.4)
    assert b.net_usd == pytest.approx(22.48)
    assert b.r_multiple == pytest.approx(22.48 / 90.4)


def test_costs_included_exactly_once_in_net_not_denominator():
    cand = _cand(entry=1, exit_=3, gross=3.0, opens=H4_OPEN, closes_ts=H4_CLOSE)
    b = _run_h4(cand, _h4_fx()).accepted[0]
    assert b.entry_cost_usd == pytest.approx(4 * 1.13)     # 4 EUR once, at entry FX
    assert b.exit_cost_usd == pytest.approx(4 * 1.25)      # 4 EUR once, at exit FX
    assert b.net_usd == pytest.approx(b.gross_usd - b.entry_cost_usd - b.exit_cost_usd)
    assert b.price_risk == pytest.approx(90.4)             # costs not in the denominator


def test_usd_inexact_rounding_preserves_stop_distance_r():
    # XAUUSD: stop distance 7, intended 100 USD -> raw 100/(7*100) = 0.142857 -> 0.14 lots, 14 units.
    # Stop risk 14*7 = 98.0 USD. Gross 14*3 = 42. Costs 7 + 7. Net 28.0. R = 28/98 = 0.2857142857.
    # Entry notional 14*2000 = 28000 USD exceeds a 200% cap on 10000 equity (20000 USD), so the
    # exposure limit is raised to 400% here. Sizing and P&L are unaffected by the limit.
    cand = _cand_stop(stop=1993.0)
    res = bv.simulate_portfolio(
        [cand], FLAT, 10000.0, 1.0, 3, 400.0,
        lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
    )
    b = res.accepted[0]
    assert b.lots == pytest.approx(0.14)
    assert b.units == pytest.approx(14.0)
    assert b.price_risk == pytest.approx(98.0)
    assert b.net_usd == pytest.approx(28.0)
    assert b.r_multiple == pytest.approx(28.0 / 98.0)


def test_zero_stop_distance_rejected_explicitly():
    # Stop equals entry: zero stop distance. Sizing rejects with SIZE; no accepted trade and no R divide.
    assert bv.size_lots(100.0, 0.0, _usd_spec()) == (0.0, "SIZE")
    res = bv.simulate_portfolio(
        [_cand_stop(stop=2000.0)], FLAT, 10000.0, 1.0, 3, 200.0,
        lot_spec=_usd_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
    )
    assert res.accepted == []
    assert res.rejections == {"SIZE": 1}


# ---------------------------------------------------------------------------
# 9. Account-currency mode (keyword-only account_currency)
# ---------------------------------------------------------------------------
# Legacy native EUR reference, hand-computed (no FX, EUR account, EUR quote):
#   intended 1% of 10000 = 100 EUR; stop distance 10 -> 10 units = 0.1 lots (contract 100).
#   Entry cost 10*0.5 = 5.0 at bar 1 open. Gross 10*3.0 = 30.0. Exit cost 5.0. Net 20.0.
#   Curve: bar 0 end 10000; bar 1 end 9995; bar 2 mark 10000+10*(2005-2000)-5 = 10045;
#   bar 3 exit cash 9995+25 = 10020; then flat. Max drawdown = peak 10045 to trough 10020 = 25.0
#   (the earlier 5 USD dip to 9995 is smaller)).
# These numbers were also produced by the pre-Stage-3 snapshot (/tmp/s3_bv_before.py) for the same
# scenario, with identical values. Only r_multiple (added in Stage 3) and quote_ccy differ from the snapshot.
LEGACY_EUR_EXPECTED = dict(
    lots=0.1, units=10.0, entry_cost=5.0, gross=30.0, exit_cost=5.0, net=20.0,
    intended=100.0, price_risk=100.0, final=10020.0,
    curve=[10000.0, 10000.0, 9995.0, 10045.0, 10020.0, 10020.0, 10020.0], max_dd_usd=25.0,
)


def _legacy_eur(**kw):
    return bv.simulate_portfolio(
        [_cand()], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
        lot_spec=_eur_spec(), **kw,
    )


def test_legacy_eur_without_fx_equals_original_arithmetic():
    res = _legacy_eur()
    b = res.accepted[0]
    e = LEGACY_EUR_EXPECTED
    assert b.lots == pytest.approx(e["lots"])
    assert b.units == pytest.approx(e["units"])
    assert b.entry_cost_usd == pytest.approx(e["entry_cost"])
    assert b.gross_usd == pytest.approx(e["gross"])
    assert b.exit_cost_usd == pytest.approx(e["exit_cost"])
    assert b.net_usd == pytest.approx(e["net"])
    assert b.intended_risk == pytest.approx(e["intended"])
    assert b.price_risk == pytest.approx(e["price_risk"])
    assert res.final_balance == pytest.approx(e["final"])
    assert res.equity_curve == pytest.approx(e["curve"])
    assert res.max_drawdown_usd == pytest.approx(e["max_dd_usd"])
    assert b.entry_fx_rate is None and b.exit_fx_rate is None


def test_explicit_native_eur_with_timestamps_matches_legacy():
    implicit = _legacy_eur()
    explicit = _legacy_eur(account_currency="EUR", entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE)
    assert explicit.final_balance == implicit.final_balance
    assert explicit.equity_curve == implicit.equity_curve
    assert explicit.accepted[0].net_usd == implicit.accepted[0].net_usd
    assert explicit.account_currency == "EUR"


def test_explicit_native_eur_without_timestamps_works():
    res = _legacy_eur(account_currency="EUR")
    assert res.final_balance == pytest.approx(LEGACY_EUR_EXPECTED["final"])
    assert res.account_currency == "EUR"


def test_explicit_usd_converted_with_valid_fx_and_timestamps():
    res = bv.simulate_portfolio(
        [_cand()], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
        lot_spec=_eur_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
        fx=_fx_h1(), account_currency="USD",
    )
    assert res.account_currency == "USD"
    assert res.quote_ccy == "EUR"
    assert res.final_balance == pytest.approx(10019.0)
    assert res.accepted[0].account_currency == "USD"
    assert res.accepted[0].quote_ccy == "EUR"


def test_explicit_usd_converted_without_timestamps_fails():
    with pytest.raises(ValueError, match="entry_open_utc"):
        bv.simulate_portfolio(
            [_cand(opens=None, closes_ts=None)], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
            lot_spec=_eur_spec(), fx=_fx_h1(), account_currency="USD",
        )


def test_conflicting_eur_account_with_fx_is_rejected():
    with pytest.raises(ValueError, match="conflicting configuration"):
        bv.simulate_portfolio(
            [_cand()], EUR_CLOSES, 10000.0, 1.0, 3, 200.0,
            lot_spec=_eur_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
            fx=_fx_h1(), account_currency="EUR",
        )


def test_unsupported_account_currency_is_rejected():
    with pytest.raises(ValueError, match="unsupported account currency"):
        _legacy_eur(account_currency="GBP")


def test_usd_quote_with_eur_account_is_rejected():
    with pytest.raises(ValueError, match="unsupported combination"):
        bv.simulate_portfolio(
            [_cand()], FLAT, 10000.0, 1.0, 3, 200.0,
            lot_spec=_usd_spec(), account_currency="EUR",
        )


def test_usd_quote_identity_metadata_and_numbers():
    res = bv.simulate_portfolio(
        [_cand()], FLAT, 10000.0, 1.0, 3, 200.0, lot_spec=_usd_spec(),
    )
    assert res.quote_ccy == "USD"
    assert res.account_currency == "USD"
    assert res.accepted[0].account_currency == "USD"
    assert res.accepted[0].entry_fx_rate is None
