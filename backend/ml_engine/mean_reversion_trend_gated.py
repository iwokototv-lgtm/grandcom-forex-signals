"""
Research-only trend-gated variant of MeanReversionCore.

Status: RESEARCH ONLY. Not imported by live production
(hybrid_portfolio_system_v3 keeps using MeanReversionCore directly) and
disabled by default.

Behaviour
---------
* ``enabled=False`` (default): ``analyze`` returns exactly the dict produced
  by the unchanged ``MeanReversionCore.analyze`` call with the caller's
  arguments. Nothing is added, removed or altered.
* ``enabled=True``: the core is called with the closed-daily frame only, so
  the core's own counter-trend input contains no forming bar. A BUY or SELL
  vote is then kept only if the daily trend gate allows it:

    BUY  permitted only when EMA20 > EMA50 (closed daily closes)
    SELL permitted only when EMA20 < EMA50
    EMA20 == EMA50, missing, invalid or short daily data: rejected

  A rejected vote becomes NEUTRAL with confidence 0.0 and an explicit
  ``reason`` code (REJECT_TREND_*). Entry conditions, ATR, RSI, confidence
  formula, stop, partial and take-profit parameters are not touched.

Closed-bar rule
---------------
A daily bar whose open timestamp is ``t`` is closed at ``t + 1 day``. It is
eligible for a decision at ``decision_ts`` only when ``t + 1 day <= decision_ts``.
This is the same convention used by the FX lookup (open + period <= event).
The index of ``df_daily`` must be a DatetimeIndex.

Limitation: ``MeanReversionCore`` reads the last row of the primary frame
``df``. The caller must pass only closed primary-timeframe bars. This module
does not enforce that.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

import pandas as pd

from ml_engine.mean_reversion_core import MeanReversionCore

REJECT_NO_DAILY_DATA = "REJECT_TREND_NO_DAILY_DATA"
REJECT_NO_DECISION_TS = "REJECT_TREND_NO_DECISION_TS"
REJECT_INVALID_INDEX = "REJECT_TREND_INVALID_INDEX"
REJECT_INSUFFICIENT_HISTORY = "REJECT_TREND_INSUFFICIENT_HISTORY"
REJECT_INVALID_CLOSE = "REJECT_TREND_INVALID_CLOSE"
REJECT_EQUAL_EMA = "REJECT_TREND_EQUAL_EMA"
REJECT_BUY_NOT_BULLISH = "REJECT_TREND_BUY_NOT_BULLISH"
REJECT_SELL_NOT_BEARISH = "REJECT_TREND_SELL_NOT_BEARISH"
REJECT_EXCEPTION = "REJECT_TREND_EXCEPTION"

DAILY_BAR_PERIOD = pd.Timedelta(days=1)

# Per-index cache of daily close instants (keyed by identity, checked on read).
_CLOSE_CACHE: dict = {}


def _daily_close_instants(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Close instant of each daily bar.

    Tz-aware index: the real D1 session close (07:00 Sydney on the next day, via
    d1_session.d1_close_utc). Sessions are 23 or 25 hours on DST change days, so
    open + 1 day would admit a bar early. A tz-aware row that is not on the 07:00
    Sydney session grid has no known close and is given a close of NaT, so it is
    never admitted.

    Naive index: legacy open + 1 day (test fixtures only; no production path uses it).
    """
    if idx.tz is None:
        return idx + DAILY_BAR_PERIOD
    from d1_session import D1SessionError, d1_close_utc
    out = []
    for t in idx:
        try:
            out.append(pd.Timestamp(d1_close_utc(t.to_pydatetime())))
        except D1SessionError:
            out.append(pd.NaT)
    return pd.DatetimeIndex(out, tz="UTC")


def _close_instants_cached(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    cached = _CLOSE_CACHE.get(id(idx))
    if cached is None or cached[0] is not idx:
        cached = (idx, _daily_close_instants(idx))
        _CLOSE_CACHE[id(idx)] = cached
    return cached[1]


def closed_daily_bars(df_daily: pd.DataFrame, decision_ts: pd.Timestamp) -> pd.DataFrame:
    """Return only daily bars whose real close is at or before ``decision_ts``.

    Raises ValueError when the index is not a DatetimeIndex or the timezone
    does not match the decision timestamp.
    """
    if not isinstance(df_daily.index, pd.DatetimeIndex):
        raise ValueError(REJECT_INVALID_INDEX)
    ts = pd.Timestamp(decision_ts)
    idx = df_daily.index
    if ts.tzinfo is not None and idx.tz is None:
        raise ValueError(REJECT_INVALID_INDEX)
    if ts.tzinfo is None and idx.tz is not None:
        raise ValueError(REJECT_INVALID_INDEX)
    closes = _close_instants_cached(idx)
    mask = (closes <= ts) & closes.notna()
    return df_daily.loc[mask]


def trend_gate(
    vote: str,
    df_daily: Optional[pd.DataFrame],
    decision_ts: Optional[pd.Timestamp],
    fast: int = 20,
    slow: int = 50,
    min_bars: int = 55,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Decide whether a BUY/SELL vote is allowed by the closed-daily trend gate.

    Returns ``(allowed, reason, info)``. ``reason`` is "OK" when allowed,
    otherwise a REJECT_TREND_* code. Pure function, no side effects.
    """
    info: Dict[str, Any] = {"fast": fast, "slow": slow, "min_bars": min_bars}
    try:
        if vote not in ("BUY", "SELL"):
            raise ValueError("vote must be BUY or SELL")
        if df_daily is None or len(df_daily) == 0:
            return False, REJECT_NO_DAILY_DATA, info
        if decision_ts is None:
            return False, REJECT_NO_DECISION_TS, info
        closed = closed_daily_bars(df_daily, decision_ts)
        info["closed_bars"] = int(len(closed))
        if len(closed) < min_bars:
            return False, REJECT_INSUFFICIENT_HISTORY, info
        close = closed["close"].astype(float)
        if close.isna().any() or (close <= 0).any() or not close.map(math.isfinite).all():
            return False, REJECT_INVALID_CLOSE, info
        ema_fast = float(close.ewm(span=fast, adjust=False).mean().iloc[-1])
        ema_slow = float(close.ewm(span=slow, adjust=False).mean().iloc[-1])
        info["ema_fast"] = round(ema_fast, 6)
        info["ema_slow"] = round(ema_slow, 6)
        if not (math.isfinite(ema_fast) and math.isfinite(ema_slow)):
            return False, REJECT_INVALID_CLOSE, info
        if ema_fast == ema_slow:
            return False, REJECT_EQUAL_EMA, info
        if vote == "BUY":
            if ema_fast > ema_slow:
                return True, "OK", info
            return False, REJECT_BUY_NOT_BULLISH, info
        if ema_fast < ema_slow:
            return True, "OK", info
        return False, REJECT_SELL_NOT_BEARISH, info
    except ValueError as exc:
        code = str(exc)
        if code == REJECT_INVALID_INDEX:
            return False, REJECT_INVALID_INDEX, info
        return False, REJECT_EXCEPTION, info
    except Exception:
        return False, REJECT_EXCEPTION, info


class TrendGatedMeanReversion:
    """Optional trend-gated wrapper around MeanReversionCore. Default off."""

    def __init__(
        self,
        core: Optional[MeanReversionCore] = None,
        enabled: bool = False,
    ) -> None:
        self.core = core if core is not None else MeanReversionCore()
        self.enabled = bool(enabled)

    def analyze(
        self,
        df: pd.DataFrame,
        symbol: str,
        df_daily: Optional[pd.DataFrame] = None,
        decision_ts: Optional[pd.Timestamp] = None,
    ) -> Dict[str, Any]:
        if not self.enabled:
            return self.core.analyze(df, symbol, df_daily=df_daily)

        closed_frame = None
        gate_error = None
        if df_daily is not None and decision_ts is not None:
            try:
                closed_frame = closed_daily_bars(df_daily, decision_ts)
            except ValueError as exc:
                gate_error = str(exc)
        core_daily = closed_frame if closed_frame is not None else None
        result = self.core.analyze(df, symbol, df_daily=core_daily)

        vote = result.get("vote")
        if vote not in ("BUY", "SELL"):
            return result

        if gate_error is not None:
            allowed, reason, info = False, gate_error, {}
        else:
            allowed, reason, info = trend_gate(vote, df_daily, decision_ts)

        out = dict(result)
        out["trend_gate"] = {"allowed": allowed, "reason": reason, **info}
        if not allowed:
            out["vote"] = "NEUTRAL"
            out["confidence"] = 0.0
            out["reason"] = reason
            out["gated_vote"] = vote
        return out
