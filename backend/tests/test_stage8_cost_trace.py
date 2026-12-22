"""Stage 8 C: independently calculated cost example for XAUUSD and XAUEUR.

Hand arithmetic (not produced by the code under test):
  per side  = spread/2 + slippage + commission
  XAUUSD: 0.30/2 + 0.10 + 0.10 = 0.35 per side, round trip 0.70 price units per unit
  XAUEUR: 0.35/2 + 0.12 + 0.10 = 0.395 per side, round trip 0.79 price units per unit
  Sizing: risk 1% of 10000 = 100 account units, stop distance 10.0 price units,
          contract size 100, so raw lots = 100 / (10 * 100) = 0.1 lots = 10 units.
  Full +20 move: gross = 10 units * 20 = 200.
  50/50 partial at +10 then +20: gross = 5*10 + 5*20 = 150.
  Exit cost fractions sum to 1, so partial and full cost the same.
"""
import pytest

import backtest_validation as bv
from backtest_production_signal import LOT_SPECS

CASES = {
    # symbol: (spread, commission, slippage, per_side, round_trip, full_net, partial_net, eur)
    "XAUUSD": (0.30, 0.10, 0.10, 0.35, 0.70, 193.00, 143.00),
    "XAUEUR": (0.35, 0.10, 0.12, 0.395, 0.79, 192.10, 142.10),
}


@pytest.mark.parametrize("symbol", ["XAUUSD", "XAUEUR"])
def test_cost_model_units_match_hand_calculation(symbol):
    spread, comm, slip, per_side, rt, _, _ = CASES[symbol]
    cm = bv.CostModel(spread=spread, commission=comm, slippage=slip)
    entry, exit_ = cm.per_side()
    assert entry == pytest.approx(per_side) and exit_ == pytest.approx(per_side)
    assert cm.round_trip_cost() == pytest.approx(rt)


@pytest.mark.parametrize("symbol", ["XAUUSD", "XAUEUR"])
def test_sizing_gives_hand_calculated_lots(symbol):
    lots, reject = bv.size_lots(100.0, 10.0, LOT_SPECS[symbol])
    assert reject is None
    assert lots == pytest.approx(0.1)
    assert lots * LOT_SPECS[symbol].contract_size == pytest.approx(10.0)


@pytest.mark.parametrize("symbol", ["XAUUSD", "XAUEUR"])
def test_full_and_partial_exit_net_match_hand_calculation(symbol):
    spread, comm, slip, per_side, rt, full_net, partial_net = CASES[symbol]
    cm = bv.CostModel(spread=spread, commission=comm, slippage=slip)
    units = 10.0
    entry_cost = cm.per_side()[0] * units

    # full exit at +20
    gross_full = units * 20.0
    exit_full = cm.per_side()[1] * units
    assert gross_full - entry_cost - exit_full == pytest.approx(full_net)

    # 50/50 partial: +10 on half, +20 on half. Exit cost is fraction-weighted per fill.
    gross_part = 0.5 * units * 10.0 + 0.5 * units * 20.0
    exit_part = 0.5 * cm.per_side()[1] * units + 0.5 * cm.per_side()[1] * units
    assert gross_part == pytest.approx(150.0)
    assert gross_part - entry_cost - exit_part == pytest.approx(partial_net)

