"""
Risk summary, LotSpec guard, rejected-trade isolation and cost audit.

PROVISIONAL: contract_size 100 is a USER-REPORTED MT5 value; unit UNCONFIRMED.
Currency: quote-currency arithmetic only. No FX conversion, no account currency.
"""
import pytest

import backtest_validation as bv

SPEC = bv.LotSpec(symbol="XAU/USD", quote_ccy="USD", contract_size=100.0,
                  min_lot=0.01, lot_step=0.01, max_lot=100.0, provisional=True)
FLAT = [100.0] * 30


def _c(cid, entry, exit_, dist=2.0, side="BUY", entry_raw=100.0, gross=0.0,
       ec=0.0, xc=0.0, conf=60.0):
    stop = entry_raw - dist if side == "BUY" else entry_raw + dist
    return bv.Candidate(cid=cid, entry_index=entry, exit_index=exit_, side=side,
                        entry_raw=entry_raw, stop=stop, gross_per_unit=gross,
                        entry_cost=ec, exit_cost=xc, confidence=conf)


# ── 1. LotSpec required (production-style) ──────────────────────────────────

def test_simulate_portfolio_without_lot_spec_raises():
    with pytest.raises(ValueError, match="lot_spec is required"):
        bv.simulate_portfolio([_c(1, 2, 4)], FLAT, 10_000, 1.0, 3, 200.0)


def test_simulate_checked_without_lot_spec_raises():
    # Production-style call path: caps without lot_spec must fail, not fall back.
    with pytest.raises(ValueError, match="lot_spec is required"):
        bv.simulate_checked([_c(1, 2, 4)], FLAT, 0, 30,
                            start_balance=10_000.0, risk_pct=1.0,
                            max_concurrent=3, max_exposure_pct=200.0)


def test_lot_spec_and_legacy_together_raise():
    with pytest.raises(ValueError, match="not both"):
        bv.simulate_portfolio([_c(1, 2, 4)], FLAT, 10_000, 1.0, 3, 200.0,
                              lot_spec=SPEC, legacy_continuous=True)


def test_explicit_legacy_flag_still_runs_continuous_sizing():
    r = bv.simulate_portfolio([_c(1, 2, 4)], FLAT, 10_000, 1.0, 3, 1000.0,
                              legacy_continuous=True)
    assert r.accepted[0].units == pytest.approx(50.0)
    assert r.accepted[0].lots == 0.0


# ── 2. Summary arithmetic ───────────────────────────────────────────────────

def test_risk_summary_intended_price_cost_and_difference():
    # dist 2.0 -> raw 0.5 lots (exact). dist 3.0 -> raw 0.333 -> 0.33 lots (rounded down).
    a = _c(1, 2, 4, dist=2.0, ec=0.10, xc=0.05)
    b = _c(2, 10, 12, dist=3.0, ec=0.10, xc=0.05)
    r = bv.simulate_portfolio([a, b], FLAT, 10_000, 1.0, 3, 1000.0, lot_spec=SPEC)
    s = r.risk_summary()
    assert s["accepted"] == 2
    assert s["intended_risk"] == pytest.approx(100.0 + 99.925)  # B sized on equity after A's costs (9992.5)
    assert s["price_risk"] == pytest.approx(100.0 + 99.0)      # 0.5*100*2 + 0.33*100*3
    assert s["intended_minus_price"] == pytest.approx(0.925)  # 199.925 - 199.0; rounding DOWN
    units_a, units_b = 50.0, 33.0
    assert s["cost_risk"] == pytest.approx(units_a * 0.15 + units_b * 0.15)
    assert s["below_min_lot"] == 0 and s["above_max_lot"] == 0


def test_risk_summary_counts_below_min_and_above_max_rejections():
    tiny = _c(1, 2, 4, dist=1000.0)            # raw 0.001 lots -> BELOW_MIN_LOT
    huge = _c(2, 10, 12, dist=0.001)          # raw ~10,000,000 lots -> ABOVE_MAX_LOT
    ok = _c(3, 20, 22, dist=2.0)
    r = bv.simulate_portfolio([tiny, huge, ok], FLAT, 10_000, 1.0, 3, 1000.0, lot_spec=SPEC)
    s = r.risk_summary()
    assert s["below_min_lot"] == 1
    assert s["above_max_lot"] == 1
    assert s["accepted"] == 1


def test_risk_summary_empty_run_is_all_zero():
    r = bv.simulate_portfolio([], FLAT, 10_000, 1.0, 3, 1000.0, lot_spec=SPEC)
    s = r.risk_summary()
    assert s == {"accepted": 0, "intended_risk": 0.0, "price_risk": 0.0,
                 "cost_risk": 0.0, "intended_minus_price": 0.0,
                 "below_min_lot": 0, "above_max_lot": 0,
                 "gap_stop_exits": 0, "gap_loss": 0.0}


# ── 3. Rejected trades consume no capacity, exposure or cash ────────────────

def test_rejected_trade_leaves_cash_and_balance_identical():
    good = _c(2, 10, 12, dist=2.0, gross=1.0, ec=0.1, xc=0.1)
    base = bv.simulate_portfolio([good], FLAT, 10_000, 1.0, 1, 1000.0, lot_spec=SPEC)
    tiny = _c(1, 2, 4, dist=1000.0, gross=5.0, ec=0.1, xc=0.1)   # rejected BELOW_MIN_LOT
    with_rej = bv.simulate_portfolio([tiny, good], FLAT, 10_000, 1.0, 1, 1000.0,
                                     lot_spec=SPEC)
    assert with_rej.rejections == {"BELOW_MIN_LOT": 1}
    assert with_rej.final_balance == pytest.approx(base.final_balance)
    assert with_rej.entry_cost_usd == pytest.approx(base.entry_cost_usd)
    assert with_rej.exit_cost_usd == pytest.approx(base.exit_cost_usd)
    assert with_rej.max_drawdown_usd == pytest.approx(base.max_drawdown_usd)


def test_rejected_trade_does_not_block_capacity_for_a_later_trade():
    # max_concurrent=1: the rejected trade overlaps the later one but must not occupy the slot.
    rej = _c(1, 2, 8, dist=1000.0)
    ok = _c(2, 3, 5, dist=2.0)
    r = bv.simulate_portfolio([rej, ok], FLAT, 10_000, 1.0, 1, 1000.0, lot_spec=SPEC)
    assert r.rejections == {"BELOW_MIN_LOT": 1}
    assert [b.cid for b in r.accepted] == [2]


# ── 4. Cost audit: spread, slippage, commission charged once per side ───────

def test_per_side_cost_is_half_spread_plus_slippage_plus_commission():
    cm = bv.CostModel(spread=0.30, commission=0.10, slippage=0.10)
    entry, exit_ = cm.per_side()
    assert entry == pytest.approx(0.15 + 0.10 + 0.10)
    assert exit_ == pytest.approx(entry)
    # round trip = spread + 2*slippage + 2*commission (as CostModel documents)
    assert 2 * entry == pytest.approx(0.30 + 2 * 0.10 + 2 * 0.10)


def test_ledger_charges_each_side_once_and_nets_correctly():
    # gross 3.0/unit on 100 units; entry cost 0.2/unit, exit cost 0.2/unit.
    c = _c(1, 2, 4, dist=2.0, gross=3.0, ec=0.2, xc=0.2)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000.0, lot_spec=SPEC)
    b = r.accepted[0]
    assert b.units == pytest.approx(50.0)                 # 0.5 lot * 100
    assert b.gross_usd == pytest.approx(150.0)
    assert b.entry_cost_usd == pytest.approx(10.0)        # 50 * 0.2, once
    assert b.exit_cost_usd == pytest.approx(10.0)         # 50 * 0.2, once
    assert b.net_usd == pytest.approx(130.0)              # gross - entry - exit
    assert r.final_balance == pytest.approx(10_000 + 130.0)
    assert b.cost_risk == pytest.approx(50.0 * 0.4)       # estimate uses same per-unit costs


def test_costs_are_not_double_counted_in_per_trade_ledger_path():
    # Entry and exit costs appear once each in cash; cost_risk is an estimate,
    # not an extra cash debit.
    c = _c(1, 2, 4, dist=2.0, gross=0.0, ec=0.5, xc=0.5)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000.0, lot_spec=SPEC)
    assert r.final_balance == pytest.approx(10_000 - 50 * 0.5 - 50 * 0.5)
