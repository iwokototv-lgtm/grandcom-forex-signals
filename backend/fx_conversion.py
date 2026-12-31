"""
EURUSD H1 Bid-close FX lookup for research USD accounting.

Standalone module: standard library only. No network, no MongoDB, no Railway
services, no file I/O. Callers supply already-validated candle data in memory.

Conventions (approved design):
  * Pair EURUSD, timeframe H1, price field Bid close.
  * Rate convention USD_per_EUR: 1 EUR = rate USD.
      EUR -> USD : amount_usd = amount_eur * rate
      USD -> EUR : amount_eur = amount_usd / rate
  * An H1 candle opening at T closes at T + 1h. The candle is "fully closed" at
    its close time. A lookup at event time E uses the latest candle whose close
    time is <= E (a candle closing exactly at E is eligible). No future rates,
    no substitution from other candles.
  * Stale: a rate whose age (event minus candle close) is strictly greater than
    120 minutes AND the event falls inside the research trading window is flagged
    stale and RETAINED. Age is recorded even during scheduled closures.
  * Research trading window (provisional, NOT verified Vantage trading hours and
    NOT a broker holiday calendar): Sunday 17:00 America/New_York (inclusive) to
    Friday 17:00 America/New_York (exclusive), continuous in between. Converted to
    UTC through zoneinfo, so DST transitions are handled from the real offsets.
"""

from __future__ import annotations

import bisect
import hashlib
import math
import numbers
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

FX_SYMBOL = "EURUSD"
FX_TIMEFRAME = "H1"
FX_PRICE_FIELD = "bid_close"
FX_RATE_CONVENTION = "USD_per_EUR"
FX_BASE_CURRENCY = "EUR"
FX_QUOTE_CURRENCY = "USD"
FX_BAR_DURATION = timedelta(hours=1)
FX_STALE_THRESHOLD_MINUTES = 120.0

NY_TZ = ZoneInfo("America/New_York")
WINDOW_OPEN_LOCAL = time(17, 0)    # Sunday 17:00 NY, inclusive
WINDOW_CLOSE_LOCAL = time(17, 0)   # Friday 17:00 NY, exclusive

# Reason codes (stable strings for audit and rejection counters).
FX_MISSING = "FX_MISSING"                       # no fully closed candle at or before event
FX_BEYOND_COVERAGE = "FX_BEYOND_COVERAGE"       # event after the validated coverage end (dataset exhausted)
FX_INVALID = "FX_INVALID"                       # generic invalid FX (used for run-level failures)
FX_RATE_INVALID = "FX_RATE_INVALID"             # rate not finite, not > 0, or not numeric
FX_TS_INVALID = "FX_TS_INVALID"                 # not a datetime, or length mismatch
FX_TS_NAIVE = "FX_TS_NAIVE"                     # tzinfo missing or no UTC offset
FX_TS_NOT_UTC = "FX_TS_NOT_UTC"                 # tz-aware but offset is not zero
FX_TS_NOT_HOUR_ALIGNED = "FX_TS_NOT_HOUR_ALIGNED"  # H1 candle open not on the hour
FX_TS_DUPLICATE = "FX_TS_DUPLICATE"             # same candle open twice in a row
FX_TS_UNORDERED = "FX_TS_UNORDERED"             # candle opens not strictly increasing


class FxError(Exception):
    """Base error. `code` is a stable reason string (see module constants)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FxMissing(FxError):
    """No fully closed FX candle exists at or before the requested event."""

    def __init__(self, message: str):
        super().__init__(FX_MISSING, message)


class FxBeyondCoverage(FxMissing):
    """Event is after the validated coverage end. This is dataset exhaustion, not a stale rate.
    Subclasses FxMissing so existing entry-reject and exit/mark-fatal handling is unchanged."""

    def __init__(self, message: str):
        FxError.__init__(self, FX_BEYOND_COVERAGE, message)


class FxInvalid(FxError):
    """Invalid timestamp, series, or rate. `code` says which check failed."""

    def __init__(self, code: str, message: str):
        super().__init__(code, message)


def require_utc(ts: Any, label: str = "timestamp") -> datetime:
    """Return ts as an aware UTC datetime, or raise FxInvalid with a specific code."""
    if not isinstance(ts, datetime):
        raise FxInvalid(FX_TS_INVALID, f"{label} is not a datetime: {type(ts).__name__}")
    offset = ts.utcoffset()
    if offset is None:
        raise FxInvalid(FX_TS_NAIVE, f"{label} is naive (no tzinfo): {ts!r}")
    if offset != timedelta(0):
        raise FxInvalid(FX_TS_NOT_UTC, f"{label} is not UTC (offset {offset}): {ts!r}")
    return ts.astimezone(timezone.utc)


def validate_rate(value: Any, label: str = "rate") -> float:
    """Return value as float if it is a finite, strictly positive real number."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise FxInvalid(FX_RATE_INVALID, f"{label} is not numeric: {type(value).__name__}")
    v = float(value)
    if not math.isfinite(v):
        raise FxInvalid(FX_RATE_INVALID, f"{label} is not finite: {v!r}")
    if v <= 0.0:
        raise FxInvalid(FX_RATE_INVALID, f"{label} is not strictly positive: {v!r}")
    return v


def is_trading_time(ts: Any) -> bool:
    """
    Research weekly window in New York local time.
      Mon-Thu        : open all day
      Friday         : open before 17:00, closed from 17:00
      Saturday       : closed
      Sunday         : closed before 17:00, open from 17:00
    No broker holiday calendar is applied.
    """
    local = require_utc(ts, "event").astimezone(NY_TZ)
    wd = local.weekday()          # Monday=0 ... Sunday=6
    t = local.time()
    if wd <= 3:
        return True
    if wd == 4:
        return t < WINDOW_CLOSE_LOCAL
    if wd == 5:
        return False
    return t >= WINDOW_OPEN_LOCAL  # Sunday


def usd_to_eur(amount_usd: float, rate: Any) -> float:
    """Convert a USD amount to EUR with a USD_per_EUR rate."""
    return float(amount_usd) / validate_rate(rate)


def eur_to_usd(amount_eur: float, rate: Any) -> float:
    """Convert a EUR amount to USD with a USD_per_EUR rate."""
    return float(amount_eur) * validate_rate(rate)


@dataclass(frozen=True)
class FxRate:
    """One lookup result with its audit fields."""
    rate: float                   # USD per 1 EUR
    event_utc: datetime
    fx_bar_open_utc: datetime
    fx_bar_close_utc: datetime
    age_minutes: float            # event minus fx_bar_close_utc, minutes (>= 0)
    in_trading_window: bool       # research window at the event time
    stale: bool                   # age > 120 min AND in_trading_window
    source_name: str
    source_sha256: str
    symbol: str = FX_SYMBOL
    timeframe: str = FX_TIMEFRAME
    price_field: str = FX_PRICE_FIELD
    rate_convention: str = FX_RATE_CONVENTION
    base_currency: str = FX_BASE_CURRENCY
    quote_currency: str = FX_QUOTE_CURRENCY

    def to_audit_dict(self) -> Dict[str, Any]:
        """Flat JSON-safe audit record. Every field is present."""
        return {
            "fx_symbol": self.symbol,
            "fx_timeframe": self.timeframe,
            "fx_price_field": self.price_field,
            "fx_rate_convention": self.rate_convention,
            "fx_base_currency": self.base_currency,
            "fx_quote_currency": self.quote_currency,
            "fx_rate": self.rate,
            "fx_event_utc": self.event_utc.isoformat(),
            "fx_bar_open_utc": self.fx_bar_open_utc.isoformat(),
            "fx_bar_close_utc": self.fx_bar_close_utc.isoformat(),
            "fx_age_minutes": self.age_minutes,
            "fx_in_trading_window": self.in_trading_window,
            "fx_stale": self.stale,
            "fx_source_name": self.source_name,
            "fx_source_sha256": self.source_sha256,
        }


class EurUsdH1Series:
    """
    In-memory EURUSD H1 Bid-close series.

    open_times_utc : H1 candle OPEN times, aware UTC, on the hour, strictly increasing.
    bid_close      : Bid close of each candle, finite and > 0, same length.
    source_name    : label recorded in audit output (no file is read here).
    """

    def __init__(self, open_times_utc: Sequence[Any], bid_close: Sequence[Any],
                 source_name: str = "synthetic", coverage_end_utc: Optional[Any] = None):
        if len(open_times_utc) != len(bid_close):
            raise FxInvalid(FX_TS_INVALID,
                            f"length mismatch: {len(open_times_utc)} timestamps, {len(bid_close)} rates")
        if len(open_times_utc) == 0:
            raise FxMissing("empty EURUSD series")
        opens: List[datetime] = []
        rates: List[float] = []
        prev = None
        for i, (raw_ts, raw_rate) in enumerate(zip(open_times_utc, bid_close)):
            u = require_utc(raw_ts, f"row {i} open")
            if u.minute or u.second or u.microsecond:
                raise FxInvalid(FX_TS_NOT_HOUR_ALIGNED, f"row {i} open not on the hour: {u.isoformat()}")
            if prev is not None:
                if u == prev:
                    raise FxInvalid(FX_TS_DUPLICATE, f"row {i} duplicates {u.isoformat()}")
                if u < prev:
                    raise FxInvalid(FX_TS_UNORDERED, f"row {i} {u.isoformat()} precedes previous row")
            prev = u
            opens.append(u)
            rates.append(validate_rate(raw_rate, f"row {i} bid_close"))
        self._opens = opens
        self._closes = [o + FX_BAR_DURATION for o in opens]
        self._rates = rates
        self.source_name = source_name
        self.source_sha256 = _fingerprint(opens, rates)
        self.coverage_end_utc: Optional[datetime] = None
        if coverage_end_utc is not None:
            cov = require_utc(coverage_end_utc, "coverage_end")
            if cov < self._closes[0] or cov > self._closes[-1]:
                raise FxInvalid(FX_INVALID,
                                f"coverage_end {cov.isoformat()} outside series closes "
                                f"[{self._closes[0].isoformat()}, {self._closes[-1].isoformat()}]")
            self.coverage_end_utc = cov

    def __len__(self) -> int:
        return len(self._opens)

    @property
    def first_close_utc(self) -> datetime:
        return self._closes[0]

    @property
    def last_close_utc(self) -> datetime:
        return self._closes[-1]

    def lookup(self, event_utc: Any) -> FxRate:
        """
        Latest fully closed candle at or before event_utc (no look-ahead).
        Raises FxMissing when no candle has closed by then, FxInvalid for a bad timestamp.
        """
        ev = require_utc(event_utc, "event")
        if self.coverage_end_utc is not None and ev > self.coverage_end_utc:
            raise FxBeyondCoverage(
                f"event {ev.isoformat()} is after validated FX coverage end "
                f"{self.coverage_end_utc.isoformat()}; the final candle is not reused beyond coverage")
        k = bisect.bisect_right(self._closes, ev) - 1
        if k < 0:
            raise FxMissing(
                f"no fully closed EURUSD H1 candle at or before {ev.isoformat()}; "
                f"first candle closes {self._closes[0].isoformat()}")
        age_min = (ev - self._closes[k]).total_seconds() / 60.0
        in_window = is_trading_time(ev)
        return FxRate(
            rate=self._rates[k],
            event_utc=ev,
            fx_bar_open_utc=self._opens[k],
            fx_bar_close_utc=self._closes[k],
            age_minutes=age_min,
            in_trading_window=in_window,
            stale=in_window and age_min > FX_STALE_THRESHOLD_MINUTES,
            source_name=self.source_name,
            source_sha256=self.source_sha256,
        )


def _fingerprint(opens: Sequence[datetime], rates: Sequence[float]) -> str:
    h = hashlib.sha256()
    h.update(f"fx-series|{FX_SYMBOL}|{FX_TIMEFRAME}|{FX_PRICE_FIELD}|{FX_RATE_CONVENTION}\n".encode())
    for o, r in zip(opens, rates):
        h.update(f"{o.isoformat()}|{r!r}\n".encode())
    return h.hexdigest()
