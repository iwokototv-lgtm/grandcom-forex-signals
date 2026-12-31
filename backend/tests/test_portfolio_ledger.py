"""Pure portfolio ledger: caps, priority, equity curve, costs (backtest_validation section 8)."""
import functools
import math

import pytest

import backtest_validation as bv

# Legacy continuous sizing (units = risk / distance). Explicitly identified legacy path;
# production runs must pass lot_spec instead.
_legacy_portfolio = functools.partial(bv.simulate_portfolio, legacy_continuous=True)


def _c(cid, entry, exit_, side="BUY", entry_raw=100.0, stop=None, gross=0.0,
       ec=0.0, xc=0.0, conf=60.0):
    if stop is None:
        stop = entry_raw - 2.0 if side == "BUY" else entry_raw + 2.0
    return bv.Candidate(cid=cid, entry_index=entry, exit_index=exit_, side=side,
                        entry_raw=entry_raw, stop=stop, gross_per_unit=gross,
                        entry_cost=ec, exit_cost=xc, confidence=conf)


FLAT = [100.0] * 50


def test_capacity_cap_rejects_third_overlapping_position():
    cands = [_c(1, 2, 10), _c(2, 3, 11), _c(3, 4, 12)]
    r = _legacy_portfolio(cands, FLAT, 10_000, 1.0, max_concurrent=2, max_exposure_pct=1000)
    assert [b.cid for b in r.accepted] == [1, 2]
    assert r.rejections.get("CAPACITY") == 1


def test_capacity_slot_frees_after_exit_and_same_bar_exit_still_occupies():
    # cid 1 exits at bar 5; cid 2 enters at bar 5 -> still occupies the single slot.
    cands = [_c(1, 2, 5), _c(2, 5, 9), _c(3, 6, 9)]
    r = _legacy_portfolio(cands, FLAT, 10_000, 1.0, max_concurrent=1, max_exposure_pct=1000)
    assert [b.cid for b in r.accepted] == [1, 3]
    assert r.rejections == {"CAPACITY": 1}


def test_exposure_cap_rejects_when_notional_exceeds_equity_share():
    # risk 1% of 10000 = 100; stop distance 2 -> units 50; notional 5000 each.
    cands = [_c(1, 2, 10), _c(2, 3, 11)]
    r = _legacy_portfolio(cands, FLAT, 10_000, 1.0, max_concurrent=5, max_exposure_pct=60)
    # cap = 6000 notional; first 5000 fits, second 10000 does not.
    assert [b.cid for b in r.accepted] == [1]
    assert r.rejections == {"EXPOSURE": 1}


def test_priority_earliest_entry_then_confidence():
    cands = [_c(1, 4, 9, conf=50.0), _c(2, 4, 9, conf=75.0), _c(3, 3, 9)]
    r = _legacy_portfolio(cands, FLAT, 10_000, 1.0, max_concurrent=1, max_exposure_pct=1000)
    # entry 3 first (earliest), then at bar 4 the higher-confidence candidate wins.
    assert [b.cid for b in r.accepted] == [3]
    assert sum(r.rejections.values()) == 2


def test_window_filter_ignores_other_split_candidates():
    cands = [_c(1, 2, 5), _c(2, 30, 35)]
    r = _legacy_portfolio(cands, FLAT + [100.0] * 20, 10_000, 1.0, 3, 1000,
                              bar_start=20, bar_end=60)
    assert [b.cid for b in r.accepted] == [2]


def test_worked_equity_example_gross_and_costs():
    # Balance 10000, risk 1% -> risk 100. Stop distance 2 -> units 50.
    # Entry cost 0.20/unit, exit cost 0.20/unit. Gross per unit +3.0.
    # Closes: bar 2 close 100 (entry bar, unrealised 0 after mark? marked at bar 2 close = 100).
    closes = [100.0] * 10
    closes[3] = 101.0   # mark at bar 3: unrealised = 50 * (101-100) = 50
    closes[4] = 102.0   # mark at bar 4: unrealised = 50 * 2 = 100
    c = _c(1, 2, 4, gross=3.0, ec=0.20, xc=0.20)
    r = _legacy_portfolio([c], closes, 10_000, 1.0, 3, 1000)
    b = r.accepted[0]
    assert b.units == pytest.approx(50.0)
    assert b.gross_usd == pytest.approx(150.0)
    assert b.entry_cost_usd == pytest.approx(10.0)
    assert b.exit_cost_usd == pytest.approx(10.0)
    assert b.net_usd == pytest.approx(130.0)
    # Final balance = 10000 - 10 (entry) + 150 - 10 (exit) = 10130.
    assert r.final_balance == pytest.approx(10130.0)
    assert r.net_return_pct == pytest.approx(1.30)
    assert r.gross_usd == pytest.approx(150.0)
    assert r.entry_cost_usd + r.exit_cost_usd == pytest.approx(20.0)
    # Curve: [start] + one value per bar; bar i is curve[i+1] (bar_start=0).
    assert r.equity_curve[0] == 10_000
    assert r.equity_curve[3] == pytest.approx(9990.0)   # bar 2: entry cost only
    assert r.equity_curve[4] == pytest.approx(10040.0)  # bar 3: 9990 + 50 unrealised
    assert r.equity_curve[5] == pytest.approx(10130.0)  # bar 4: exit realised, no open


def test_drawdown_measured_on_unrealised_equity_curve():
    # Long 50 units, price falls 2 points then recovers: MDD from curve, not from closed trades.
    closes = [100.0] * 10
    closes[3] = 98.0      # unrealised -100 at bar 3
    closes[4] = 100.0
    c = _c(1, 2, 5, gross=0.0)
    r = _legacy_portfolio([c], closes, 10_000, 1.0, 3, 1000)
    assert r.max_drawdown_usd == pytest.approx(100.0)
    assert r.max_drawdown_pct == pytest.approx(100.0 / 10_000 * 100)  # peak 10000 -> trough 9900


def test_sizing_uses_available_equity_after_losses():
    # First trade loses 1% of equity; second trade must size from the reduced equity.
    c1 = _c(1, 2, 4, gross=-2.0)            # units 50 -> loss 100 -> equity 9900
    c2 = _c(2, 6, 8, gross=0.0)
    r = _legacy_portfolio([c1, c2], [100.0] * 12, 10_000, 1.0, 1, 1000)
    u1 = r.accepted[0].units
    u2 = r.accepted[1].units
    assert u1 == pytest.approx(50.0)
    assert u2 == pytest.approx(9900 * 0.01 / 2.0)  # 49.5


def test_no_double_counted_capital_when_positions_overlap():
    # Two overlapping trades at the cap of 1 exposure share equity once: the second is rejected.
    c1 = _c(1, 2, 8, gross=1.0)
    c2 = _c(2, 3, 8, gross=1.0)
    r = _legacy_portfolio([c1, c2], [100.0] * 12, 10_000, 1.0, 5, 60)
    assert [b.cid for b in r.accepted] == [1]
    assert r.rejections.get("EXPOSURE") == 1
    assert r.final_balance == pytest.approx(10_000 + 50.0)


def test_candidate_exit_beyond_window_is_error():
    with pytest.raises(ValueError):
        _legacy_portfolio([_c(1, 2, 20)], [100.0] * 10, 10_000, 1.0, 3, 1000)


def test_short_side_mark_sign():
    closes = [100.0] * 10
    closes[3] = 99.0  # short gains 1 per unit
    c = _c(1, 2, 4, side="SELL", entry_raw=100.0, stop=102.0, gross=2.0)
    r = _legacy_portfolio([c], closes, 10_000, 1.0, 3, 1000)
    assert r.equity_curve[4] == pytest.approx(10_000 + 50.0)  # bar 3 = curve[4]: +50 unrealised
