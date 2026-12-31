"""
Standalone validated loader for a historical EURUSD H1 Bid-close dataset.

Input is the CANONICAL, already UTC-normalised schema only:

    datetime,open,high,low,close,volume

  datetime : UTC candle OPEN, "YYYY-MM-DD HH:MM:SS", on the hour. Scheduled close = open + 1 hour.
  open/high/low/close : EURUSD Bid prices; close is the Bid close used as the rate (USD per EUR).
  volume   : may be blank; if present it must be a finite number >= 0.

This module does NOT convert broker server time to UTC. The original MT5 export is not the
canonical dataset; converting it needs a verified server-time convention, which is not established.

Nothing is sorted, interpolated, forward-filled or repaired. Any violation raises FxInvalid
with a specific code. Unexplained gaps are recorded in the provenance, not repaired.

Checksum: the caller must supply the expected SHA-256 of the raw file bytes. The file is
verified before it is parsed; a mismatch is fatal.
"""

import csv
import hashlib
import io
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fx_conversion import (
    FX_BAR_DURATION,
    FX_BASE_CURRENCY,
    FX_INVALID,
    FX_PRICE_FIELD,
    FX_QUOTE_CURRENCY,
    FX_RATE_CONVENTION,
    FX_SYMBOL,
    FX_TIMEFRAME,
    EurUsdH1Series,
    FxBeyondCoverage,
    FxInvalid,
    FxMissing,
    is_trading_time,
    require_utc,
)

CANONICAL_HEADER = ("datetime", "open", "high", "low", "close", "volume")
TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

# Loader-specific failure codes (stable strings, reported in exceptions).
FX_FILE_MISSING = "FX_FILE_MISSING"
FX_CHECKSUM_MISMATCH = "FX_CHECKSUM_MISMATCH"
FX_HEADER_INVALID = "FX_HEADER_INVALID"
FX_ROW_INVALID = "FX_ROW_INVALID"
FX_OHLC_INVALID = "FX_OHLC_INVALID"
FX_VOLUME_INVALID = "FX_VOLUME_INVALID"
FX_TIMESTAMP_FORMAT = "FX_TIMESTAMP_FORMAT"
FX_CONFIG_INVALID = "FX_CONFIG_INVALID"

# Conservative XAUEUR conversion requirements (established before Stage 7B). Not moved by this module.
CONVERSION_EARLIEST_H1_ENTRY_UTC = datetime(2024, 1, 8, 0, 0, tzinfo=timezone.utc)
CONVERSION_EARLIEST_H4_ENTRY_UTC = datetime(2024, 1, 24, 12, 0, tzinfo=timezone.utc)
CONVERSION_LATEST_VALUATION_UTC = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class LoadedFxHistory:
    """A validated EURUSD series with its source identity and coverage metadata."""
    series: EurUsdH1Series
    provenance: Dict[str, Any] = field(default_factory=dict)


def _parse_utc_open(text: str, row_no: int) -> datetime:
    if not TIMESTAMP_PATTERN.match(text):
        raise FxInvalid(FX_TIMESTAMP_FORMAT,
                        f"row {row_no}: datetime {text!r} is not 'YYYY-MM-DD HH:MM:SS'")
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise FxInvalid(FX_TIMESTAMP_FORMAT, f"row {row_no}: datetime {text!r} invalid: {exc}") from exc
    if parsed.minute or parsed.second:
        raise FxInvalid("FX_TS_NOT_HOUR_ALIGNED", f"row {row_no}: open {text} not on the hour")
    return parsed


def _parse_price(text: str, label: str, row_no: int) -> float:
    try:
        v = float(text)
    except (TypeError, ValueError) as exc:
        raise FxInvalid(FX_OHLC_INVALID, f"row {row_no}: {label} {text!r} is not numeric") from exc
    if not math.isfinite(v) or v <= 0.0:
        raise FxInvalid(FX_OHLC_INVALID, f"row {row_no}: {label} {text!r} must be finite and > 0")
    return v


def _check_ohlc(o: float, h: float, l: float, c: float, row_no: int) -> None:
    if h < max(o, c, l):
        raise FxInvalid(FX_OHLC_INVALID, f"row {row_no}: high {h} is below open/close/low")
    if l > min(o, c, h):
        raise FxInvalid(FX_OHLC_INVALID, f"row {row_no}: low {l} is above open/close/high")


def _parse_volume(text: str, row_no: int) -> Optional[float]:
    if text.strip() == "":
        return None
    try:
        v = float(text)
    except (TypeError, ValueError) as exc:
        raise FxInvalid(FX_VOLUME_INVALID, f"row {row_no}: volume {text!r} is not numeric") from exc
    if not math.isfinite(v) or v < 0.0:
        raise FxInvalid(FX_VOLUME_INVALID, f"row {row_no}: volume {text!r} must be finite and >= 0")
    return v


def _gap_report(opens: List[datetime]) -> Dict[str, Any]:
    """Describe gaps between consecutive opens. Gaps are reported, never filled."""
    gap_count = 0
    missing_hours = 0
    trading_missing_hours = 0
    largest = 0
    for prev, cur in zip(opens, opens[1:]):
        steps = int((cur - prev) / FX_BAR_DURATION)
        if steps > 1:
            gap_count += 1
            n_missing = steps - 1
            missing_hours += n_missing
            largest = max(largest, n_missing)
            for i in range(1, steps):
                if is_trading_time(prev + i * FX_BAR_DURATION):
                    trading_missing_hours += 1
    return {
        "gap_count": gap_count,
        "missing_hours": missing_hours,
        "trading_missing_hours": trading_missing_hours,
        "largest_gap_hours": largest,
    }


def load_canonical_fx_h1(path: str, expected_sha256: str, coverage_end_utc: Any) -> LoadedFxHistory:
    """
    Load and validate one canonical EURUSD H1 Bid-close CSV.

    expected_sha256 : required SHA-256 (lowercase hex) of the raw file bytes; verified before parsing.
    coverage_end_utc: required validated coverage end (aware UTC). Events after it are rejected.
    """
    if not isinstance(expected_sha256, str) or not SHA256_PATTERN.match(expected_sha256):
        raise FxInvalid(FX_CONFIG_INVALID, "expected_sha256 must be 64 lowercase hex characters")
    if coverage_end_utc is None:
        raise FxInvalid(FX_CONFIG_INVALID, "coverage_end_utc is required")
    cov = require_utc(coverage_end_utc, "coverage_end")

    if not os.path.isfile(path):
        raise FxInvalid(FX_FILE_MISSING, f"FX history file not found: {path!r}")
    with open(path, "rb") as fh:
        raw = fh.read()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha256:
        raise FxInvalid(FX_CHECKSUM_MISMATCH,
                        f"FX history SHA-256 {actual} does not match expected {expected_sha256}")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FxInvalid(FX_HEADER_INVALID, f"FX history is not UTF-8: {exc}") from exc
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration as exc:
        raise FxInvalid(FX_HEADER_INVALID, "FX history file is empty") from exc
    if tuple(header) != CANONICAL_HEADER:
        raise FxInvalid(FX_HEADER_INVALID,
                        f"header {tuple(header)!r} does not equal canonical {CANONICAL_HEADER!r}")

    opens: List[datetime] = []
    rates: List[float] = []
    volume_blank = 0
    prev: Optional[datetime] = None
    for row_no, row in enumerate(reader, start=2):
        if len(row) != len(CANONICAL_HEADER):
            raise FxInvalid(FX_ROW_INVALID, f"row {row_no}: {len(row)} fields, expected {len(CANONICAL_HEADER)}")
        u = _parse_utc_open(row[0], row_no)
        if prev is not None:
            if u == prev:
                raise FxInvalid("FX_TS_DUPLICATE", f"row {row_no}: duplicate open {u.isoformat()}")
            if u < prev:
                raise FxInvalid("FX_TS_UNORDERED", f"row {row_no}: {u.isoformat()} precedes previous row")
        prev = u
        o = _parse_price(row[1], "open", row_no)
        h = _parse_price(row[2], "high", row_no)
        l = _parse_price(row[3], "low", row_no)
        c = _parse_price(row[4], "close", row_no)
        _check_ohlc(o, h, l, c, row_no)
        if _parse_volume(row[5], row_no) is None:
            volume_blank += 1
        opens.append(u)
        rates.append(c)

    if len(opens) < 2:
        raise FxInvalid(FX_INVALID, f"FX history has {len(opens)} data rows; at least 2 required")

    series = EurUsdH1Series(opens, rates, source_name=f"file:{os.path.basename(path)}",
                            coverage_end_utc=cov)
    provenance: Dict[str, Any] = {
        "fx_symbol": FX_SYMBOL,
        "fx_timeframe": FX_TIMEFRAME,
        "fx_price_field": FX_PRICE_FIELD,
        "fx_rate_convention": FX_RATE_CONVENTION,
        "fx_base_currency": FX_BASE_CURRENCY,
        "fx_quote_currency": FX_QUOTE_CURRENCY,
        "fx_timestamp_convention": "UTC candle open, scheduled close = open + 1h",
        "source_file_name": os.path.basename(path),
        "source_file_bytes": len(raw),
        "source_file_sha256": actual,
        "row_count": len(opens),
        "volume_blank_rows": volume_blank,
        "first_open_utc": opens[0].isoformat(),
        "last_open_utc": opens[-1].isoformat(),
        "first_close_utc": series.first_close_utc.isoformat(),
        "last_close_utc": series.last_close_utc.isoformat(),
        "coverage_end_utc": cov.isoformat(),
        "normalised_fingerprint": series.source_sha256,
    }
    provenance.update(_gap_report(opens))
    return LoadedFxHistory(series=series, provenance=provenance)


# Conversion event window classes (see check_conversion_coverage).
COVERAGE_INSIDE = "inside"


def check_conversion_coverage(loaded: LoadedFxHistory, earliest_event_utc: Any,
                              latest_event_utc: Any) -> Dict[str, Any]:
    """
    Preflight: every event in [earliest, latest] must lie inside validated coverage.

    Before the first fully closed candle -> FxMissing (no candle exists yet).
    After the validated coverage end     -> FxBeyondCoverage (dataset exhausted; the final
                                           candle is never reused beyond it).
    Inside coverage                       -> accepted. A market closure is NOT a coverage
                                           failure; stale-rate flagging is handled by lookup.
    """
    earliest = require_utc(earliest_event_utc, "earliest event")
    latest = require_utc(latest_event_utc, "latest event")
    if earliest > latest:
        raise FxInvalid(FX_INVALID, "earliest event is after latest event")
    series = loaded.series
    if series.coverage_end_utc is None:
        raise FxInvalid(FX_INVALID, "series has no validated coverage end")
    if earliest < series.first_close_utc:
        raise FxMissing(
            f"event {earliest.isoformat()} is before the first fully closed FX candle "
            f"(closes {series.first_close_utc.isoformat()})")
    if latest > series.coverage_end_utc:
        raise FxBeyondCoverage(
            f"event {latest.isoformat()} is after validated FX coverage end "
            f"{series.coverage_end_utc.isoformat()}")
    return {
        "coverage_check": COVERAGE_INSIDE,
        "checked_earliest_event_utc": earliest.isoformat(),
        "checked_latest_event_utc": latest.isoformat(),
        "coverage_end_utc": series.coverage_end_utc.isoformat(),
    }
