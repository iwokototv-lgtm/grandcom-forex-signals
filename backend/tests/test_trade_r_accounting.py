"""Per-trade R and final-exit accounting in the production trade simulator (_simulate_trade).

Reporting only. These tests lock the new accounting fields:
  final_exit, partial_fills, r_net, profitable, accounting_check, exit_verification.
They do not change any trade outcome. Entry is at 100 with ATR 1.0 unless a test says otherwise,
so 1 price unit = 1 ATR. Costs are 0 unless a test says otherwise.

Model under test (per unit of original position):
  R_trade = (sum of partial contributions + final contribution - cost_per_unit) / initial risk per unit
  profitable = final net P&L > 0 (never the exit label)
"""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import backtest_production_signal as bp


def _trade(direction, entry, sl, tp1, tp2, tp3, cost=0.0, atr=1.0):
    return bp.Trade(
        pair="XAUUSD", direction=direction, entry_price=entry,
        entry_time=datetime(2025, 1, 1, tzinfo=timezone.utc),
        sl_price=sl, tp1_price=tp1, tp2_price=tp2, tp3_price=tp3,
        atr_at_entry=atr, cost_per_unit=cost, candle_idx=0, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=cost / 2, exit_cost_per_unit=cost / 2,
        exit_index=None, gross_pnl=0.0, net_pnl=0.0, result="ACTIVE",
    )


def _bars(bars):
    rows = []
    for i, (o, h, l, c) in enumerate(bars):
        rows.append({"datetime": datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=4 * i),
                     "open": o, "high": h, "low": l, "close": c})
    return pd.DataFrame(rows)


def _run(trade, bars):
    df = _bars(bars)
    atr = pd.Series([1.0] * len(df))
    return bp._simulate_trade(trade, df, 0, atr)


BUY_LEVELS = dict(entry=100.0, sl=99.0, tp1=101.0, tp2=102.0, tp3=103.0)
SELL_LEVELS = dict(entry=100.0, sl=101.0, tp1=99.0, tp2=98.0, tp3=97.0)


# ── Stop-loss and gap-through-stop ────────────────────────────────────────────

def test_full_stop_loss_records_final_exit_and_r_minus_one():
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.0, 100.1, 98.5, 99.0)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == 99.0
    assert t.final_exit == {"reason": "LOSS_SL", "price": 99.0, "fraction": 1.0, "pnl_per_unit": -1.0}
    assert t.partial_fills == []
    assert abs(t.r_net - (-1.0)) < 1e-9
    assert t.profitable is False
    assert t.accounting_check["ok"] is True


def test_gap_through_stop_records_actual_gapped_fill_price():
    # Bar 1 opens at 98.0, below the 99.0 stop. The fill is the open, not the stop.
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (98.0, 98.2, 97.5, 97.8)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == 98.0
    assert t.final_exit["price"] == 98.0
    assert t.final_exit["pnl_per_unit"] == pytest.approx(-2.0)
    assert t.r_net == pytest.approx(-2.0)
    assert t.accounting_check["ok"] is True


# ── TP1 followed by breakeven exit ────────────────────────────────────────────

def test_tp1_then_breakeven_exit_records_partial_and_final_leg():
    # Bar 1 touches TP1 (101) and sets breakeven at 100. Bar 2 returns to 100.
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (100.5, 100.6, 99.9, 100.0)])
    assert t.result == "BE_EXIT"
    assert t.be_activated is True
    assert t.partial_fills == [{"level": "TP1", "fraction": 0.5, "price": 101.0, "pnl_per_unit": 1.0}]
    assert t.final_exit["reason"] == "BE_EXIT"
    assert t.final_exit["price"] == 100.0
    assert t.final_exit["fraction"] == pytest.approx(0.5)
    assert t.final_exit["pnl_per_unit"] == pytest.approx(0.0)
    assert t.r_net == pytest.approx(0.5)            # 0.5 * 1.0 from TP1, final leg 0
    assert t.profitable is True


# ── TP1 followed by trailing exit ─────────────────────────────────────────────

def test_tp1_then_trailing_exit_records_trailed_stop_price():
    # Bar 1: TP1 hit, breakeven at 100, trailing active.
    # Bar 2: close 101.5 lifts the trailing stop to 100.5 (close - 1 ATR).
    # Bar 3: low 100.2 breaks the 100.5 trailing stop; fill is the stop (open 101.4 is above it).
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (101.0, 101.6, 100.8, 101.5),
              (101.4, 101.5, 100.2, 100.4)])
    assert t.result == "BE_EXIT"
    assert t.exit_price == pytest.approx(100.5)
    assert t.final_exit["price"] == pytest.approx(100.5)
    assert t.final_exit["fraction"] == pytest.approx(0.5)
    # Partial 0.5 * 1.0 = 0.5; final 0.5 * (100.5 - 100) = 0.25; total 0.75.
    assert t.r_net == pytest.approx(0.75)
    assert t.accounting_check["ok"] is True


# ── TP1, TP2, TP3 completion ─────────────────────────────────────────────────

def test_full_ladder_tp1_tp2_tp3_records_three_fills_and_final():
    # After TP2 close 102, trailing stop is 101; lows stay above it so only TP3 exits.
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (101.0, 102.2, 101.5, 102.0),
              (102.0, 103.2, 101.5, 103.0)])
    assert t.result == "WIN_TP3"
    assert [f["level"] for f in t.partial_fills] == ["TP1", "TP2"]
    assert [f["fraction"] for f in t.partial_fills] == [0.5, 0.3]
    assert t.final_exit["reason"] == "WIN_TP3"
    assert t.final_exit["fraction"] == pytest.approx(0.2)
    assert t.final_exit["pnl_per_unit"] == pytest.approx(3.0)
    # 0.5 * 1 + 0.3 * 2 + 0.2 * 3 = 1.7
    assert t.r_net == pytest.approx(1.7)
    assert t.profitable is True
    assert t.accounting_check["ok"] is True
    assert t.accounting_check["fractions_ok"] is True


# ── Timeout after partial exits ──────────────────────────────────────────────

def test_timeout_after_tp1_records_timeout_close_as_final_leg():
    # Bar 1 hits TP1, breakeven set at 100. Bars then drift; the last bar close is 100.8.
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (100.8, 100.9, 100.6, 100.8)])
    assert t.result == "TIMEOUT"
    assert t.exit_price == pytest.approx(100.8)
    assert t.final_exit["reason"] == "TIMEOUT"
    assert t.final_exit["fraction"] == pytest.approx(0.5)
    # 0.5 * 1.0 + 0.5 * 0.8 = 0.9
    assert t.r_net == pytest.approx(0.9)
    assert t.accounting_check["ok"] is True


# ── BUY / SELL symmetry ──────────────────────────────────────────────────────

def test_sell_mirror_of_buy_full_ladder_gives_same_r():
    buy = _run(_trade("BUY", **BUY_LEVELS),
               [(100.0, 100.2, 99.8, 100.0),
                (100.5, 101.2, 100.5, 101.0),
                (101.0, 102.2, 101.5, 102.0),
                (102.0, 103.2, 101.5, 103.0)])
    sell = _run(_trade("SELL", **SELL_LEVELS),
                [(100.0, 100.2, 99.8, 100.0),
                 (99.5, 99.5, 98.8, 99.0),
                 (98.5, 98.5, 97.8, 98.0),
                 (98.0, 98.2, 96.8, 97.0)])
    assert sell.result == buy.result == "WIN_TP3"
    assert sell.r_net == pytest.approx(buy.r_net)
    assert sell.final_exit["pnl_per_unit"] == pytest.approx(buy.final_exit["pnl_per_unit"])
    assert [f["pnl_per_unit"] for f in sell.partial_fills] == \
        [f["pnl_per_unit"] for f in buy.partial_fills]


def test_sell_stop_loss_is_negative_r_like_buy():
    t = _run(_trade("SELL", **SELL_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.0, 101.5, 99.9, 101.0)])
    assert t.result == "LOSS_SL"
    assert t.final_exit["pnl_per_unit"] == pytest.approx(-1.0)
    assert t.r_net == pytest.approx(-1.0)


# ── Costs deducted exactly once ──────────────────────────────────────────────

def test_costs_are_deducted_once_from_final_net():
    t = _run(_trade("BUY", **BUY_LEVELS, cost=0.2),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (101.0, 102.2, 101.5, 102.0),
              (102.0, 103.2, 101.5, 103.0)])
    assert t.gross_pnl == pytest.approx(1.7)
    assert t.net_pnl == pytest.approx(1.5)               # one deduction of 0.2
    assert t.r_net == pytest.approx(1.5)                 # (1.7 - 0.2) / 1.0
    assert t.accounting_check["net_ok"] is True


def test_cost_can_flip_profitability_without_changing_label():
    # Breakeven exit: gross 0.5 from TP1 only. Cost 0.6 makes net negative.
    t = _run(_trade("BUY", **BUY_LEVELS, cost=0.6),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (100.5, 100.6, 99.9, 100.0)])
    assert t.result == "BE_EXIT"
    assert t.gross_pnl == pytest.approx(0.5)
    assert t.net_pnl == pytest.approx(-0.1)
    assert t.profitable is False
    assert t.r_net == pytest.approx(-0.1)


# ── Reconciliation ───────────────────────────────────────────────────────────

def test_partial_fill_contributions_match_partial_pnl_and_fractions_sum_to_one():
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (101.0, 102.2, 100.5, 102.0),
              (102.0, 103.2, 100.5, 103.0)])
    contrib = sum(f["pnl_per_unit"] * f["fraction"] for f in t.partial_fills)
    assert abs(contrib - t.partial_pnl) <= bp.ACCOUNTING_TOL
    total_frac = sum(f["fraction"] for f in t.partial_fills) + t.final_exit["fraction"]
    assert abs(total_frac - 1.0) <= bp.ACCOUNTING_TOL
    assert t.accounting_check["partial_pnl_ok"] is True
    assert t.accounting_check["fractions_ok"] is True


def test_finalise_refuses_missing_final_exit():
    t = _trade("BUY", **BUY_LEVELS)
    with pytest.raises(ValueError):
        bp._finalise_accounting(t)


# ── Exit-multiplier verification ─────────────────────────────────────────────

CFG = {"decimals": 2, "atr_sl": 1.5, "atr_tp1": 0.5, "atr_tp2": 1.0, "atr_tp3": 1.5}


def _levels_at_atr(atr):
    # Prices built with the CFG multipliers, entry 100.
    return dict(entry=100.0, sl=round(100 - 1.5 * atr, 2), tp1=round(100 + 0.5 * atr, 2),
                tp2=round(100 + 1.0 * atr, 2), tp3=round(100 + 1.5 * atr, 2))


def test_correct_multipliers_verify_ok():
    lv = _levels_at_atr(2.0)
    t = _trade("BUY", lv["entry"], lv["sl"], lv["tp1"], lv["tp2"], lv["tp3"], atr=2.0)
    v = bp.verify_exit_multipliers(t, CFG)
    assert v["ok"] is True
    assert all(v["per_level_ok"].values())


def test_deliberately_wrong_stop_multiplier_fails_verification():
    lv = _levels_at_atr(2.0)                       # built with atr_sl 1.5
    t = _trade("BUY", lv["entry"], lv["sl"], lv["tp1"], lv["tp2"], lv["tp3"], atr=2.0)
    wrong = dict(CFG, atr_sl=2.5)                  # config claims 2.5
    v = bp.verify_exit_multipliers(t, wrong)
    assert v["ok"] is False
    assert v["per_level_ok"]["sl"] is False
    assert v["per_level_ok"]["tp1"] is True


def test_zero_configured_multiplier_fails_verification():
    t = _trade("SELL", 100.0, 103.0, 99.0, 98.0, 97.0, atr=2.0)
    v = bp.verify_exit_multipliers(t, dict(CFG, atr_tp2=0.0))
    assert v["ok"] is False
    assert v["per_level_ok"]["tp2"] is False


def test_sell_multipliers_verify_ok():
    t = _trade("SELL", 100.0, 103.0, 99.0, 98.0, 97.0, atr=2.0)
    assert bp.verify_exit_multipliers(t, CFG)["ok"] is True


# ── Stop distance is taken from the initial stop, not the moved stop ─────────

def test_sl_price_initial_survives_breakeven_move():
    t = _run(_trade("BUY", **BUY_LEVELS),
             [(100.0, 100.2, 99.8, 100.0),
              (100.5, 101.2, 100.5, 101.0),
              (100.5, 100.6, 99.9, 100.0)])
    assert t.sl_price_initial == 99.0
    assert t.current_sl == 100.0                  # breakeven stop after TP1; bar 2 close 100 does not trail
    assert t.initial_risk_per_unit == pytest.approx(1.0)
