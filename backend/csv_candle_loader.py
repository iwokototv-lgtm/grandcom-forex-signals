"""
Loader for the historical candle CSV files used by the backtest harness.

File format (one file per symbol and timeframe, e.g. XAUUSD_H1.csv):

    datetime,open,high,low,close,volume
    2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0,

- datetime is UTC, format YYYY-MM-DD HH:MM:SS.
- An empty volume field means volume is unavailable. It is loaded as NaN,
  never as zero. Strategies that need volume must treat NaN as "no signal".
- Rows are never filled, interpolated or dropped for gaps. Legitimate gaps
  (weekend closes, the daily H1 rollover break) stay as they are in the file.
- Rows after END_UTC are trimmed (the export can include the first bar of the
  following day, e.g. a D1 bar dated 2026-12-01 00:00).

Any other problem (wrong header, bad timestamp, non-numeric or non-positive
price, OHLC inconsistency, duplicate or out-of-order timestamp) raises
CandleCsvError. The loader never repairs data.
"""

from __future__ import annotations

import math
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from d1_session import d1_close_utc, d1_open_utc

CSV_COLUMNS = ["datetime", "open", "high", "low", "close", "volume"]
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

START_UTC = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
END_UTC = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)

# Bar length in hours, used for gap classification only.
BAR_HOURS = {"H1": 1, "H4": 4, "D1": 24}

REQUIRED_FILES = [
    f"{sym}_{tf}.csv"
    for sym in ("XAUUSD", "XAUEUR")
    for tf in ("H1", "H4", "D1")
]


class CandleCsvError(ValueError):
    """Raised when a candle CSV fails validation."""


def _parse_number(raw: str, field: str, line_no: int, path: Path, positive: bool) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise CandleCsvError(f"{path.name} line {line_no}: {field} is not a number: {raw!r}")
    if not math.isfinite(value):
        raise CandleCsvError(f"{path.name} line {line_no}: {field} is not finite: {raw!r}")
    if positive and value <= 0:
        raise CandleCsvError(f"{path.name} line {line_no}: {field} must be > 0: {raw!r}")
    if not positive and value < 0:
        raise CandleCsvError(f"{path.name} line {line_no}: {field} must be >= 0: {raw!r}")
    return value


def load_candle_csv(
    path: Path,
    end_utc: datetime = END_UTC,
) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """
    Load and validate one candle CSV.

    Returns (df, info). df has columns datetime (UTC, tz-aware), open, high,
    low, close (float) and volume (float, NaN when the file has no volume).
    info reports row counts: raw_rows, trimmed_rows, rows.
    """
    path = Path(path)
    if not path.is_file():
        raise CandleCsvError(f"{path}: file not found")

    with path.open("r", encoding="utf-8") as fh:
        lines = [ln.rstrip("\r\n") for ln in fh]

    if not lines:
        raise CandleCsvError(f"{path.name}: file is empty")
    header = [c.strip() for c in lines[0].split(",")]
    if header != CSV_COLUMNS:
        raise CandleCsvError(f"{path.name}: header must be {','.join(CSV_COLUMNS)}, got {','.join(header)}")

    is_d1 = tf_from_filename(path) == "D1"
    rows: List[dict] = []
    prev_dt: Optional[datetime] = None
    seen = set()
    for idx, line in enumerate(lines[1:], start=2):
        if not line.strip():
            raise CandleCsvError(f"{path.name} line {idx}: blank line")
        parts = line.split(",")
        if len(parts) != len(CSV_COLUMNS):
            raise CandleCsvError(f"{path.name} line {idx}: expected {len(CSV_COLUMNS)} fields, got {len(parts)}")
        ts_raw, o_raw, h_raw, l_raw, c_raw, v_raw = parts

        if is_d1:
            try:
                label_dt = datetime.strptime(ts_raw, TIME_FORMAT)
            except ValueError:
                raise CandleCsvError(f"{path.name} line {idx}: bad datetime {ts_raw!r} (expected {TIME_FORMAT})")
            if label_dt.time() != time(0, 0, 0):
                raise CandleCsvError(f"{path.name} line {idx}: D1 label must be a date at 00:00:00, got {ts_raw!r}")
            dt = d1_open_utc(label_dt.date())   # Sydney 07:00 on the label date, as UTC
        else:
            try:
                dt = datetime.strptime(ts_raw, TIME_FORMAT).replace(tzinfo=timezone.utc)
            except ValueError:
                raise CandleCsvError(f"{path.name} line {idx}: bad datetime {ts_raw!r} (expected {TIME_FORMAT} UTC)")

        if dt in seen:
            raise CandleCsvError(f"{path.name} line {idx}: duplicate timestamp {ts_raw}")
        if prev_dt is not None and dt <= prev_dt:
            raise CandleCsvError(f"{path.name} line {idx}: timestamp {ts_raw} is not after the previous row")
        seen.add(dt)
        prev_dt = dt

        o = _parse_number(o_raw, "open", idx, path, positive=True)
        h = _parse_number(h_raw, "high", idx, path, positive=True)
        l = _parse_number(l_raw, "low", idx, path, positive=True)
        c = _parse_number(c_raw, "close", idx, path, positive=True)
        if h < max(o, c, l) or l > min(o, c, h):
            raise CandleCsvError(f"{path.name} line {idx}: OHLC inconsistent (o={o} h={h} l={l} c={c})")

        if v_raw.strip() == "":
            vol = math.nan                      # unavailable, not zero
        else:
            vol = _parse_number(v_raw, "volume", idx, path, positive=False)

        rows.append({"datetime": dt, "open": o, "high": h, "low": l, "close": c, "volume": vol})

    raw_rows = len(rows)
    if is_d1:
        # D1 is trimmed on the session CLOSE instant, not the label or open.
        rows = [r for r in rows if d1_close_utc(r["datetime"]) <= end_utc]
    else:
        rows = [r for r in rows if r["datetime"] <= end_utc]
    trimmed = raw_rows - len(rows)

    if not rows:
        raise CandleCsvError(f"{path.name}: no rows at or before {end_utc.isoformat()}")

    df = pd.DataFrame(rows)
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
    info = {"raw_rows": raw_rows, "trimmed_rows": trimmed, "rows": len(df)}
    return df, info


def tf_from_filename(path: Path) -> str:
    """'XAUUSD_H1.csv' -> 'H1'."""
    stem = Path(path).stem
    tf = stem.rsplit("_", 1)[-1]
    if tf not in BAR_HOURS:
        raise CandleCsvError(f"{Path(path).name}: unknown timeframe {tf!r}")
    return tf


def gap_report(df: pd.DataFrame, tf: str) -> Dict[str, int]:
    """
    Classify gaps between consecutive bars. Nothing is filled.

    rollover: one bar missing, i.e. the daily H1 break (kept as is).
    weekend_or_holiday: longer gap of more than 2 bars (kept as is).
    other_short: any other gap of at least one bar (kept as is).
    """
    step_h = BAR_HOURS[tf]
    deltas = df["datetime"].diff().dt.total_seconds().div(3600).dropna()
    report = {"rollover": 0, "weekend_or_holiday": 0, "other_short": 0}
    for d in deltas:
        if d <= step_h:
            continue
        missing = int(round(d / step_h)) - 1
        if missing == 1:
            report["rollover"] += 1
        elif d >= 48:
            report["weekend_or_holiday"] += 1
        else:
            report["other_short"] += 1
    return report


def load_all(data_dir: Path) -> Dict[str, Tuple[pd.DataFrame, Dict[str, int]]]:
    """Load the six required files from data_dir. Raises if any is missing or invalid."""
    data_dir = Path(data_dir)
    out: Dict[str, Tuple[pd.DataFrame, Dict[str, int]]] = {}
    for name in REQUIRED_FILES:
        out[name] = load_candle_csv(data_dir / name)
    return out
