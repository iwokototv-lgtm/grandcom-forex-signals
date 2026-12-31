"""Gap-through-target fill behaviour in the production trade simulator (_simulate_trade).

Current rule (unchanged by this file): a target is filled at the target price on the bar
where it is touched, even when that bar opened beyond the target. The stop is filled at the
bar open when the bar gaps through it (stop_fill_price). When a bar touches both the stop and
a target, the stop is checked first.

EXECUTION ASSUMPTION (decided, not optimistic): a target fill at the target price is the less
favourable fill when the bar gaps through the target. For a long gapped above TP, the open is
higher, so filling at the target gives up the gap. For a short gapped below TP, the open is lower,
so the same holds. The rule is kept deliberately; switching to the open would be optimistic.
These six tests lock this behaviour in.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd

import backtest_production_signal as bp


def _trade(direction, entry, sl, tp1, tp2, tp3):
    return bp.Trade(
        pair="XAUUSD", direction=direction, entry_price=entry,
        entry_time=datetime(2025, 1, 1, tzinfo=timezone.utc),
        sl_price=sl, tp1_price=tp1, tp2_price=tp2, tp3_price=tp3,
        atr_at_entry=1.0, cost_per_unit=0.0, candle_idx=0, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.0, exit_cost_per_unit=0.0,
        exit_index=None, gross_pnl=0.0, net_pnl=0.0, result="ACTIVE",
    )


def _bars(bars):
    """bars: list of (open, high, low, close); row 0 is the entry bar, simulation starts at row 1."""
    rows = []
    for i, (o, h, l, c) in enumerate(bars):
        rows.append({"datetime": datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(hours=4 * i),
                     "open": o, "high": h, "low": l, "close": c})
    return pd.DataFrame(rows)


def _run(trade, bars):
    df = _bars(bars)
    atr = pd.Series([1.0] * len(df))
    return bp._simulate_trade(trade, df, 0, atr)


def test_buy_gap_above_all_targets_fills_each_target_at_target_price():
    # Long 100, stop 99, targets 102/103/104. Bar 1 opens at 105, above every target.
    t = _run(_trade("BUY", 100.0, 99.0, 102.0, 103.0, 104.0),
             [(100.0, 100.5, 99.5, 100.0),
              (105.0, 106.0, 104.5, 105.5)])
    assert t.result == "WIN_TP3"
    assert t.exit_price == 104.0            # TP3 filled at its target, not at the 105 open
    # 0.5 at 102 + 0.3 at 103 + 0.2 at 104 = 0.5*2 + 0.3*3 + 0.2*4 = 2.7
    assert abs(t.gross_pnl - 2.7) < 1e-9


def test_sell_gap_below_all_targets_fills_each_target_at_target_price():
    # Short 100, stop 101, targets 98/97/96. Bar 1 opens at 95, below every target.
    t = _run(_trade("SELL", 100.0, 101.0, 98.0, 97.0, 96.0),
             [(100.0, 100.5, 99.5, 100.0),
              (95.0, 95.5, 94.0, 94.5)])
    assert t.result == "WIN_TP3"
    assert t.exit_price == 96.0
    assert abs(t.gross_pnl - 2.7) < 1e-9


def test_buy_gap_below_stop_fills_at_open_not_stop():
    # Long 100, stop 99. Bar 1 opens at 98, already through the stop.
    t = _run(_trade("BUY", 100.0, 99.0, 102.0, 103.0, 104.0),
             [(100.0, 100.5, 99.5, 100.0),
              (98.0, 103.0, 97.0, 97.5)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == 98.0
    assert abs(t.gross_pnl - (-2.0)) < 1e-9


def test_sell_gap_above_stop_fills_at_open_not_stop():
    # Short 100, stop 101. Bar 1 opens at 102, already through the stop.
    t = _run(_trade("SELL", 100.0, 101.0, 98.0, 97.0, 96.0),
             [(100.0, 100.5, 99.5, 100.0),
              (102.0, 103.0, 97.0, 102.5)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == 102.0
    assert abs(t.gross_pnl - (-2.0)) < 1e-9


def test_stop_checked_first_when_bar_touches_stop_and_target():
    # Long 100, stop 99, TP1 102. Bar 1 opens at 100 and touches both 98.5 (stop) and 102.5 (target).
    t = _run(_trade("BUY", 100.0, 99.0, 102.0, 103.0, 104.0),
             [(100.0, 100.5, 99.5, 100.0),
              (100.0, 102.5, 98.5, 100.0)])
    assert t.result == "LOSS_SL"
    assert t.exit_price == 99.0             # stop, not the target
    assert abs(t.gross_pnl - (-1.0)) < 1e-9
    assert t.tp1_hit is False


def test_target_touch_without_stop_fills_at_target_not_at_high():
    # Long 100, stop 99, TP1 102. Bar 1 opens at 100 and reaches 102.5, only TP1 is reached on that bar.
    t = _run(_trade("BUY", 100.0, 99.0, 102.0, 103.0, 104.0),
             [(100.0, 100.5, 99.5, 100.0),
              (100.0, 102.5, 99.8, 101.0),
              (101.0, 101.5, 100.5, 101.0)])
    assert t.tp1_hit is True
    assert abs(t.partial_pnl - 1.0) < 1e-9  # 0.5 of position at 102, 2 points above entry
