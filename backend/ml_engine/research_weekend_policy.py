"""Research-only XAUUSD weekend filler policy (Data Task 6).

Research preprocessing only. Off by default. Enabled with the environment flag
BT_RESEARCH_WEEKEND_POLICY=1. When off, callers get the legacy frame unchanged.

Rule (approved E1-E8 record, /tmp/proposal-before-e6-revision.md sections 10.5-10.7.6):
- Scheduled grid: H1 = every UTC hour; H4 = Sydney-local 03/07/11/15/19/23 converted to UTC.
  A missing scheduled slot breaks a run. CSV row order is not used for run membership.
- Near-flat: (high - low) / close <= 1e-4 (1 bp). E1 is still OPEN in the record.
- Maximal near-flat run of at least 6 H1 bars or at least 2 H4 bars, whose first bar opens on
  Friday, Saturday or Sunday (UTC).
- E3 window, classified per bar with start <= open < end, offset read at that instant:
  AEST (+10): Fri 22:00 UTC to Sun 21:00 UTC; AEDT (+11): Fri 21:00 UTC to Sun 20:00 UTC.
  Research convention, not a verified broker rule.
- A run crossing a window edge counts as one run. Only its in-window bars are excluded.
- E2 H4 adjacency: one scheduled H4 slot before or after a qualifying run, itself near-flat and
  in-window, is also flagged.

Filler bars are removed only from the indicator, signal and entry frame. The full frame is kept
as the timing frame, so the 60-bar timeout counts the original rows.
"""
from __future__ import annotations

import datetime as _dt
import os
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd
from zoneinfo import ZoneInfo

ENV_FLAG = "BT_RESEARCH_WEEKEND_POLICY"
THRESHOLD = 1e-4
MIN_RUN = {"H1": 6, "H4": 2}
STEP = {"H1": pd.Timedelta(hours=1), "H4": pd.Timedelta(hours=4)}
SYDNEY = ZoneInfo("Australia/Sydney")
H4_SYDNEY_LOCAL_HOURS = (3, 7, 11, 15, 19, 23)
# (Friday open hour UTC, Sunday close hour UTC) by Sydney UTC offset in whole hours
WINDOW_BY_OFFSET = {10: (22, 21), 11: (21, 20)}


def policy_enabled() -> bool:
    return os.environ.get(ENV_FLAG, "").strip() == "1"


def in_window(ts: pd.Timestamp) -> bool:
    """True when the bar open ts (UTC) lies inside the E3 Sydney weekend window."""
    ts = pd.Timestamp(ts).tz_convert("UTC")
    off = int(round(ts.tz_convert(SYDNEY).utcoffset().total_seconds() / 3600))
    if off not in WINDOW_BY_OFFSET:
        raise ValueError(f"unexpected Sydney offset {off}h at {ts}")
    fri_h, sun_h = WINDOW_BY_OFFSET[off]
    days_back = (ts.weekday() - 4) % 7
    fri = (ts - pd.Timedelta(days=days_back)).normalize() + pd.Timedelta(hours=fri_h)
    if ts < fri:
        fri -= pd.Timedelta(days=7)
    sun = fri + pd.Timedelta(days=2, hours=sun_h - fri_h)
    return bool(fri <= ts < sun)


def scheduled_grid(lo: pd.Timestamp, hi: pd.Timestamp, tf: str) -> List[pd.Timestamp]:
    if tf == "H1":
        return list(pd.date_range(lo, hi, freq="1h", tz="UTC"))
    if tf != "H4":
        raise ValueError(f"policy supports H1 and H4 only, got {tf}")
    out: List[pd.Timestamp] = []
    d = lo.tz_convert(SYDNEY).date() - _dt.timedelta(days=1)
    last = hi.tz_convert(SYDNEY).date() + _dt.timedelta(days=1)
    while d <= last:
        for h in H4_SYDNEY_LOCAL_HOURS:
            t = pd.Timestamp(_dt.datetime(d.year, d.month, d.day, h), tz=SYDNEY).tz_convert("UTC")
            if lo <= t <= hi:
                out.append(t)
        d += _dt.timedelta(days=1)
    return sorted(out)


@dataclass
class PolicyResult:
    tf: str
    grid_slots: int = 0
    csv_rows: int = 0
    qualifying_runs: int = 0
    runs_crossing_window: int = 0
    filler_in_window: int = 0          # excluded bars from the approved window rule
    e2_adjacent_excluded: int = 0      # H4 only
    excluded_timestamps: List[pd.Timestamp] = field(default_factory=list)
    reasons: Dict[str, int] = field(default_factory=dict)


def filler_mask(df: pd.DataFrame, tf: str) -> Tuple[pd.Series, PolicyResult]:
    """Return (boolean Series aligned to df.index, PolicyResult). df needs datetime, high, low, close.

    The Series is True only for confirmed filler bars. df rows are not modified.
    """
    if tf not in MIN_RUN:
        raise ValueError(f"policy supports H1 and H4 only, got {tf}")
    d = df[["datetime", "high", "low", "close"]].copy()
    d["datetime"] = pd.to_datetime(d["datetime"], utc=True)
    d = d.set_index("datetime").sort_index()
    near = ((d["high"] - d["low"]) / d["close"]) <= THRESHOLD
    present = set(d.index)
    grid = scheduled_grid(d.index.min(), d.index.max(), tf)
    step = STEP[tf]
    nr = [(t in present) and bool(near.loc[t]) for t in grid]
    flagged: set = set()
    adjacent: set = set()
    res = PolicyResult(tf=tf, grid_slots=len(grid), csv_rows=len(d))
    i = 0
    n = len(grid)
    while i < n:
        if not nr[i]:
            i += 1
            continue
        j = i
        while j < n and nr[j] and (j == i or grid[j] - grid[j - 1] == step):
            j += 1
        length = j - i
        if length >= MIN_RUN[tf] and grid[i].weekday() in (4, 5, 6):
            res.qualifying_runs += 1
            inside = [g for g in grid[i:j] if in_window(g)]
            if len(inside) < length:
                res.runs_crossing_window += 1
            flagged.update(inside)
            if tf == "H4":
                for a, edge in ((i - 1, grid[i]), (j, grid[j - 1])):
                    if 0 <= a < n and grid[a] in present and bool(near.loc[grid[a]]) \
                            and in_window(grid[a]) and abs((grid[a] - edge).total_seconds()) == step.total_seconds():
                        adjacent.add(grid[a])
        i = j
    res.e2_adjacent_excluded = len(adjacent - flagged)
    flagged |= adjacent
    mask_ts = pd.Series(d.index.isin(list(flagged)), index=d.index)
    res.filler_in_window = int(mask_ts.sum())
    res.excluded_timestamps = sorted(flagged)
    res.reasons = {"stale_weekend_filler": res.filler_in_window}
    # return mask aligned to the caller's original row order
    aligned = pd.Series(pd.to_datetime(df["datetime"], utc=True).map(lambda t: t in flagged).to_numpy(),
                        index=df.index, dtype=bool)
    return aligned, res


def apply_policy(df: pd.DataFrame, tf: str) -> Tuple[pd.DataFrame, pd.DataFrame, PolicyResult]:
    """Split df into (indicator_frame without filler, timing_frame = full df, result)."""
    mask, res = filler_mask(df, tf)
    indicator_frame = df.loc[~mask].reset_index(drop=True)
    return indicator_frame, df, res


def calendar_mask(df: pd.DataFrame, tf: str) -> np.ndarray:
    """Positional boolean array aligned with df rows: True = executable (outside the E3 window).

    Calendar-only (final decision, option i): a row is non-executable iff its bar-open instant
    lies inside the research weekend window (in_window). No OHLC or neighbouring row is read,
    so the mask is fixed by the timestamp alone and known in advance.
    """
    if tf not in MIN_RUN:
        raise ValueError(f"policy supports H1 and H4 only, got {tf}")
    opens = pd.to_datetime(df["datetime"], utc=True)
    return np.array([not in_window(t) for t in opens], dtype=bool)


def executable_mask(df: pd.DataFrame, tf: str) -> np.ndarray:
    """Backward-compatible name; now the calendar-only mask (see calendar_mask)."""
    return calendar_mask(df, tf)


def warmup_start_index(exec_mask: np.ndarray, warmup: int) -> int:
    """First row index at which `warmup` executable rows have been completed before it.

    Evaluation starts at this index (the row after the warmup-th executable row). With no
    filler this equals `warmup`. Callers take max(legacy warm-up, this value).
    """
    csum = np.cumsum(np.asarray(exec_mask, dtype=bool))
    hit = np.flatnonzero(csum >= warmup)
    if hit.size == 0:
        return len(exec_mask)
    return int(hit[0]) + 1


def timeout_index(exec_mask: np.ndarray, entry_idx: int, horizon: int) -> int:
    """Row index of the timeout bar for a trade entered at entry_idx.

    Without filler this is min(entry_idx + horizon, n - 1). If the horizon bar is filler, the
    timeout is deferred to the first executable row after it. If the data ends first, the last
    executable row at or before n - 1 is used.
    """
    m = np.asarray(exec_mask, dtype=bool)
    n = len(m)
    due = entry_idx + horizon
    if due >= n:
        ex = np.flatnonzero(m[: n])
        ex = ex[ex >= entry_idx]
        return int(ex[-1]) if ex.size else n - 1
    if m[due]:
        return due
    later = np.flatnonzero(m[due:])
    if later.size:
        return int(due + later[0])
    ex = np.flatnonzero(m[entry_idx:])
    return int(entry_idx + ex[-1]) if ex.size else n - 1


DAILY_GATE_MIN_CLOSED = 55  # _daily_trend / mean_reversion_trend_gated min_bars


def daily_gate_close(df_daily) -> "pd.Timestamp":
    """Close instant of the DAILY_GATE_MIN_CLOSED-th daily candle (open label + 1 day).

    The daily EMA20/50 trend gate first has enough closed history at this instant.
    Daily candles here are unfiltered (the policy covers H1/H4 only).
    """
    opens = pd.to_datetime(df_daily["datetime"], utc=True).reset_index(drop=True)
    return opens.iloc[DAILY_GATE_MIN_CLOSED - 1] + pd.Timedelta(days=1)


def daily_gate_index(df_primary, tf: str, daily_close) -> int:
    """First primary-TF index whose decision close (open + duration) is >= daily_close."""
    dur = pd.Timedelta(hours=1) if tf == "H1" else pd.Timedelta(hours=4)
    opens = pd.to_datetime(df_primary["datetime"], utc=True).reset_index(drop=True)
    hit = (opens + dur >= daily_close)
    return int(hit.values.argmax()) if hit.any() else len(opens)
