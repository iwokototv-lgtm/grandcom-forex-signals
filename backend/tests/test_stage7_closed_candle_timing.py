"""Task 7 B: closed-candle timing on the research historical path.

Covers: H1 slice boundary (forming bar excluded), D1 session close (25h and 23h DST sessions),
trend gate on a 25h session, non-session daily rows never admitted, missing bars never
admit future bars, H4 DST scheduled end, and the production trend-gate frame wiring.
"""
from datetime import datetime, timezone

import pandas as pd
import pytest

import backtest_production_signal as bps
import backtest_validation as bv
from ml_engine.mean_reversion_trend_gated import closed_daily_bars, trend_gate

UTC = timezone.utc


# ── H1 primary slice (forming bar excluded) ──────────────────────────────────

def _h1_frame():
    opens = pd.date_range("2026-02-20 00:00", periods=300, freq="h", tz="UTC")
    return pd.DataFrame({"datetime": opens, "close": range(300)})


def test_h1_decision_at_close_admits_bar_that_closed_at_that_instant():
    s = bps._slice_mtf_df(_h1_frame(), "1h", datetime(2026, 3, 2, 11, tzinfo=UTC), 100)
    assert s["datetime"].iloc[-1] == pd.Timestamp("2026-03-02 10:00", tz="UTC")  # closes 11:00


def test_h1_forming_bar_is_not_admitted():
    s = bps._slice_mtf_df(_h1_frame(), "1h", datetime(2026, 3, 2, 11, tzinfo=UTC), 100)
    assert pd.Timestamp("2026-03-02 11:00", tz="UTC") not in set(s["datetime"])


def test_h1_one_minute_before_close_excludes_bar():
    s = bps._slice_mtf_df(_h1_frame(), "1h", datetime(2026, 3, 2, 10, 59, tzinfo=UTC), 100)
    assert s["datetime"].iloc[-1] == pd.Timestamp("2026-03-02 09:00", tz="UTC")


def test_h1_close_time_is_open_plus_one_hour():
    assert bps._get_bar_close_time(datetime(2026, 3, 2, 10, tzinfo=UTC), "1h") == datetime(2026, 3, 2, 11, tzinfo=UTC)


# ── D1 session close (Sydney 07:00 next day) ─────────────────────────────────

def test_d1_standard_session_close():
    # Label 2 Mar 2026 opens 1 Mar 20:00Z (07:00 AEDT) and closes 2 Mar 20:00Z.
    assert bps._get_bar_close_time(datetime(2026, 3, 1, 20, tzinfo=UTC), "1day") == datetime(2026, 3, 2, 20, tzinfo=UTC)


def test_d1_25h_session_close_is_not_open_plus_24h():
    o = datetime(2026, 4, 3, 20, tzinfo=UTC)
    c = bps._get_bar_close_time(o, "1day")
    assert c == datetime(2026, 4, 4, 21, tzinfo=UTC)
    assert (c - o).total_seconds() == 25 * 3600


def test_d1_23h_session_close_on_spring_dst():
    o = datetime(2026, 10, 2, 21, tzinfo=UTC)
    c = bps._get_bar_close_time(o, "1day")
    assert c == datetime(2026, 10, 3, 20, tzinfo=UTC)
    assert (c - o).total_seconds() == 23 * 3600


def _daily(open_utc_list):
    idx = pd.DatetimeIndex(open_utc_list, tz="UTC")
    return pd.DataFrame({"close": [1.0 + i * 0.01 for i in range(len(idx))]}, index=idx)


def test_trend_gate_25h_bar_not_admitted_an_hour_early():
    dd = _daily([pd.Timestamp("2026-04-03 20:00", tz="UTC")])
    assert len(closed_daily_bars(dd, pd.Timestamp("2026-04-04 20:00", tz="UTC"))) == 0
    assert len(closed_daily_bars(dd, pd.Timestamp("2026-04-04 21:00", tz="UTC"))) == 1


def test_trend_gate_23h_bar_admitted_at_real_close():
    dd = _daily([pd.Timestamp("2026-10-02 21:00", tz="UTC")])
    assert len(closed_daily_bars(dd, pd.Timestamp("2026-10-03 19:59", tz="UTC"))) == 0
    assert len(closed_daily_bars(dd, pd.Timestamp("2026-10-03 20:00", tz="UTC"))) == 1


def test_non_session_aware_daily_row_is_never_admitted():
    # 00:00Z is not a 07:00 Sydney session open: close unknown, so never admitted.
    dd = _daily([pd.Timestamp("2026-03-02 00:00", tz="UTC")])
    assert len(closed_daily_bars(dd, pd.Timestamp("2027-01-01", tz="UTC"))) == 0


def test_missing_bars_never_admit_future_bars():
    # Gap: no session for 3-5 Mar. Decision on 4 Mar must not see the 6 Mar bar.
    dd = _daily([pd.Timestamp("2026-03-01 20:00", tz="UTC"), pd.Timestamp("2026-03-05 20:00", tz="UTC")])
    closed = closed_daily_bars(dd, pd.Timestamp("2026-03-04 20:00", tz="UTC"))
    assert list(closed.index) == [pd.Timestamp("2026-03-01 20:00", tz="UTC")]


def _bull_frame(n=60):
    opens = [pd.Timestamp("2026-01-05 20:00", tz="UTC") + pd.Timedelta(days=i) for i in range(n)]
    return pd.DataFrame({"datetime": opens, "close": [100.0 + i for i in range(n)]})


def test_production_frame_wiring_rangeindex_rejected_utc_index_accepted():
    """bps passes df_daily_window (RangeIndex + datetime column). The fixed call uses a UTC DatetimeIndex."""
    df = _bull_frame()
    decision = datetime(2026, 3, 20, 20, tzinfo=UTC)
    ok_raw, reason_raw, _ = trend_gate("BUY", df, decision)
    assert (ok_raw, reason_raw) == (False, "REJECT_TREND_INVALID_INDEX")
    indexed = df.set_index(pd.DatetimeIndex(pd.to_datetime(df["datetime"], utc=True)))
    ok, reason, _ = trend_gate("BUY", indexed, decision)
    assert (ok, reason) == (True, "OK")


# ── H4 scheduled end across Sydney DST (bar-open grid, UTC end) ──────────────

def test_h4_scheduled_end_on_grid_and_off_grid():
    assert bv.h4_scheduled_end(datetime(2026, 3, 31, 22, tzinfo=UTC))["eligible"] is False  # off grid
    ok = bv.h4_scheduled_end(datetime(2026, 10, 3, 16, tzinfo=UTC))
    assert ok["status"] == "ok" and ok["scheduled_end"] == datetime(2026, 10, 3, 20, tzinfo=UTC)
    ok2 = bv.h4_scheduled_end(datetime(2026, 10, 3, 20, tzinfo=UTC))
    assert ok2["status"] == "ok" and ok2["scheduled_end"] == datetime(2026, 10, 4, 0, tzinfo=UTC)
