import os
import importlib
import pandas as pd
import pytest


def _engine():
    mod = importlib.import_module("ml_engine.hybrid_portfolio_system_v3")
    cls = next(v for k, v in vars(mod).items() if isinstance(v, type) and hasattr(v, "_reversal_guard_check"))
    return cls.__new__(cls)


def _df(rows):
    # rows: list of (open, high, low, close); last row is the candle checked
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


def _flat(n=30, price=100.0):
    # Flat history: EMA20 == price, ATR small, so overextension does not fire
    return [(price, price + 1, price - 1, price) for _ in range(n)]


def test_flag_default_off():
    os.environ.pop("REVERSAL_GUARDS_ENABLED", None)
    mod = importlib.import_module("ml_engine.hybrid_portfolio_system_v3")
    importlib.reload(mod)
    assert mod.REVERSAL_GUARDS_ENABLED is False


def test_buy_blocked_on_bearish_candle():
    eng = _engine()
    df = _df(_flat() + [(100.5, 101, 99.5, 100.0)])
    assert "bearish" in eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL")


def test_buy_blocked_on_upper_wick():
    eng = _engine()
    # bullish body 100->100.2, high 103, low 99.8: upper wick 2.8 of range 3.2
    df = _df(_flat() + [(100.0, 103.0, 99.8, 100.2)])
    assert "upper rejection wick" in eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL")


def test_sell_blocked_on_bullish_candle():
    eng = _engine()
    df = _df(_flat() + [(100.0, 101, 99.5, 100.5)])
    assert "bullish" in eng._reversal_guard_check(df, "SELL", "SELL", "NEUTRAL")


def test_overextension_blocks_buy():
    eng = _engine()
    hist = [(100.0, 100.5, 99.5, 100.0) for _ in range(30)]
    # strong bullish candle far above EMA20 + 2.5 ATR
    df = _df(hist + [(100.0, 120.0, 100.0, 119.5)])
    assert "EMA20+2.5ATR" in eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL")


def test_trend_alignment_blocks_neutral_a():
    eng = _engine()
    df = _df(_flat() + [(100.0, 101.0, 99.9, 100.8)])
    assert "Engine A trend is NEUTRAL" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY")


def test_core_conflict_blocks_a_vs_b():
    eng = _engine()
    df = _df(_flat() + [(100.0, 101.0, 99.9, 100.8)])
    assert "Engine A=BUY vs Engine B=SELL" in eng._reversal_guard_check(df, "BUY", "BUY", "SELL")


def test_clean_buy_passes():
    eng = _engine()
    df = _df(_flat() + [(100.0, 101.0, 99.9, 100.8)])
    assert eng._reversal_guard_check(df, "BUY", "BUY", "BUY") is None


def test_missing_data_does_not_block():
    eng = _engine()
    assert eng._reversal_guard_check(pd.DataFrame(), "BUY", "BUY", "BUY") is None
