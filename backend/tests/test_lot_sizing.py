"""
Lot sizing with a broker LotSpec (backtest_validation.size_lots / simulate_portfolio).

PROVISIONAL: contract_size 100 is a USER-REPORTED MT5 value; the unit is UNCONFIRMED.
Tests treat it as a number only. They do not assert troy ounces.
Currency: lot sizing works in the instrument's quote currency. No FX conversion.
"""
import pytest

import backtest_validation as bv

SPEC = bv.LotSpec(symbol="XAU/USD", quote_ccy="USD", contract_size=100.0,
                  min_lot=0.01, lot_step=0.01, max_lot=100.0, provisional=True)


def _c(cid, entry, exit_, side="BUY", entry_raw=100.0, dist=1.0, gross=0.0,
       ec=0.0, xc=0.0, conf=60.0):
    stop = entry_raw - dist if side == "BUY" else entry_raw + dist
    return bv.Candidate(cid=cid, entry_index=entry, exit_index=exit_, side=side,
                        entry_raw=entry_raw, stop=stop, gross_per_unit=gross,
                        entry_cost=ec, exit_cost=xc, confidence=conf)


FLAT = [100.0] * 30


# ── size_lots: pure function ────────────────────────────────────────────────

def test_lots_are_intended_risk_over_distance_times_contract_size():
    # risk 100, dist 2.0, contract 100 -> raw 0.5 lots exactly.
    lots, why = bv.size_lots(100.0, 2.0, SPEC)
    assert why is None
    assert lots == pytest.approx(0.50)


def test_rounds_down_never_up_to_lot_step():
    # raw = 100 / (1.0 * 100) = 1.0 lot; use dist so raw = 0.2345 -> 0.23 (not 0.24)
    raw_target = 0.2345
    dist = 100.0 / (raw_target * 100.0)
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why is None
    assert lots == pytest.approx(0.23)


def test_exact_lot_step_value_is_kept_not_reduced():
    # raw exactly 0.37 lots must stay 0.37 (floating point must not drop it to 0.36).
    dist = 100.0 / (0.37 * 100.0)
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why is None
    assert lots == pytest.approx(0.37)


def test_exact_minimum_lot_is_accepted():
    dist = 100.0 / (0.01 * 100.0)  # raw exactly 0.01
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why is None
    assert lots == pytest.approx(0.01)


def test_below_minimum_is_rejected_as_below_min_lot():
    dist = 100.0 / (0.009 * 100.0)  # raw 0.009 rounds down to 0
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why == "BELOW_MIN_LOT"
    assert lots == 0.0


def test_exact_maximum_lot_is_accepted():
    dist = 100.0 / (100.0 * 100.0)  # raw = 100 / (0.01 * 100) = 100 lots exactly
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why is None
    assert lots == pytest.approx(100.0)


def test_above_maximum_is_rejected_as_above_max_lot():
    dist = 100.0 / (101.0 * 100.0)  # raw 101 lots
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why == "ABOVE_MAX_LOT"
    assert lots == 0.0


def test_raw_just_above_max_that_rounds_down_to_100_is_accepted_at_100():
    # raw 100.004 rounds down to 100.00 lots: accepted, risk not exceeded.
    dist = 100.0 / (100.004 * 100.0)
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why is None
    assert lots == pytest.approx(100.0)


def test_raw_100_point_99_is_100_point_99_lots_and_rejected_above_max():
    # 100.99 lots at 0.01 step is 100.99 > max 100: rejected, not rounded to 100.
    dist = 100.0 / (100.99 * 100.0)
    lots, why = bv.size_lots(100.0, dist, SPEC)
    assert why == "ABOVE_MAX_LOT"
    assert lots == 0.0


def test_zero_distance_or_zero_risk_is_size_reject():
    assert bv.size_lots(100.0, 0.0, SPEC) == (0.0, "SIZE")
    assert bv.size_lots(0.0, 1.0, SPEC) == (0.0, "SIZE")


# ── simulate_portfolio with LotSpec ─────────────────────────────────────────

def test_ledger_units_are_lots_times_contract_size():
    # balance 10000, risk 1% = 100, dist 2 -> raw 0.5 lots -> units 50 (lots*100).
    c = _c(1, 2, 4, dist=2.0, gross=0.0)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000, lot_spec=SPEC)
    b = r.accepted[0]
    assert b.lots == pytest.approx(0.5)
    assert b.units == pytest.approx(50.0)


def test_booked_risk_fields_intended_price_and_cost():
    # intended 100; dist 2 -> lots 0.5 -> price risk 0.5*100*2 = 100 exactly.
    # costs 0.20 entry + 0.20 exit per unit on 50 units -> cost risk 20.
    c = _c(1, 2, 4, dist=2.0, ec=0.20, xc=0.20)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000, lot_spec=SPEC)
    b = r.accepted[0]
    assert b.intended_risk == pytest.approx(100.0)
    assert b.price_risk == pytest.approx(100.0)
    assert b.cost_risk == pytest.approx(20.0)


def test_actual_price_risk_after_rounding_never_exceeds_intended():
    # raw 0.2345 lots -> 0.23. Actual price risk = 0.23*100*dist < intended 100.
    dist = 100.0 / (0.2345 * 100.0)
    c = _c(1, 2, 4, dist=dist)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000, lot_spec=SPEC)
    b = r.accepted[0]
    assert b.lots == pytest.approx(0.23)
    assert b.price_risk <= b.intended_risk + 1e-9
    assert b.price_risk == pytest.approx(0.23 * 100.0 * dist)


def test_below_min_trade_is_rejected_and_reason_counted():
    dist = 100.0 / (0.005 * 100.0)  # raw 0.005 -> 0 lots
    c = _c(1, 2, 4, dist=dist)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000, lot_spec=SPEC)
    assert r.accepted == []
    assert r.rejections.get("BELOW_MIN_LOT") == 1


def test_above_max_trade_is_rejected_and_reason_counted():
    dist = 100.0 / (150.0 * 100.0)  # raw 150 lots
    c = _c(1, 2, 4, dist=dist)
    r = bv.simulate_portfolio([c], FLAT, 10_000_000, 1.0, 3, 10_000, lot_spec=SPEC)
    assert r.accepted == []
    assert r.rejections.get("ABOVE_MAX_LOT") == 1


def test_rejected_trade_does_not_consume_capacity_or_exposure():
    # first candidate rejected (below min), second accepted in same bar.
    bad = _c(1, 2, 4, dist=100.0 / (0.005 * 100.0))
    good = _c(2, 2, 4, dist=2.0, conf=50.0)
    r = bv.simulate_portfolio([bad, good], FLAT, 10_000, 1.0, 1, 1000, lot_spec=SPEC)
    assert [b.cid for b in r.accepted] == [2]
    assert r.rejections == {"BELOW_MIN_LOT": 1}


def test_legacy_continuous_sizing_still_default_and_lots_zero():
    c = _c(1, 2, 4, dist=2.0)
    r = bv.simulate_portfolio([c], FLAT, 10_000, 1.0, 3, 1000, legacy_continuous=True)
    b = r.accepted[0]
    assert b.units == pytest.approx(50.0)
    assert b.lots == 0.0
