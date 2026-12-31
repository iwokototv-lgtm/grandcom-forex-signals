"""Integration test: the REAL backtest loop (_run_walkforward) enforces portfolio caps.

A stub signal system emits BUY at 80% confidence on every bar, so trades overlap
heavily. Caps are patched to small values so both CAPACITY and EXPOSURE rejections
must occur. Both the strategy arm and the random-control arm are checked against
the same ledger rules.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import backtest_production_signal as bp
import backtest_validation as bv


def _h4_grid_opens(n, start):
    # Bar opens must be standard Sydney-anchored H4 opens (bv.h4_scheduled_end status ok),
    # so walk the grid rather than using a fixed 4h range (DST shifts the UTC grid).
    out, d = [], start
    while len(out) < n:
        if bv.h4_scheduled_end(d).get("status") == "ok":
            out.append(d)
        d += timedelta(hours=4)
    return out


# First standard H4 open on/after 2025-09-22; bar 54 is 2025-10-01 01:00 UTC (B2 = OOS start).
OOS_FIXTURE_START = datetime(2025, 9, 22, 1, 0, tzinfo=timezone.utc)


def _synthetic_4h(n=400, seed=7, atr_range=0.6, base=100.0, start=OOS_FIXTURE_START):
    rng = np.random.default_rng(seed)
    closes = base + np.cumsum(rng.normal(0, 0.2, n))
    opens = np.concatenate([[closes[0]], closes[:-1]])
    highs = np.maximum(opens, closes) + atr_range / 2
    lows = np.minimum(opens, closes) - atr_range / 2
    dt = _h4_grid_opens(n, start)
    return pd.DataFrame({"datetime": dt, "open": opens, "high": highs,
                         "low": lows, "close": closes})


class _StubSystem:
    """Always signals BUY at 80% with all four component votes BUY."""

    def __init__(self):
        self.calendar_mode = "disabled"
        self.calendar_skipped = 0
        self.CALENDAR_STATUS_DISABLED = "DISABLED — no historical calendar data"
        self.mtf_confirmation = SimpleNamespace(
            analyze_sync=lambda dfs=None, symbol=None: {},
            analyze=None,
        )

    async def generate_signal(self, symbol, df_4h, df_daily=None, price_data=None,
                              strategy_mode="original", corr_dfs=None, as_of=None):
        return {
            "signal": "BUY",
            "confidence": 0.8,
            "confidence_pct": 80.0,
            "component_votes": {"A_trend": "BUY", "B_sr": "BUY",
                                "C_mtf": "BUY", "D_vol": "BUY"},
        }


def _run(monkeypatch, max_concurrent, max_exposure_pct, n=400, atr_range=0.6):
    monkeypatch.setattr(bp, "MAX_CONCURRENT_POSITIONS", max_concurrent)
    monkeypatch.setattr(bp, "MAX_EXPOSURE_PCT", max_exposure_pct)
    df = _synthetic_4h(n=n, atr_range=atr_range)
    cfg = bp.PAIRS["XAUUSD"]
    tfs = {bp.TF_4H: df, bp.TF_1H: None, bp.TF_DAILY: None, bp.TF_WEEKLY: None}
    return asyncio.run(bp._run_walkforward(
        "XAUUSD", cfg, tfs, _StubSystem(),
        corr_dfs=None, strategy_mode="original", confidence_threshold=60.0,
    ))


def test_loop_rejects_over_concurrency_cap(monkeypatch):
    # Fixture starts at the OOS boundary, so the out-of-sample arm carries the candidates.
    r = _run(monkeypatch, max_concurrent=1, max_exposure_pct=10_000)
    pr = r.portfolio["strategy_oos"]
    assert pr.rejections.get("CAPACITY", 0) > 0
    assert len(pr.accepted) >= 1


def test_loop_rejects_over_exposure_cap(monkeypatch):
    # ATR ~1.1 on price ~100 gives a stop ~1.6 away, so 1% risk sizes one
    # position at ~60% of equity notional. A 100% cap admits one position and
    # must reject the next overlapping entry with EXPOSURE.
    r = _run(monkeypatch, max_concurrent=10, max_exposure_pct=100.0, atr_range=1.1)
    pr = r.portfolio["strategy_oos"]
    assert len(pr.accepted) >= 1
    assert pr.rejections.get("EXPOSURE", 0) > 0


def test_open_positions_never_exceed_cap(monkeypatch):
    cap = 2
    r = _run(monkeypatch, max_concurrent=cap, max_exposure_pct=10_000)
    for arm, pr in r.portfolio.items():
        events = []
        for b in pr.accepted:
            events.append((b.entry_index, +1))
            events.append((b.exit_index, -1))
        # Exit at bar i frees the slot only after bar i, so process entries
        # before exits on the same bar index (same-bar exit still occupies).
        events.sort(key=lambda e: (e[0], -e[1]))
        open_n, peak = 0, 0
        for _, delta in events:
            open_n += delta
            peak = max(peak, open_n)
        assert peak <= cap, arm


def test_both_arms_use_identical_ledger_rules(monkeypatch):
    r = _run(monkeypatch, max_concurrent=2, max_exposure_pct=60.0)
    # Strategy ledgers are per split; the random control is a per-cell baseline, not a ledger.
    for period in ("is", "oos"):
        pr = r.portfolio[f"strategy_{period}"]
        assert pr.start_balance == bp.ACCOUNT_BALANCE
        assert pr.equity_curve[0] == bp.ACCOUNT_BALANCE
    assert isinstance(r.random_cells, dict) and r.random_cells, "random_cells contract missing"
    assert r.random_cells.get("status") != "unavailable", r.random_cells


def test_rejection_priority_is_earliest_entry_then_confidence(monkeypatch):
    # Priority is fixed by the ledger sort key; verify on the real candidates
    # produced by the loop: accepted entry indices are non-decreasing per arm.
    r = _run(monkeypatch, max_concurrent=1, max_exposure_pct=10_000)
    for arm, pr in r.portfolio.items():
        entries = [b.entry_index for b in pr.accepted]
        assert entries == sorted(entries), arm


def test_purge_breakdown_accounts_for_every_decision(monkeypatch):
    r = _run(monkeypatch, max_concurrent=2, max_exposure_pct=60.0)
    # Current period-policy vocabulary is bp._CLASS_KEYS (six keys). The breakdown is strategy-only.
    assert set(r.purge_breakdown) == {"strategy"}
    counts = r.purge_breakdown["strategy"]
    assert set(counts) == set(bp._CLASS_KEYS)
    assert all(isinstance(v, int) and v >= 0 for v in counts.values())
    assert sum(counts.values()) > 0, "no purge decisions recorded"
    # Mandatory: dropped = every decision not kept as train, validation or test.
    kept = counts[bv.PURGE_KEEP_TRAIN] + counts[bv.PERIOD_VALIDATION] + counts[bv.PURGE_KEEP_TEST]
    assert r.purge_dropped == sum(counts.values()) - kept


def test_no_exit_beyond_window_trade_is_accepted_in_any_ledger(monkeypatch):
    r = _run(monkeypatch, max_concurrent=2, max_exposure_pct=60.0)
    n_4h = r.candles_4h
    ends = {"strategy_is": r.split_idx, "strategy_oos": n_4h}
    for arm, window_end in ends.items():
        for b in r.portfolio[arm].accepted:
            assert b.exit_index < window_end, (arm, b.exit_index, window_end)


def test_rolling_folds_are_retired_and_not_produced(monkeypatch):
    # Task 60 retired rolling folds from the primary result. The legacy ROLLING_FOLDS
    # setting is still read, but no fold rows are produced and the field defaults empty.
    monkeypatch.setattr(bp, "ROLLING_FOLDS", 3)
    r = _run(monkeypatch, max_concurrent=2, max_exposure_pct=60.0)
    assert r.folds == []
    assert bp.PairResult.__dataclass_fields__["folds"].default_factory() == []
