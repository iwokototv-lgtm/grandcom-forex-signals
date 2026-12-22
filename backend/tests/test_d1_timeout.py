from datetime import datetime, timedelta, timezone

import d1_timeout as t
from d1_session import d1_close_utc, d1_open_utc
from datetime import date

UTC = timezone.utc


def _closes(start_label, n):
    out = []
    lbl = start_label
    for _ in range(n):
        out.append(d1_close_utc(d1_open_utc(lbl)))
        lbl = lbl + timedelta(days=1)
    return out


def test_deadline_is_240_elapsed_hours_across_dst():
    # AEDT -> AEST change on 2026-04-05 (Sydney): UTC arithmetic is still elapsed time
    fill = datetime(2026, 3, 30, 20, 0, tzinfo=UTC)
    assert t.deadline_for(fill) == fill + timedelta(hours=240)
    assert t.deadline_for(fill) == datetime(2026, 4, 9, 20, 0, tzinfo=UTC)


def test_nearest_close_selects_closest_not_later_substitute():
    closes = _closes(date(2026, 1, 5), 20)
    d = closes[10] + timedelta(minutes=20)
    assert t.nearest_close(d, closes) == closes[10]


def test_complete_when_within_one_hour_and_inclusive_boundary():
    closes = _closes(date(2026, 1, 5), 20)
    fill = closes[0] - timedelta(hours=240) + timedelta(hours=1)  # deadline = closes[0]+1h
    status, c, dev = t.resolve_exit(fill, closes, end_utc=datetime(2030, 1, 1, tzinfo=UTC))
    assert status == t.COMPLETE and c == closes[0] and dev == timedelta(hours=-1)


def test_incomplete_when_more_than_one_hour_away_and_no_substitution():
    closes = _closes(date(2026, 1, 5), 20)
    # deadline lies 6 h after closes[0]'s close and before closes[1]; nearest is closes[1]? keep explicit
    deadline = closes[0] + timedelta(hours=12)  # 12 h from both neighbours
    fill = deadline - timedelta(hours=240)
    status, c, dev = t.resolve_exit(fill, closes, end_utc=datetime(2030, 1, 1, tzinfo=UTC))
    assert status == t.INCOMPLETE and c is None and abs(dev) > timedelta(hours=1)


def test_deadline_beyond_end_is_ineligible_not_simulated():
    closes = _closes(date(2026, 1, 5), 5)
    fill = closes[-1]
    # fill = 2026-01-09 20:00Z; deadline = 2026-01-19 20:00Z, after end 2026-01-19 12:00Z
    status, c, dev = t.resolve_exit(fill, closes, end_utc=datetime(2026, 1, 19, 12, tzinfo=UTC))
    assert status == t.INELIGIBLE_BEYOND_END and c is None


def test_no_closes_is_incomplete():
    fill = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
    status, c, _ = t.resolve_exit(fill, [], end_utc=datetime(2030, 1, 1, tzinfo=UTC))
    assert status == t.INCOMPLETE and c is None


def test_next_entry_open_is_first_open_at_or_after_decision_close():
    opens = [d1_open_utc(date(2026, 1, 5) + timedelta(days=i)) for i in range(5)]
    dec_close = d1_close_utc(opens[1])  # close of session 1 == open of session 2
    assert t.next_entry_open(dec_close, opens) == opens[2]
    assert t.next_entry_open(dec_close + timedelta(seconds=1), opens) == opens[3]
    assert t.next_entry_open(opens[-1] + timedelta(days=5), opens) is None


def test_h4_and_h1_timeout_constants_unchanged():
    import backtest_production_signal as bps
    assert bps.TIMEOUT_CANDLES == 60
