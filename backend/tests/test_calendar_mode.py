"""
Backtest calendar mode tests.

Historical backtests run with calendar_mode="disabled": the live economic
calendar (current-week feed, wall clock) must never be read, and the status
string must say so. Live mode must keep calling the economic calendar.
"""
import asyncio
import importlib
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

BACKEND = Path(__file__).resolve().parents[1]
STATUS = "DISABLED \u2014 no historical calendar data"


def _mod():
    return importlib.import_module("ml_engine.hybrid_portfolio_system_v3")


def _system(mode):
    cls = _mod().HybridPortfolioSystemV3
    return cls(calendar_mode=mode)


class _Boom(datetime):
    """Stand-in for datetime that fails if the wall clock is read."""

    @classmethod
    def now(cls, tz=None):
        raise AssertionError("wall-clock time read in historical path")


class _RecordingCalendar:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def is_safe_to_trade(self, symbol, check_time=None):
        self.calls.append(symbol)
        return self.result


class _ExplodingCalendar:
    async def is_safe_to_trade(self, symbol, check_time=None):
        raise AssertionError("calendar read in disabled backtest mode")


def _run(coro):
    return asyncio.run(coro)


# --- constructor ----------------------------------------------------------

def test_invalid_mode_rejected():
    with pytest.raises(ValueError):
        _system("historical")


def test_default_mode_is_live():
    assert _system("live").calendar_mode == "live"
    cls = _mod().HybridPortfolioSystemV3
    assert cls().calendar_mode == "live"


# --- disabled mode --------------------------------------------------------

def test_disabled_never_reads_calendar():
    eng = _system("disabled")
    eng.economic_calendar = _ExplodingCalendar()
    out = _run(eng._calendar_check("XAUUSD"))
    assert out["safe_to_trade"] is True
    assert out["status"] == STATUS
    assert out["reason"] == "CALENDAR_DISABLED_BACKTEST"


def test_disabled_counts_skipped_checks():
    eng = _system("disabled")
    eng.economic_calendar = _ExplodingCalendar()
    for _ in range(3):
        _run(eng._calendar_check("XAUEUR"))
    assert eng.calendar_skipped == 3


def test_future_blocking_event_cannot_affect_disabled_decision():
    eng = _system("disabled")
    # A calendar that would block trading: disabled mode must ignore it entirely.
    eng.economic_calendar = _RecordingCalendar(
        {"safe_to_trade": False, "reason": "NFP in 30 min"}
    )
    out = _run(eng._calendar_check("XAUUSD"))
    assert out["safe_to_trade"] is True
    assert eng.economic_calendar.calls == []


def test_disabled_independent_of_system_clock(monkeypatch):
    mod = _mod()
    monkeypatch.setattr(mod, "datetime", _Boom)
    eng = _system("disabled")
    eng.economic_calendar = _ExplodingCalendar()
    out = _run(eng._calendar_check("XAUUSD"))
    assert out["safe_to_trade"] is True


# --- live mode ------------------------------------------------------------

def test_live_delegates_to_calendar_unchanged():
    eng = _system("live")
    fake = _RecordingCalendar({"safe_to_trade": False, "reason": "blackout"})
    eng.economic_calendar = fake
    out = _run(eng._calendar_check("XAUUSD"))
    assert out == {"safe_to_trade": False, "reason": "blackout"}
    assert fake.calls == ["XAUUSD"]
    assert eng.calendar_skipped == 0


# --- reversal guard uses as_of, not the wall clock ------------------------

def _guard_df(last_open):
    flat = [(100.0, 101.0, 99.0, 100.0) for _ in range(30)]
    rows = flat + [(100.0, 101.0, 99.0, 100.0)]
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    times = [pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(hours=4 * i)
             for i in range(len(rows) - 1)]
    times.append(pd.Timestamp(last_open))
    df["datetime"] = times
    return df


def test_guard_forming_bar_judged_by_as_of(monkeypatch):
    mod = _mod()
    monkeypatch.setattr(mod, "datetime", _Boom)  # any wall-clock read fails the test
    eng = _system("disabled")
    last_open = datetime(2026, 6, 1, 8, tzinfo=timezone.utc)
    df = _guard_df(last_open)
    # as_of before the last bar closes: last bar is forming and is dropped
    eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL", as_of=last_open + timedelta(hours=1))
    # as_of after it closes: last bar is judged (flat bar, no rejection)
    eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL", as_of=last_open + timedelta(hours=5))


def test_guard_as_of_controls_forming_bar_drop():
    eng = _system("disabled")
    last_open = datetime(2026, 6, 1, 8, tzinfo=timezone.utc)
    # Bullish candle with a long upper wick: blocked only if it is judged.
    rows = [(100.0, 101.0, 99.0, 100.0) for _ in range(30)]
    rows.append((100.0, 103.0, 99.8, 100.2))
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    times = [pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(hours=4 * i)
             for i in range(len(rows) - 1)]
    times.append(pd.Timestamp(last_open))
    df["datetime"] = times
    closed = eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL",
                                       as_of=last_open + timedelta(hours=5))
    forming = eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL",
                                        as_of=last_open + timedelta(hours=1))
    assert closed is not None and "upper rejection wick" in closed
    assert forming is None  # forming bar dropped, previous flat bar judged


# --- structural guards ----------------------------------------------------

def test_only_calendar_check_reads_economic_calendar():
    src = (BACKEND / "ml_engine" / "hybrid_portfolio_system_v3.py").read_text(encoding="utf-8")
    assert src.count("is_safe_to_trade(") == 1
    helper_start = src.index("async def _calendar_check")
    helper_end = src.index("async def _apply_confirmation_filters")
    assert helper_start < src.index("is_safe_to_trade(") < helper_end


def _backtest_calendar_mode(env_value):
    env = dict(os.environ)
    env.pop("BT_CALENDAR_MODE", None)
    if env_value is not None:
        env["BT_CALENDAR_MODE"] = env_value
    code = "import backtest_production_signal as b; print(b.CALENDAR_MODE)"
    return subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env,
                          capture_output=True, text=True, timeout=120)


def test_backtest_default_mode_is_disabled():
    r = _backtest_calendar_mode(None)
    assert r.returncode == 0, r.stderr[-500:]
    assert r.stdout.strip().splitlines()[-1] == "disabled"


def test_backtest_non_disabled_mode_refused():
    r = _backtest_calendar_mode("live")
    assert r.returncode != 0
    assert "no historical calendar dataset" in r.stderr
