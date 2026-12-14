import importlib

import pandas as pd
import pytest


def _mod():
    return importlib.import_module("ml_engine.hybrid_portfolio_system_v3")


def _engine():
    mod = _mod()
    cls = next(v for k, v in vars(mod).items() if isinstance(v, type) and hasattr(v, "_reversal_guard_check"))
    return cls.__new__(cls)


def _df(rows):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


def _flat(n=30, price=100.0):
    # Flat history: EMA20 == price, ATR ~2, so overextension does not fire
    return [(price, price + 1, price - 1, price) for _ in range(n)]


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(_mod(), "ALLOW_NEUTRAL_TREND_CONFIRMATION", True)


@pytest.fixture
def flag_off(monkeypatch):
    monkeypatch.setattr(_mod(), "ALLOW_NEUTRAL_TREND_CONFIRMATION", False)


BULL_OK = (100.0, 101.0, 99.9, 100.8)   # bullish, small upper wick
BEAR_OK = (100.5, 100.8, 99.5, 99.8)    # bearish, small lower wick


def test_flag_default_off(monkeypatch):
    monkeypatch.delenv("ALLOW_NEUTRAL_TREND_CONFIRMATION", raising=False)
    mod = importlib.reload(_mod())
    assert mod.ALLOW_NEUTRAL_TREND_CONFIRMATION is False


# ── Neutral Engine A, B and C agreeing ───────────────────────────

def test_flag_off_neutral_a_still_blocks_buy_when_b_c_agree(flag_off):
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert "Engine A trend is NEUTRAL" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "BUY")


def test_neutral_a_buy_passes_when_b_c_agree(flag_on):
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "BUY") is None


def test_neutral_a_sell_passes_when_b_c_agree(flag_on):
    eng = _engine()
    df = _df(_flat() + [BEAR_OK])
    assert eng._reversal_guard_check(df, "SELL", "NEUTRAL", "SELL", "SELL") is None


def test_neutral_a_blocks_when_only_b_agrees(flag_on):
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert "Engine A trend is NEUTRAL" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "NEUTRAL")


def test_neutral_a_blocks_when_c_not_passed(flag_on):
    # Backward-compatible default: no vote_c supplied means C is not confirmed
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert "Engine A trend is NEUTRAL" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY")


# ── Actively opposing Engine A ───────────────────────────────────

def test_opposing_a_blocks_buy_even_with_flag_on(flag_on):
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert "Engine A trend is SELL" in eng._reversal_guard_check(df, "BUY", "SELL", "BUY", "BUY")


def test_opposing_a_blocks_sell_even_with_flag_on(flag_on):
    eng = _engine()
    df = _df(_flat() + [BEAR_OK])
    assert "Engine A trend is BUY" in eng._reversal_guard_check(df, "SELL", "BUY", "SELL", "SELL")


# ── Conflicting B and C ──────────────────────────────────────────

def test_conflicting_b_c_blocks_with_neutral_a(flag_on):
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert "Engine A trend is NEUTRAL" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "SELL")


def test_a_b_conflict_still_blocks(flag_on):
    eng = _engine()
    df = _df(_flat() + [BULL_OK])
    assert "Engine A=BUY vs Engine B=SELL" in eng._reversal_guard_check(df, "BUY", "BUY", "SELL", "BUY")


# ── ATR exhaustion (3.5 ATR from EMA20) ──────────────────────────

def test_atr_exhaustion_blocks_buy_with_neutral_a_and_b_c_agreeing(flag_on):
    eng = _engine()
    hist = [(100.0, 100.5, 99.5, 100.0) for _ in range(30)]
    df = _df(hist + [(100.0, 120.0, 100.0, 119.5)])
    assert "EMA20+3.5ATR" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "BUY")


# ── Existing reversal protections still apply with flag on ───────

def test_bearish_candle_still_blocks_buy_with_neutral_a(flag_on):
    eng = _engine()
    df = _df(_flat() + [(100.5, 101, 99.5, 100.0)])
    assert "bearish" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "BUY")


def test_upper_wick_still_blocks_buy_with_neutral_a(flag_on):
    eng = _engine()
    df = _df(_flat() + [(100.0, 103.0, 99.8, 100.2)])
    assert "upper rejection wick" in eng._reversal_guard_check(df, "BUY", "NEUTRAL", "BUY", "BUY")


def test_bullish_candle_still_blocks_sell_with_neutral_a(flag_on):
    eng = _engine()
    df = _df(_flat() + [(100.0, 101, 99.5, 100.5)])
    assert "bullish" in eng._reversal_guard_check(df, "SELL", "NEUTRAL", "SELL", "SELL")
