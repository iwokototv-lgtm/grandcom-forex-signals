"""
Focused tests for the D1 Sydney-session convention.

Convention: label D = Australia/Sydney calendar date. Session = 07:00 Sydney on D
to 07:00 Sydney on D+1 (end exclusive). AEDT: 20:00 UTC on D-1 to 20:00 UTC on D.
AEST: 21:00 UTC on D-1 to 21:00 UTC on D. DST change sessions are 23 or 25 hours.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from d1_session import D1SessionError, d1_close_utc, d1_label, d1_open_utc

UTC = timezone.utc


def u(*args):
    return datetime(*args, tzinfo=UTC)


# ── helper: normal sessions ──────────────────────────────────────────────────

def test_aedt_session_closes_20_utc_same_date():
    # 2026-11-30 is AEDT (Sydney +11).
    assert d1_open_utc(datetime(2026, 11, 30).date()) == u(2026, 11, 29, 20)
    assert d1_close_utc(u(2026, 11, 29, 20)) == u(2026, 11, 30, 20)


def test_aest_session_closes_21_utc_same_date():
    # 2025-06-30 is AEST (Sydney +10): spec example.
    assert d1_close_utc(u(2025, 6, 29, 21)) == u(2025, 6, 30, 21)


def test_label_2025_06_30_closes_at_21_utc():
    close = d1_close_utc(d1_open_utc(datetime(2025, 6, 30).date()))
    assert close == u(2025, 6, 30, 21, 0)


def test_label_2025_09_30_closes_before_b2_and_label_10_01_opens_before_b2():
    b2 = u(2025, 10, 1, 0)  # B2 = 2025-10-01 00:00 UTC (spec 4.2)
    close_0930 = d1_close_utc(d1_open_utc(datetime(2025, 9, 30).date()))
    assert close_0930 == u(2025, 9, 30, 21)      # AEST
    assert close_0930 < b2
    # Label 2025-10-01 is still AEST, so its session opens 2025-09-30 21:00 UTC,
    # which is BEFORE B2, yet it closes after B2. A close-based split puts it on
    # the OOS side; an open-based split would not.
    open_1001 = d1_open_utc(datetime(2025, 10, 1).date())
    assert open_1001 == u(2025, 9, 30, 21)
    assert open_1001 < b2
    assert d1_close_utc(open_1001) == u(2025, 10, 1, 21)
    assert d1_close_utc(open_1001) > b2


# ── DST transition sessions ──────────────────────────────────────────────────

def test_spring_dst_session_is_23_hours():
    # AEST -> AEDT at 02:00 on Sunday 2025-10-05. The transition falls inside the
    # label 2025-10-04 session (07:00 AEST 10-04 to 07:00 AEDT 10-05): 23 h.
    open_ = d1_open_utc(datetime(2025, 10, 4).date())
    close = d1_close_utc(open_)
    assert open_ == u(2025, 10, 3, 21)
    assert close == u(2025, 10, 4, 20)
    assert close - open_ == timedelta(hours=23)


def test_autumn_dst_session_is_25_hours():
    # AEDT -> AEST at 03:00 on Sunday 2026-04-05. The transition falls inside the
    # label 2026-04-04 session (07:00 AEDT 04-04 to 07:00 AEST 04-05): 25 h.
    open_ = d1_open_utc(datetime(2026, 4, 4).date())
    close = d1_close_utc(open_)
    assert open_ == u(2026, 4, 3, 20)
    assert close == u(2026, 4, 4, 21)
    assert close - open_ == timedelta(hours=25)


def test_non_dst_day_is_24_hours():
    open_ = d1_open_utc(datetime(2026, 1, 15).date())
    assert d1_close_utc(open_) - open_ == timedelta(hours=24)


# ── helper: invalid input ────────────────────────────────────────────────────

def test_label_rejects_non_0700_sydney_instant():
    with pytest.raises(D1SessionError):
        d1_label(u(2025, 6, 30, 0))   # UTC midnight is not a D1 session open


def test_label_round_trip():
    for d in [datetime(2025, 6, 30).date(), datetime(2026, 4, 5).date(), datetime(2026, 11, 30).date()]:
        assert d1_label(d1_open_utc(d)) == d


# ── loader ───────────────────────────────────────────────────────────────────

def _write(tmp: Path, name: str, body: str) -> Path:
    p = tmp / name
    p.write_text("datetime,open,high,low,close,volume\n" + body, encoding="utf-8")
    return p


def test_loader_parses_d1_label_as_sydney_session_open(tmp_path):
    from csv_candle_loader import load_candle_csv
    p = _write(tmp_path, "XAUUSD_D1.csv", "2025-06-30 00:00:00,2000,2010,1990,2005,\n")
    df, _ = load_candle_csv(p, end_utc=u(2026, 11, 30, 23, 59, 59))
    assert df["datetime"].iloc[0].to_pydatetime() == u(2025, 6, 29, 21)


def test_loader_trims_d1_on_close_not_label(tmp_path):
    from csv_candle_loader import load_candle_csv
    body = ("2026-11-30 00:00:00,2000,2010,1990,2005,\n"
            "2026-12-01 00:00:00,2005,2015,1995,2010,\n")
    p = _write(tmp_path, "XAUUSD_D1.csv", body)
    df, info = load_candle_csv(p, end_utc=u(2026, 11, 30, 23, 59, 59))
    # Label 2026-12-01 opens 2026-11-30 20:00 UTC (<= end) but closes 2026-12-01 20:00 UTC.
    assert info["trimmed_rows"] == 1
    assert len(df) == 1
    assert df["datetime"].iloc[0].to_pydatetime() == u(2026, 11, 29, 20)


def test_loader_rejects_d1_label_with_time(tmp_path):
    from csv_candle_loader import CandleCsvError, load_candle_csv
    p = _write(tmp_path, "XAUUSD_D1.csv", "2025-06-30 21:00:00,2000,2010,1990,2005,\n")
    with pytest.raises(CandleCsvError):
        load_candle_csv(p, end_utc=u(2026, 11, 30, 23, 59, 59))


def test_loader_leaves_h1_unchanged(tmp_path):
    from csv_candle_loader import load_candle_csv
    p = _write(tmp_path, "XAUUSD_H1.csv", "2025-06-30 00:00:00,2000,2010,1990,2005,\n")
    df, _ = load_candle_csv(p, end_utc=u(2026, 11, 30, 23, 59, 59))
    assert df["datetime"].iloc[0].to_pydatetime() == u(2025, 6, 30, 0)


# ── backtest and validation paths agree with the helper ──────────────────────

LABELS = [datetime(2025, 6, 30).date(), datetime(2025, 9, 30).date(),
          datetime(2025, 10, 1).date(), datetime(2025, 10, 5).date(),
          datetime(2026, 4, 5).date(), datetime(2026, 11, 30).date()]


def test_backtest_close_matches_helper():
    from backtest_production_signal import _get_bar_close_time, TF_DAILY
    for d in LABELS:
        open_ = d1_open_utc(d)
        assert _get_bar_close_time(open_, TF_DAILY) == d1_close_utc(open_)


def test_validation_close_matches_helper():
    from backtest_validation import bar_close_time
    for d in LABELS:
        open_ = d1_open_utc(d)
        assert bar_close_time(open_, "1day") == d1_close_utc(open_)


def test_loader_backtest_validation_consistent(tmp_path):
    from csv_candle_loader import load_candle_csv
    from backtest_production_signal import _get_bar_close_time, TF_DAILY
    from backtest_validation import bar_close_time
    p = _write(tmp_path, "XAUUSD_D1.csv",
               "2025-06-30 00:00:00,2000,2010,1990,2005,\n"
               "2025-09-30 00:00:00,2000,2010,1990,2005,\n")
    df, _ = load_candle_csv(p, end_utc=u(2026, 11, 30, 23, 59, 59))
    for ts in df["datetime"]:
        o = ts.to_pydatetime()
        assert _get_bar_close_time(o, TF_DAILY) == bar_close_time(o, "1day") == d1_close_utc(o)
    assert d1_close_utc(df["datetime"].iloc[0].to_pydatetime()) == u(2025, 6, 30, 21)


def test_h1_close_unchanged_in_backtest_and_validation():
    from backtest_production_signal import _get_bar_close_time, TF_1H
    from backtest_validation import bar_close_time
    o = u(2025, 6, 30, 0)
    assert _get_bar_close_time(o, TF_1H) == o + timedelta(hours=1)
    assert bar_close_time(o, "1h") == o + timedelta(hours=1)
