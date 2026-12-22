"""Correlation masking and timestamp validation (item 4).

Rule under test: a correlation bar (labelled by OPEN time, UTC) is visible at a decision
only if its CLOSE (open + its duration, 4h) is at or before the decision bar's close.
A bar closing exactly at the decision close is visible; one closing a second later is not.

Decision timeframes covered: H1 (decision close on the hour) and H4 (decision close every 4h).
"""
import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import backtest_production_signal as bp
import backtest_validation as bv

UTC = timezone.utc
T0 = datetime(2026, 3, 2, 8, 0, tzinfo=UTC)  # a 4h and 1h boundary


# ---------------------------------------------------------------------------
# 1. Pure mask: H1 and H4 decision boundaries
# ---------------------------------------------------------------------------

def _mask_for(decision_open, decision_tf_minutes, corr_opens):
    decision_close = decision_open + timedelta(minutes=decision_tf_minutes)
    return bv.correlation_mask(corr_opens, decision_close, "4h")


@pytest.mark.parametrize("decision_minutes", [60, 240], ids=["H1-decision", "H4-decision"])
class TestDecisionBoundary:
    def test_corr_bar_closing_exactly_at_decision_close_is_visible(self, decision_minutes):
        # A 4h grid bar can only close on a grid time, so the exact-close case uses the
        # 12:00 UTC grid close (an H1 decision at 09:00 has no on-grid 4h close to test).
        decision_close = T0 + timedelta(hours=4)
        m = bv.correlation_mask([decision_close - timedelta(hours=4)], decision_close, "4h")
        assert m == [True]

    def test_corr_bar_closing_one_second_after_decision_close_is_hidden(self, decision_minutes):
        # opens 1s after decision open -> closes 1s after decision close
        m = _mask_for(T0, decision_minutes, [T0 + timedelta(seconds=1)])
        assert m == [False]

    def test_previous_closed_bar_is_visible(self, decision_minutes):
        prev = T0 - timedelta(hours=4)  # closes exactly at T0
        assert _mask_for(T0, decision_minutes, [prev]) == [True]

    def test_forming_bar_containing_decision_time_is_hidden(self, decision_minutes):
        # grid bar opened 4h after the decision open: still forming at decision close
        assert _mask_for(T0, decision_minutes, [T0 + timedelta(hours=4)]) == [False]

    def test_bar_opening_exactly_at_decision_close_is_hidden(self, decision_minutes):
        decision_close = T0 + timedelta(minutes=decision_minutes)
        assert bv.correlation_mask([decision_close], decision_close, "4h") == [False]


def test_mask_is_per_bar_not_all_or_nothing():
    decision_close = T0 + timedelta(hours=4)  # 12:00 UTC
    opens = [T0 - timedelta(hours=4), T0, T0 + timedelta(hours=4), T0 + timedelta(hours=8)]
    assert bv.correlation_mask(opens, decision_close, "4h") == [True, True, False, False]


def test_off_grid_4h_bars_are_rejected_and_counted():
    decision_close = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    opens = [
        datetime(2026, 3, 2, 4, 0, tzinfo=UTC),    # on grid, closed -> True
        datetime(2026, 3, 2, 5, 0, tzinfo=UTC),    # off grid -> rejected
        datetime(2026, 3, 2, 4, 0, 1, tzinfo=UTC), # off grid (1 s) -> rejected
        datetime(2026, 3, 2, 8, 30, tzinfo=UTC),   # off grid (30 min) -> rejected
        datetime(2026, 3, 2, 8, 0, tzinfo=UTC),    # on grid, closes exactly at 12:00 -> True
    ]
    mask, rejected = bv.correlation_mask_report(opens, decision_close, "4h")
    assert mask == [True, False, False, False, True]
    assert rejected == 3


def test_off_grid_4h_bar_is_rejected_not_shifted():
    decision_close = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    # 05:00 open would close at 09:00 if shifted to the 04:00 grid; it must not be included as 04:00
    assert bv.correlation_mask([datetime(2026, 3, 2, 5, 0, tzinfo=UTC)], decision_close, "4h") == [False]


def test_1h_correlation_bars_keep_original_rule():
    # 1h is not subject to the UTC 4H grid: an on-the-hour 1h bar closing in time is included
    decision_close = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    mask, rejected = bv.correlation_mask_report(
        [datetime(2026, 3, 2, 11, 0, tzinfo=UTC), datetime(2026, 3, 2, 11, 30, tzinfo=UTC)],
        decision_close, "1h")
    assert mask == [True, False]
    assert rejected == 0


def test_naive_decision_close_is_rejected():
    with pytest.raises(ValueError):
        bv.correlation_mask([T0], datetime(2026, 3, 2, 12, 0), "4h")


def test_naive_correlation_timestamp_is_rejected():
    with pytest.raises(ValueError):
        bv.correlation_mask([datetime(2026, 3, 2, 8, 0)], T0 + timedelta(hours=4), "4h")


# ---------------------------------------------------------------------------
# 2. Live-fetch parsing: timezone and fail-safe behaviour (_raw_to_df)
# ---------------------------------------------------------------------------

def _row(dt_str, close="1.0"):
    return {"datetime": dt_str, "open": "1.0", "high": "1.1", "low": "0.9", "close": close}


def test_parsed_datetimes_are_tz_aware_utc():
    df = bp._raw_to_df([_row("2026-03-02 12:00:00"), _row("2026-03-02 08:00:00")])
    assert str(df["datetime"].dt.tz) == "UTC"
    assert df["datetime"].iloc[0] == datetime(2026, 3, 2, 8, 0, tzinfo=UTC)


def test_output_is_chronological_regardless_of_api_order():
    # TwelveData returns newest first; output must be oldest first
    df = bp._raw_to_df([_row("2026-03-02 12:00:00"), _row("2026-03-02 08:00:00")])
    assert list(df["datetime"]) == sorted(df["datetime"])


def test_offset_suffixed_timestamp_is_rejected_not_dropped():
    # a timestamp with a timezone offset does not match the feed format; it must fail,
    # not be silently removed from the series
    with pytest.raises(ValueError):
        bp._raw_to_df([_row("2026-03-02 08:00:00"), _row("2026-03-02T12:00:00+04:00")])


def test_unparseable_row_is_rejected_not_skipped():
    with pytest.raises(ValueError):
        bp._raw_to_df([_row("2026-03-02 08:00:00"), _row("not-a-date")])


def test_duplicate_timestamps_are_rejected():
    with pytest.raises(ValueError):
        bp._raw_to_df([_row("2026-03-02 08:00:00"), _row("2026-03-02 08:00:00")])


def test_empty_feed_gives_empty_frame():
    assert len(bp._raw_to_df([])) == 0


def test_fetch_returns_none_for_asset_with_bad_timestamps(monkeypatch, capsys):
    bad = [_row("2026-03-02 08:00:00"), _row("2026-03-02T12:00:00+04:00")]
    monkeypatch.setattr(bp, "_fetch_paged", lambda *a, **k: bad)
    monkeypatch.setattr(bp.time, "sleep", lambda s: None)
    out = bp.fetch_correlation_assets("key", outputsize=10, rate_limit_sleep=0)
    assert out and all(v is None for v in out.values())
    printed = capsys.readouterr().out
    assert "unparseable" in printed or "refusing" in printed


# ---------------------------------------------------------------------------
# 3. Harness-level: the real loop never hands the signal a forming or future bar
# ---------------------------------------------------------------------------

def _synthetic_4h(n, seed, base=100.0):
    import numpy as np
    rng = np.random.default_rng(seed)
    closes = base + np.cumsum(rng.normal(0, 0.2, n))
    opens = np.concatenate([[closes[0]], closes[:-1]])
    highs = np.maximum(opens, closes) + 0.3
    lows = np.minimum(opens, closes) - 0.3
    dt = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    return pd.DataFrame({"datetime": dt, "open": opens, "high": highs,
                         "low": lows, "close": closes})


class _RecordingSystem:
    def __init__(self):
        self.calls = []
        self.calendar_mode = "disabled"
        self.calendar_skipped = 0
        self.CALENDAR_STATUS_DISABLED = "DISABLED — no historical calendar data"
        self.mtf_confirmation = SimpleNamespace(analyze_sync=lambda **k: {}, analyze=None)

    async def generate_signal(self, symbol, df_4h, df_daily=None, price_data=None,
                              strategy_mode="original", corr_dfs=None, as_of=None):
        self.calls.append({"decision_open": df_4h["datetime"].iloc[-1], "price_data": price_data})
        return {"signal": "HOLD", "confidence": 0.0, "confidence_pct": 0.0,
                "component_votes": {"A_trend": "NEUTRAL", "B_sr": "NEUTRAL",
                                    "C_mtf": "NEUTRAL", "D_vol": "NEUTRAL"}}


def test_loop_never_exposes_forming_or_future_correlation_bars(monkeypatch):
    n = 300
    primary = _synthetic_4h(n, seed=7)
    # correlation feed runs 6 bars PAST the primary's last bar: those must never be visible
    corr = _synthetic_4h(n + 6, seed=9, base=50.0)
    system = _RecordingSystem()
    cfg = bp.PAIRS["XAUUSD"]
    tfs = {bp.TF_4H: primary, bp.TF_1H: None, bp.TF_DAILY: None, bp.TF_WEEKLY: None}
    asyncio.run(bp._run_walkforward(
        "XAUUSD", cfg, tfs, system,
        corr_dfs={"DXY": corr}, strategy_mode="original", confidence_threshold=60.0,
    ))
    assert system.calls, "signal was never called; test is vacuous"
    corr_opens = list(corr["datetime"])
    for call in system.calls:
        visible = call["price_data"]["DXY"]
        decision_open = call["decision_open"]
        expected = sum(1 for o in corr_opens if o <= decision_open)  # same-bar corr bar is closed at decision close
        assert len(visible) == expected, (decision_open, len(visible), expected)


def test_harness_visible_correlation_bar_closes_no_later_than_decision(monkeypatch):
    primary = _synthetic_4h(300, seed=7)
    corr = _synthetic_4h(306, seed=9, base=50.0)
    system = _RecordingSystem()
    cfg = bp.PAIRS["XAUUSD"]
    tfs = {bp.TF_4H: primary, bp.TF_1H: None, bp.TF_DAILY: None, bp.TF_WEEKLY: None}
    asyncio.run(bp._run_walkforward(
        "XAUUSD", cfg, tfs, system,
        corr_dfs={"DXY": corr}, strategy_mode="original", confidence_threshold=60.0,
    ))
    # the last visible corr bar for each call must close at or before that decision's close
    for call in system.calls:
        decision_close = call["decision_open"] + timedelta(hours=4)
        visible_count = len(call["price_data"]["DXY"])
        last_visible_open = corr["datetime"].iloc[visible_count - 1]
        assert last_visible_open + timedelta(hours=4) <= decision_close


def test_delayed_correlation_feed_only_yields_older_bars(monkeypatch):
    # feed is missing the newest 10 bars (delay): visible set is a prefix, no forward fill
    primary = _synthetic_4h(300, seed=7)
    corr_full = _synthetic_4h(300, seed=9, base=50.0)
    corr_delayed = corr_full.iloc[:-10].reset_index(drop=True)
    system = _RecordingSystem()
    cfg = bp.PAIRS["XAUUSD"]
    tfs = {bp.TF_4H: primary, bp.TF_1H: None, bp.TF_DAILY: None, bp.TF_WEEKLY: None}
    asyncio.run(bp._run_walkforward(
        "XAUUSD", cfg, tfs, system,
        corr_dfs={"DXY": corr_delayed}, strategy_mode="original", confidence_threshold=60.0,
    ))
    for call in system.calls:
        visible = call["price_data"]["DXY"]
        assert len(visible) <= len(corr_delayed)
        # visible values are exactly the delayed feed's own closes (no invented values)
        assert list(visible) == list(corr_delayed["close"].iloc[:len(visible)])


# ---------------------------------------------------------------------------
# 4. Consistent timestamp convention across instruments and sources
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("symbol", ["XAUUSD", "XAUEUR"])
def test_csv_and_live_parser_agree_on_bar_open_convention(tmp_path, symbol):
    import csv_candle_loader as ccl
    stamp = "2026-03-02 08:00:00"
    p = tmp_path / f"{symbol}_H4.csv"
    p.write_text("datetime,open,high,low,close,volume\n"
                 f"{stamp},1.0,1.2,0.9,1.1,\n"
                 "2026-03-02 12:00:00,1.1,1.3,1.0,1.2,\n")
    csv_df, _ = ccl.load_candle_csv(p, end_utc=datetime(2026, 12, 31, tzinfo=UTC))
    live_df = bp._raw_to_df([_row("2026-03-02 12:00:00"), _row(stamp)])
    # same label -> same instant, both UTC-aware, both OPEN-labelled (close = open + 4h)
    assert csv_df["datetime"].iloc[0] == live_df["datetime"].iloc[0]
    assert str(csv_df["datetime"].dt.tz) == str(live_df["datetime"].dt.tz) == "UTC"
    assert bv.bar_close_time(csv_df["datetime"].iloc[0], "4h") == datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
