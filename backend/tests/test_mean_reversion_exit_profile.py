"""
Synthetic tests for the research-only exit profiles (ml_engine/mean_reversion_exit_profile.py).

Every exit path is driven through the production per-trade simulator bp._simulate_trade, the same
harness used by tests/test_gap_through_target.py. ATR is fixed at 1.0 so levels are in ATR units.
Entry is 100.0 on row 0. Simulation starts at row 1.

Partial sizes 0.50 / 0.30 / 0.20. Initial risk per unit = atr_sl = 1.5 price points.
Expected gross values are hand-computed in the test comments. They are synthetic checks of logic,
not evidence of a trading edge.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import backtest_production_signal as bp
from ml_engine import mean_reversion_exit_profile as mep

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)
TOL = 1e-9


def _trade(direction, entry, profile, cost=0.0, atr=1.0):
    sl, tp1, tp2, tp3 = mep.tp_prices(direction, entry, atr, profile)
    return bp.Trade(
        pair="XAUUSD", direction=direction, entry_price=entry, entry_time=T0,
        sl_price=sl, tp1_price=tp1, tp2_price=tp2, tp3_price=tp3,
        atr_at_entry=atr, cost_per_unit=cost, candle_idx=0, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=cost / 2, exit_cost_per_unit=cost / 2,
        exit_index=None, gross_pnl=0.0, net_pnl=0.0, result="ACTIVE",
    )


def _bars(rows, pad_close=None, pad_len=0):
    """rows: list of (open, high, low, close) starting at row 0 (entry bar)."""
    data = list(rows)
    if pad_len:
        data += [(pad_close, pad_close + 0.2, pad_close - 0.2, pad_close)] * pad_len
    frame = []
    for i, (o, h, l, c) in enumerate(data):
        frame.append({"datetime": T0 + timedelta(hours=4 * i),
                      "open": o, "high": h, "low": l, "close": c})
    return pd.DataFrame(frame)


def _run(trade, rows, pad_close=None, pad_len=0):
    df = _bars(rows, pad_close, pad_len)
    atr = pd.Series([1.0] * len(df))
    return bp._simulate_trade(trade, df, 0, atr)


ENTRY_BAR = (100.0, 100.2, 99.8, 100.0)
BASE = mep.resolve("baseline")
TP3 = mep.resolve("tp3_2r")


# ---------------------------------------------------------------------------
# Profile resolution and level arithmetic
# ---------------------------------------------------------------------------

def test_default_profile_is_baseline_and_unknown_name_rejected():
    assert mep.resolve(None) is BASE
    assert mep.resolve("baseline") is BASE
    with pytest.raises(ValueError):
        mep.resolve("does_not_exist")


def test_baseline_levels_match_production_arithmetic_buy_and_sell():
    # Production: BUY sl = entry - 1.5 ATR, tp = entry + k ATR; SELL mirrored.
    assert mep.tp_prices("BUY", 100.0, 1.0, BASE) == (98.5, 100.5, 101.0, 101.5)
    assert mep.tp_prices("SELL", 100.0, 1.0, BASE) == (101.5, 99.5, 99.0, 98.5)


def test_tp3_2r_changes_only_the_final_target():
    assert (TP3.atr_sl, TP3.atr_tp1, TP3.atr_tp2) == (BASE.atr_sl, BASE.atr_tp1, BASE.atr_tp2)
    assert TP3.atr_tp3 == 3.0
    sl_b, t1_b, t2_b, _ = mep.tp_prices("BUY", 100.0, 1.0, BASE)
    sl_t, t1_t, t2_t, t3_t = mep.tp_prices("BUY", 100.0, 1.0, TP3)
    assert (sl_b, t1_b, t2_b) == (sl_t, t1_t, t2_t)
    assert t3_t == 103.0


def test_tp_prices_rejects_bad_direction():
    with pytest.raises(ValueError):
        mep.tp_prices("LONG", 100.0, 1.0, BASE)


# ---------------------------------------------------------------------------
# Payoff ladder and expectancy (theoretical, gross and cost-adjusted)
# ---------------------------------------------------------------------------

def test_baseline_ladder_values_in_atr_and_r():
    rows = {r["sequence"]: r for r in mep.ladder(BASE)}
    assert rows["SL (stop before TP1)"]["gross_atr"] == pytest.approx(-1.5)
    assert rows["SL (stop before TP1)"]["gross_r"] == pytest.approx(-1.0)
    assert rows["TP1 then stop at entry (BE)"]["gross_atr"] == pytest.approx(0.25)
    assert rows["TP1, TP2 then stop at entry"]["gross_atr"] == pytest.approx(0.55)
    assert rows["TP1, TP2, TP3 (all targets)"]["gross_atr"] == pytest.approx(0.85)
    assert rows["TP1, TP2, TP3 (all targets)"]["gross_r"] == pytest.approx(0.85 / 1.5)


def test_tp3_2r_ladder_all_targets_is_1_15_atr():
    rows = {r["sequence"]: r for r in mep.ladder(TP3)}
    # 0.5*0.5 + 0.3*1.0 + 0.2*3.0 = 0.25 + 0.30 + 0.60 = 1.15 ATR = 0.7667 R
    assert rows["TP1, TP2, TP3 (all targets)"]["gross_atr"] == pytest.approx(1.15)
    assert rows["TP1, TP2, TP3 (all targets)"]["gross_r"] == pytest.approx(1.15 / 1.5)


def test_expectancy_uses_full_distribution_and_cost():
    dist = {"SL (stop before TP1)": 0.5, "TP1 then stop at entry (BE)": 0.2,
            "TP1, TP2 then stop at entry": 0.1, "TP1, TP2, TP3 (all targets)": 0.2}
    gross = 0.5 * -1.0 + 0.2 * (0.25 / 1.5) + 0.1 * (0.55 / 1.5) + 0.2 * (0.85 / 1.5)
    assert mep.expectancy_r(dist, BASE) == pytest.approx(gross)
    assert mep.expectancy_r(dist, BASE, cost_r=0.1) == pytest.approx(gross - 0.1)


def test_expectancy_rejects_bad_distribution():
    with pytest.raises(ValueError):
        mep.expectancy_r({"SL (stop before TP1)": 0.6}, BASE)
    with pytest.raises(ValueError):
        mep.expectancy_r({"nope": 1.0}, BASE)


# ---------------------------------------------------------------------------
# Exit sequences through the production simulator (BUY), baseline profile
# ---------------------------------------------------------------------------

def test_full_stop_loss_buy():
    # Stop 98.5. Bar 1 low 98.0 touches it, open 99.0 is above the stop, so fill at 98.5.
    t = _run(_trade("BUY", 100.0, BASE), [ENTRY_BAR, (99.0, 99.5, 98.0, 98.2)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == pytest.approx(98.5)
    assert t.gross_pnl == pytest.approx(-1.5)           # -1.5 ATR = -1.0R
    assert t.tp1_hit is False and t.be_activated is False


def test_tp1_then_stop_at_entry_is_break_even_exit():
    # Bar 1 reaches TP1 (100.5) and BE. Trail (close 100.0 - 1.0 = 99.0) does not lift the stop.
    # Bar 2 opens 100.2 and trades down to 99.9, so it stops at entry (100.0).
    t = _run(_trade("BUY", 100.0, BASE), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.0),
        (100.2, 100.4, 99.9, 100.1),
    ])
    assert t.tp1_hit is True and t.tp2_hit is False
    assert t.result == "BE_EXIT"
    assert t.exit_price == pytest.approx(100.0)
    assert t.gross_pnl == pytest.approx(0.25)           # 0.5 * 0.5 ATR, runner closed at 0
    assert t.gross_pnl / 1.5 == pytest.approx(1 / 6)


def test_tp1_tp2_then_break_even_exit():
    # Bar 1 reaches TP1 (100.5), bar 2 reaches TP2 (101.0) and closes 101.0 so trail is 100.0 (no move
    # above the entry stop). Bar 3 trades down to 99.9 and stops the 20 % runner at 100.0.
    t = _run(_trade("BUY", 100.0, BASE), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.5),
        (100.5, 101.1, 100.3, 101.0),
        (100.2, 100.4, 99.9, 100.1),
    ])
    assert t.tp2_hit is True and t.tp3_hit is False
    assert t.result == "BE_EXIT"
    assert t.exit_price == pytest.approx(100.0)
    assert t.gross_pnl == pytest.approx(0.25 + 0.30)    # 0.55 ATR
    assert t.gross_pnl / 1.5 == pytest.approx(0.55 / 1.5)


def test_all_targets_reached_baseline():
    t = _run(_trade("BUY", 100.0, BASE), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.5),
        (100.5, 101.1, 100.3, 101.0),
        (101.0, 101.6, 100.8, 101.5),
    ])
    assert t.result == "WIN_TP3"
    assert t.tp1_hit and t.tp2_hit and t.tp3_hit
    assert t.gross_pnl == pytest.approx(0.25 + 0.30 + 0.30)   # 0.85 ATR


def test_all_targets_reached_tp3_2r_profile():
    # Same path, but the final target is 103.0. Bar 3 must reach 103.0 to close the runner.
    t = _run(_trade("BUY", 100.0, TP3), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.5),
        (100.5, 101.1, 100.3, 101.0),
        (101.0, 103.2, 100.8, 103.0),
    ])
    assert t.result == "WIN_TP3"
    assert t.gross_pnl == pytest.approx(0.25 + 0.30 + 0.20 * 3.0)   # 1.15 ATR
    assert t.exit_price == pytest.approx(103.0)


def test_timeout_closes_runner_at_close_of_last_candle():
    # No level is touched. The padded bars stay within 99.8 to 100.2. Timeout uses the close of
    # candle entry + TIMEOUT_CANDLES (60). Close 100.1 gives a gross of +0.1 per unit.
    t = _run(_trade("BUY", 100.0, BASE), [ENTRY_BAR], pad_close=100.1, pad_len=70)
    assert t.result == "TIMEOUT"
    assert t.exit_price == pytest.approx(100.1)
    assert t.gross_pnl == pytest.approx(0.1)


def test_gap_through_stop_fills_at_open():
    # Bar 1 opens at 97.0, already through the 98.5 stop. Fill at the open: -3.0 price points = -2.0R.
    t = _run(_trade("BUY", 100.0, BASE), [ENTRY_BAR, (97.0, 97.5, 96.5, 97.2)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == pytest.approx(97.0)
    assert t.gross_pnl == pytest.approx(-3.0)


def test_same_candle_stop_and_all_targets_stop_wins():
    # Bar 1 touches the 98.5 stop AND every target (up to 101.5). Stop-first: full stop loss, no partials.
    t = _run(_trade("BUY", 100.0, BASE), [ENTRY_BAR, (100.0, 101.6, 98.0, 100.5)])
    assert t.result == "LOSS_SL"
    assert t.tp1_hit is False
    assert t.gross_pnl == pytest.approx(-1.5)


def test_same_candle_tp1_with_low_at_99_keeps_original_stop_for_that_bar():
    # Bar 1 reaches TP1 with low 99.0. The stop on this bar is still 98.5, so it survives.
    # BE moves the stop to entry only for later bars. Bar 2 then stops at entry.
    t = _run(_trade("BUY", 100.0, BASE), [
        ENTRY_BAR,
        (100.0, 100.6, 99.0, 100.2),
        (100.2, 100.4, 99.9, 100.1),
    ])
    assert t.result == "BE_EXIT"
    assert t.exit_price == pytest.approx(100.0)
    assert t.gross_pnl == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# Mirror (SELL) symmetry for the two break-even paths
# ---------------------------------------------------------------------------

def test_sell_tp1_then_break_even_exit_mirrors_buy():
    # Short 100. Stop 101.5, TP1 99.5. Bar 1 reaches 99.5. Bar 2 rallies to 100.0, so BE stops at 100.
    t = _run(_trade("SELL", 100.0, BASE), [
        ENTRY_BAR,
        (100.0, 100.1, 99.4, 99.6),
        (99.8, 100.0, 99.7, 99.9),
    ])
    assert t.result == "BE_EXIT"
    assert t.exit_price == pytest.approx(100.0)
    assert t.gross_pnl == pytest.approx(0.25)


def test_sell_gap_through_stop_fills_at_open():
    t = _run(_trade("SELL", 100.0, BASE), [ENTRY_BAR, (103.0, 103.5, 102.8, 103.2)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == pytest.approx(103.0)
    assert t.gross_pnl == pytest.approx(-3.0)


# ---------------------------------------------------------------------------
# Costs, net R and per-fill accounting compatibility
# ---------------------------------------------------------------------------

def test_costs_reduce_net_and_r_net_per_fill_check_passes():
    # Round-trip cost 0.2 price points per unit. Net = gross - cost.
    t = _run(_trade("BUY", 100.0, BASE, cost=0.2), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.5),
        (100.5, 101.1, 100.3, 101.0),
        (101.0, 101.6, 100.8, 101.5),
    ])
    assert t.gross_pnl == pytest.approx(0.85)
    assert t.net_pnl == pytest.approx(0.85 - 0.2)
    assert t.accounting_check["ok"] is True
    assert t.accounting_check["fractions_ok"] is True
    assert t.accounting_check["partial_pnl_ok"] is True
    # r_net = net / initial risk (1.5 price points)
    assert t.r_net == pytest.approx((0.85 - 0.2) / 1.5)


def test_partial_fill_quantities_are_50_30_20():
    t = _run(_trade("BUY", 100.0, BASE), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.5),
        (100.5, 101.1, 100.3, 101.0),
        (101.0, 101.6, 100.8, 101.5),
    ])
    fractions = [f["fraction"] for f in t.partial_fills]
    assert fractions == pytest.approx([0.5, 0.3])
    assert t.partial_pnl == pytest.approx(0.25 + 0.30)


def test_stop_exit_per_fill_check_passes_with_partial_fills():
    t = _run(_trade("BUY", 100.0, BASE, cost=0.1), [
        ENTRY_BAR,
        (100.1, 100.6, 99.9, 100.5),
        (100.2, 100.4, 99.9, 100.1),
    ])
    assert t.accounting_check["ok"] is True
    assert t.accounting_check["fraction_total"] == pytest.approx(1.0)


def test_profile_selection_does_not_change_the_default_path():
    # Regression guard: the baseline profile reproduces the production levels for the same entry.
    sl, tp1, tp2, tp3 = mep.tp_prices("BUY", 2000.0, 2.0, BASE, decimals=2)
    assert (sl, tp1, tp2, tp3) == (1997.0, 2001.0, 2002.0, 2003.0)
