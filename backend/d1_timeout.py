"""
D1 research timeout rule (approved Alternative A).

Deadline = entry fill instant + 240 elapsed UTC hours. The available D1 session
close nearest to the deadline is used. If that close differs from the deadline by
more than one hour, the trade is INCOMPLETE and is excluded from performance
counts. No later or earlier close is substituted.

Pure functions only; no market data is read here.
"""

from __future__ import annotations

import bisect
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence, Tuple

DEADLINE_HOURS = 240
TOLERANCE = timedelta(hours=1)

COMPLETE = "COMPLETE"
INCOMPLETE = "INCOMPLETE"
INELIGIBLE_BEYOND_END = "INELIGIBLE_BEYOND_END"


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime; UTC instants required")
    return dt.astimezone(timezone.utc)


def deadline_for(fill_utc: datetime) -> datetime:
    """Fill instant plus 240 elapsed hours (UTC arithmetic is elapsed time)."""
    return _utc(fill_utc) + timedelta(hours=DEADLINE_HOURS)


def nearest_close(deadline: datetime, closes_utc: Sequence[datetime]) -> Optional[datetime]:
    """Nearest close to *deadline* from a sorted sequence of UTC close instants.

    Returns None when the sequence is empty. Ties are resolved to the earlier close
    only for selection; the status check below still marks such a trade INCOMPLETE
    whenever the distance exceeds one hour.
    """
    if not closes_utc:
        return None
    d = _utc(deadline)
    i = bisect.bisect_left(closes_utc, d)
    candidates = []
    if i < len(closes_utc):
        candidates.append(closes_utc[i])
    if i > 0:
        candidates.append(closes_utc[i - 1])
    return min(candidates, key=lambda c: abs(_utc(c) - d))


def resolve_exit(
    fill_utc: datetime,
    closes_utc: Sequence[datetime],
    end_utc: datetime,
) -> Tuple[str, Optional[datetime], Optional[timedelta]]:
    """Classify a trade's 240-hour timeout.

    Returns (status, exit_close_utc, deviation). status is one of
    INELIGIBLE_BEYOND_END (deadline after the data end; not simulated),
    INCOMPLETE (no close, or nearest close more than one hour away),
    or COMPLETE (exit at the nearest close, deviation <= one hour).
    """
    d = deadline_for(fill_utc)
    if d > _utc(end_utc):
        return INELIGIBLE_BEYOND_END, None, None
    c = nearest_close(d, closes_utc)
    if c is None:
        return INCOMPLETE, None, None
    dev = _utc(c) - d
    if abs(dev) > TOLERANCE:
        return INCOMPLETE, None, dev
    return COMPLETE, c, dev


def next_entry_open(decision_close: datetime, opens_utc: Sequence[datetime]) -> Optional[datetime]:
    """First D1 session open at or after the decision session close (fill at that open)."""
    i = bisect.bisect_left(opens_utc, _utc(decision_close))
    return opens_utc[i] if i < len(opens_utc) else None
