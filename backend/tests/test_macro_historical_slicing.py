"""
Regression tests: historical DXY slicing and the macro look-ahead guard.

Convention under test: a daily DXY row labelled by its OPEN date (UTC) is usable
at decision time T only if open + 1 day <= T.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from ml_engine import hybrid_portfolio_system_v3 as hyb
from ml_engine.macro_filter import MacroFilter, slice_daily_to_decision


def _dxy(n=60, start="2026-01-01", rising=True):
    closes = [100.0 + i for i in range(n)] if rising else [160.0 - i for i in range(n)]
    return pd.DataFrame({
        "datetime": pd.date_range(start, periods=n, freq="D", tz="UTC"),
        "close": closes,
    })


def _system():
    sys_ = hyb.HybridPortfolioSystemV3.__new__(hyb.HybridPortfolioSystemV3)
    sys_.macro_filter_engine = MacroFilter()
    return sys_


# ── slice helper ──────────────────────────────────────────────────────────

def test_row_is_usable_only_once_its_assumed_close_has_passed():
    df = _dxy(n=5, start="2026-01-01")  # opens 01-01 .. 01-05
    # Decision at 2026-01-03 00:00 UTC: bar opened 01-02 closes 01-03 00:00 -> usable.
    out = slice_daily_to_decision(df, datetime(2026, 1, 3, tzinfo=timezone.utc))
    assert list(out["datetime"].dt.day) == [1, 2]


def test_forming_bar_is_dropped():
    df = _dxy(n=5, start="2026-01-01")
    # Decision 2026-01-03 12:00: bar opened 01-03 is still forming -> dropped.
    out = slice_daily_to_decision(df, datetime(2026, 1, 3, 12, tzinfo=timezone.utc))
    assert out["datetime"].dt.day.max() == 2


def test_no_usable_rows_returns_none():
    df = _dxy(n=5, start="2026-01-01")
    assert slice_daily_to_decision(df, datetime(2025, 12, 31, tzinfo=timezone.utc)) is None


def test_naive_decision_time_is_refused():
    with pytest.raises(ValueError):
        slice_daily_to_decision(_dxy(), datetime(2026, 1, 30))


# ── look-ahead regression: future DXY cannot change a historical decision ──

def _enable_history(monkeypatch):
    monkeypatch.setattr(hyb, "HISTORICAL_MACRO_ENABLED", True)


def test_future_dxy_rows_do_not_change_macro_score(monkeypatch):
    _enable_history(monkeypatch)
    decision = datetime(2026, 2, 10, 4, tzinfo=timezone.utc)
    base = _dxy(n=60, start="2026-01-01", rising=True)

    # Same history up to the decision, but the future (after decision) is wildly different.
    future = base.copy()
    mask = future["datetime"] >= pd.Timestamp("2026-02-11", tz="UTC")
    future.loc[mask, "close"] = 1.0  # crashes the DXY far below its EMA

    sys_ = _system()
    a = sys_._component_macro_filter("BUY", {"DXY": base}, as_of=decision)
    b = sys_._component_macro_filter("BUY", {"DXY": future}, as_of=decision)
    assert a["macro_score"] == b["macro_score"]
    assert a["macro_bias"] == b["macro_bias"]
    assert a["confidence_modifier"] == b["confidence_modifier"]
    assert a["factors"] == b["factors"]


def test_appending_future_rows_does_not_change_decision(monkeypatch):
    _enable_history(monkeypatch)
    decision = datetime(2026, 2, 10, 4, tzinfo=timezone.utc)
    base = _dxy(n=41, start="2026-01-01", rising=False)  # ends 2026-02-10
    extended = pd.concat([base, pd.DataFrame({
        "datetime": pd.date_range("2026-02-11", periods=30, freq="D", tz="UTC"),
        "close": [300.0] * 30,
    })], ignore_index=True)

    sys_ = _system()
    a = sys_._component_macro_filter("SELL", {"DXY": base}, as_of=decision)
    b = sys_._component_macro_filter("SELL", {"DXY": extended}, as_of=decision)
    assert a["macro_score"] == b["macro_score"]
    assert a["confidence_modifier"] == b["confidence_modifier"]


def test_slice_is_what_the_scorer_sees(monkeypatch):
    _enable_history(monkeypatch)
    decision = datetime(2026, 2, 10, 4, tzinfo=timezone.utc)
    seen = {}
    sys_ = _system()

    def spy(signal_vote, corr_dfs, fetch_live):
        seen["max_open"] = corr_dfs["DXY"]["datetime"].max()
        return {"macro_score": 0.0, "macro_bias": "NEUTRAL", "confidence_modifier": 0.0,
                "factors": {}, "valid": True}

    sys_.macro_filter_engine.analyze = spy
    sys_._component_macro_filter("BUY", {"DXY": _dxy(n=60)}, as_of=decision)
    # Latest usable open is 2026-02-09 (closes 2026-02-10 00:00 <= decision 04:00).
    assert seen["max_open"] == pd.Timestamp("2026-02-09", tz="UTC")


# ── disabled by default: labelled neutral, no scoring of history ─────────

def test_historical_macro_is_disabled_by_default():
    assert hyb.HISTORICAL_MACRO_ENABLED is False
    decision = datetime(2026, 2, 10, 4, tzinfo=timezone.utc)
    res = _system()._component_macro_filter("BUY", {"DXY": _dxy()}, as_of=decision)
    assert res["macro_score"] == 0.0
    assert res["confidence_modifier"] == 0.0
    assert res["status"] == hyb.MACRO_DISABLED_STATUS
    assert res["valid"] is False


# ── live path (as_of None) is unchanged ──────────────────────────────────

def test_live_call_without_as_of_is_unchanged(monkeypatch):
    sys_ = _system()
    seen = {}

    def spy(signal_vote, corr_dfs, fetch_live):
        seen["dxy"] = corr_dfs["DXY"] if corr_dfs else None
        return {"macro_score": 0.0, "macro_bias": "NEUTRAL", "confidence_modifier": 0.0,
                "factors": {}, "valid": True}

    sys_.macro_filter_engine.analyze = spy
    frame = _dxy()
    sys_._component_macro_filter("BUY", {"DXY": frame})
    assert seen["dxy"] is frame
