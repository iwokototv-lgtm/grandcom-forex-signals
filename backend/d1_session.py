"""
D1 session convention (Australia/Sydney).

A D1 candle is labelled with its Sydney calendar date D. The session runs from
07:00 Sydney time on D to 07:00 Sydney time on D+1, end exclusive. In UTC that
is 20:00 on D-1 to 20:00 on D during AEDT, and 21:00 on D-1 to 21:00 on D during
AEST. Sessions that cross a DST change are 23 or 25 elapsed hours long.

This module only defines the time window. It says nothing about when gold
trades inside it.

Conventions used here:
- The open instant of a D1 bar is 07:00 Sydney time on its label date, in UTC.
- The close instant is 07:00 Sydney time on the label date plus one day, in UTC.
- 07:00 local time is never inside a DST gap (transitions are at 02:00 or 03:00
  local), so both instants are unambiguous.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")
SESSION_LOCAL_HOUR = 7
_UTC = timezone.utc


class D1SessionError(ValueError):
    """Raised when a datetime is not a valid D1 session open."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC)


def d1_open_utc(label: date) -> datetime:
    """UTC open instant of the D1 session labelled *label* (Sydney 07:00 on that date)."""
    local = datetime.combine(label, time(SESSION_LOCAL_HOUR, 0), tzinfo=SYDNEY)
    return local.astimezone(_UTC)


def d1_label(open_utc: datetime) -> date:
    """Sydney label date of a D1 session whose open instant is *open_utc*.

    Raises D1SessionError unless the instant is exactly 07:00 Sydney time.
    """
    local = _as_utc(open_utc).astimezone(SYDNEY)
    if local.hour != SESSION_LOCAL_HOUR or local.minute != 0 or local.second != 0 or local.microsecond != 0:
        raise D1SessionError(f"not a D1 session open (07:00 Sydney): {open_utc.isoformat()}")
    return local.date()


def d1_close_utc(open_utc: datetime) -> datetime:
    """UTC close instant of the D1 session that opens at *open_utc*.

    The close is 07:00 Sydney time on label+1. Elapsed length is 23 or 25 hours
    on DST change days, otherwise 24.
    """
    label = d1_label(open_utc)
    next_label = label + timedelta(days=1)
    local = datetime.combine(next_label, time(SESSION_LOCAL_HOUR, 0), tzinfo=SYDNEY)
    return local.astimezone(_UTC)
