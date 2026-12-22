"""
H4 scheduled-end eligibility (spec 15.1, 15.8) and the research-only reversal-guard hook.

Test A  independent oracle for the Sydney wall-clock rule (no implementation used).
Test B  T5b(i): eligibility boundary for the XAUUSD 2026-04-04 12:00 UTC five-hour bar.
G1-G5   reversal guard: 3h exceptions, 5h exception, standard bars, production default.
H*      helper contract: ordinary, nonstandard, off-grid, naive, NaT, DST wall times.

Production files are not changed by these tests; the production guard default is
checked directly (G5).
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import backtest_validation as bv

SYDNEY = ZoneInfo("Australia/Sydney")
UTC = timezone.utc

BAR_OPEN_UTC = datetime(2026, 4, 4, 12, 0, tzinfo=UTC)  # XAUUSD H4, 5-hour bar
EXPECTED_END_UTC = datetime(2026, 4, 4, 17, 0, tzinfo=UTC)
EXPECTED_ELAPSED = timedelta(hours=5)


def _oracle_scheduled_end_utc(open_utc: datetime) -> datetime:
    """Sydney wall clock + 4 wall-clock hours, converted to UTC (Section 15.1.2)."""
    local_open = open_utc.astimezone(SYDNEY)
    local_end_wall = local_open.replace(tzinfo=None) + timedelta(hours=4)
    return local_end_wall.replace(tzinfo=SYDNEY).astimezone(UTC)


# ── Test A ───────────────────────────────────────────────────────────────────

def test_A_oracle_gives_5h_bar_end_at_1700_utc():
    """Independent check of the Sydney-local rule on the reviewed bar."""
    end = _oracle_scheduled_end_utc(BAR_OPEN_UTC)
    assert end == EXPECTED_END_UTC
    assert end - BAR_OPEN_UTC == EXPECTED_ELAPSED
    assert end.astimezone(SYDNEY).replace(tzinfo=None) == datetime(2026, 4, 5, 3, 0)


# ── Test B (T5b(i)) ──────────────────────────────────────────────────────────

def test_B_eligibility_boundary_for_5h_bar():
    # Excluded before the scheduled end.
    before = bv.h4_eligibility(BAR_OPEN_UTC, as_of=datetime(2026, 4, 4, 16, 0, tzinfo=UTC))
    assert before["eligible"] is False
    assert before["scheduled_end"] == EXPECTED_END_UTC

    # Eligible at the scheduled end, flagged as non-standard duration.
    at_end = bv.h4_eligibility(BAR_OPEN_UTC, as_of=datetime(2026, 4, 4, 17, 0, tzinfo=UTC))
    assert at_end["eligible"] is True
    assert at_end["scheduled_end"] == EXPECTED_END_UTC
    assert "h4_nonstandard_duration" in at_end["flags"]


# ── Helper contract ──────────────────────────────────────────────────────────

def test_H1_ordinary_winter_bar():
    r = bv.h4_eligibility(datetime(2025, 6, 10, 1, tzinfo=UTC), datetime(2025, 6, 10, 5, tzinfo=UTC))
    assert r["status"] == "ok"
    assert r["scheduled_end"] == datetime(2025, 6, 10, 5, tzinfo=UTC)
    assert r["elapsed_hours"] == 4.0
    assert r["flags"] == []
    assert r["eligible"] is True


def test_H2_ordinary_summer_bar_not_yet_eligible_one_hour_early():
    r = bv.h4_eligibility(datetime(2026, 1, 13, 12, tzinfo=UTC), datetime(2026, 1, 13, 15, tzinfo=UTC))
    assert r["status"] == "ok"
    assert r["scheduled_end"] == datetime(2026, 1, 13, 16, tzinfo=UTC)
    assert r["eligible"] is False


@pytest.mark.parametrize("open_utc", [
    datetime(2025, 10, 4, 13, tzinfo=UTC),   # 3h bar before the October 2025 DST start
    datetime(2026, 10, 3, 13, tzinfo=UTC),   # 3h bar before the October 2026 DST start
])
def test_H3_three_hour_exceptions_end_at_1600_and_are_flagged(open_utc):
    end = datetime(2025, 10, 4, 16, tzinfo=UTC) if open_utc.year == 2025 else datetime(2026, 10, 3, 16, tzinfo=UTC)
    r = bv.h4_eligibility(open_utc, as_of=end)
    assert r["scheduled_end"] == end
    assert r["elapsed_hours"] == 3.0
    assert r["status"] == "nonstandard"
    assert "h4_nonstandard_duration" in r["flags"]
    assert r["eligible"] is True
    assert bv.h4_eligibility(open_utc, as_of=end - timedelta(hours=1))["eligible"] is False


def test_H4_off_grid_open_is_rejected_not_shifted():
    r = bv.h4_eligibility(datetime(2025, 6, 10, 2, tzinfo=UTC), datetime(2025, 6, 10, 9, tzinfo=UTC))
    assert r["status"] == "rejected_off_grid"
    assert r["eligible"] is False
    assert r["scheduled_end"] is None
    assert r["elapsed_hours"] is None
    assert r["flags"] == ["h4_rejected"]


def test_H5_naive_inputs_are_rejected_never_assumed_utc():
    aware = datetime(2025, 6, 10, 5, tzinfo=UTC)
    naive_open = bv.h4_eligibility(datetime(2025, 6, 10, 1), aware)
    assert naive_open["status"] == "rejected_naive_input" and naive_open["eligible"] is False
    naive_asof = bv.h4_eligibility(datetime(2025, 6, 10, 1, tzinfo=UTC), datetime(2025, 6, 10, 5))
    assert naive_asof["status"] == "rejected_naive_as_of" and naive_asof["scheduled_end"] is None


def test_H6_nat_and_non_datetime():
    assert bv.h4_eligibility(pd.NaT, datetime(2025, 6, 10, 5, tzinfo=UTC))["status"] == "rejected_nat"
    with pytest.raises(TypeError):
        bv.h4_eligibility("2025-06-10 01:00", datetime(2025, 6, 10, 5, tzinfo=UTC))


def test_H7_nonexistent_wall_time_exercised_directly():
    # 2025-10-05 02:00 to 03:00 Sydney does not exist. Called on the helper directly,
    # not through the H4 off-grid path.
    assert bv.resolve_sydney_wall_time(datetime(2025, 10, 5, 2, 30)) == ("nonexistent", None)


def test_H8_ambiguous_wall_time_exercised_directly():
    # 2026-04-05 02:00 to 03:00 Sydney occurs twice. Both folds round-trip but differ in UTC.
    assert bv.resolve_sydney_wall_time(datetime(2026, 4, 5, 2, 30)) == ("ambiguous", None)


def test_H9_unambiguous_end_wall_resolves_once():
    assert bv.resolve_sydney_wall_time(datetime(2026, 4, 5, 3, 0)) == (
        "unambiguous", datetime(2026, 4, 4, 17, 0, tzinfo=UTC))


# ── Reversal guard hook (G1-G5) ──────────────────────────────────────────────

def _bars(last_bearish: bool, last_open: datetime):
    """Bullish history, then one newest row. Bearish newest row is blocked by the guard if kept."""
    rows = []
    for k in range(30):
        rows.append({"datetime": pd.Timestamp(last_open - timedelta(hours=4 * (30 - k))),
                     "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0})
    if last_bearish:
        last = (100.5, 101.0, 99.5, 100.0)  # bearish, body 0.5 of range 1.5
    else:
        last = (100.0, 101.0, 99.5, 100.5)
    rows.append({"datetime": pd.Timestamp(last_open), "open": last[0], "high": last[1],
                 "low": last[2], "close": last[3]})
    return pd.DataFrame(rows)


def _prod():
    import importlib
    mod = importlib.import_module("ml_engine.hybrid_portfolio_system_v3")
    cls = mod.HybridPortfolioSystemV3
    return cls.__new__(cls)


def _research():
    import backtest_production_signal as bps
    cls = bps.ResearchHybridPortfolioSystem
    return cls.__new__(cls)


def _kept_reason(eng, df, as_of):
    return eng._reversal_guard_check(df, "BUY", "BUY", "NEUTRAL", as_of=as_of)


def test_G1_three_hour_bar_kept_at_scheduled_end_by_research_hook():
    open_utc = datetime(2025, 10, 4, 13, tzinfo=UTC)
    df = _bars(True, open_utc)
    as_of = datetime(2025, 10, 4, 16, tzinfo=UTC)
    assert "bearish" in _kept_reason(_research(), df, as_of)
    assert _kept_reason(_prod(), df, as_of) is None  # production drops it at 17:00


def test_G2_second_three_hour_bar_kept_at_scheduled_end_by_research_hook():
    open_utc = datetime(2026, 10, 3, 13, tzinfo=UTC)
    df = _bars(True, open_utc)
    as_of = datetime(2026, 10, 3, 16, tzinfo=UTC)
    assert "bearish" in _kept_reason(_research(), df, as_of)
    assert _kept_reason(_prod(), df, as_of) is None


def test_G3_five_hour_bar_dropped_before_end_and_kept_at_end_by_research_hook():
    df = _bars(True, BAR_OPEN_UTC)
    assert _kept_reason(_research(), df, datetime(2026, 4, 4, 16, tzinfo=UTC)) is None
    assert "bearish" in _kept_reason(_research(), df, datetime(2026, 4, 4, 17, tzinfo=UTC))


@pytest.mark.parametrize("open_utc", [
    datetime(2025, 6, 10, 1, tzinfo=UTC),
    datetime(2026, 1, 13, 12, tzinfo=UTC),
    datetime(2026, 4, 4, 0, tzinfo=UTC),
])
def test_G4_standard_bars_identical_between_hook_and_production(open_utc):
    df = _bars(True, open_utc)
    end = open_utc + timedelta(hours=4)
    for as_of in (end - timedelta(hours=1), end, end + timedelta(hours=1)):
        assert _kept_reason(_research(), df, as_of) == _kept_reason(_prod(), df, as_of)


def test_G4b_rejected_newest_row_is_treated_as_forming():
    df = _bars(True, datetime(2025, 6, 10, 2, tzinfo=UTC))  # off-grid
    assert _kept_reason(_research(), df, datetime(2025, 6, 10, 9, tzinfo=UTC)) is None


def test_G5_production_default_forming_expression_unchanged():
    eng = _prod()
    open_utc = datetime(2025, 10, 4, 13, tzinfo=UTC)
    df = _bars(True, open_utc)
    for now in (datetime(2025, 10, 4, 16, tzinfo=UTC), datetime(2025, 10, 4, 17, tzinfo=UTC)):
        expected = open_utc + timedelta(hours=4) > now  # the original production expression
        assert eng._forming_row_is_open(df, now) is expected


# ---------------------------------------------------------------------------
# Decision / fill timestamps (research harness). decision_time = scheduled H4
# end of the signal bar; fill_time = open of the next executable CSV row.
# Read-only checks against the historical H4 CSVs.
# ---------------------------------------------------------------------------
import pandas as _pd
from pathlib import Path as _Path
from datetime import datetime as _dt, timezone as _tz

_DATA = _Path("/app/data")


def _csv_rows(name):
    p = _DATA / f"{name}_H4.csv"
    if not p.exists():
        pytest.skip(f"{p} not present")
    df = _pd.read_csv(p, usecols=[0])
    return _pd.to_datetime(df.iloc[:, 0], utc=True).tolist()


def _decision_and_fill(name, bar_open_utc):
    rows = _csv_rows(name)
    idx = rows.index(_pd.Timestamp(bar_open_utc, tz="UTC"))
    dec = bv.h4_scheduled_end(rows[idx].to_pydatetime())
    fill = rows[idx + 1].to_pydatetime()
    return dec["scheduled_end"], dec["elapsed_hours"], fill


def test_trade_has_decision_and_fill_fields_default_none():
    import backtest_production_signal as bps
    t = bps.Trade(pair="XAUUSD", direction="BUY", entry_price=1.0, entry_time=_dt(2026, 3, 2, 8, tzinfo=_tz.utc),
                  sl_price=0.9, tp1_price=1.1, tp2_price=1.2, tp3_price=1.3, atr_at_entry=1.0,
                  cost_per_unit=0.0, candle_idx=0, confidence=90.0, signal_source="strategy")
    assert t.decision_time is None and t.fill_time is None


def test_normal_4h_bar_decision_and_fill():
    end, hours, fill = _decision_and_fill("XAUUSD", "2026-03-02 08:00:00")
    assert end == _dt(2026, 3, 2, 12, tzinfo=_tz.utc)
    assert hours == 4.0
    assert fill == _dt(2026, 3, 2, 12, tzinfo=_tz.utc)


def test_2026_3h_exception_fill_equals_decision():
    end, hours, fill = _decision_and_fill("XAUUSD", "2026-10-03 13:00:00")
    assert hours == 3.0
    assert end == _dt(2026, 10, 3, 16, tzinfo=_tz.utc)
    assert fill == end


def test_2026_xaueur_3h_exception_fill_equals_decision():
    end, hours, fill = _decision_and_fill("XAUEUR", "2026-10-03 13:00:00")
    assert hours == 3.0
    assert fill == end == _dt(2026, 10, 3, 16, tzinfo=_tz.utc)


def test_2026_5h_bar_fill_equals_decision():
    end, hours, fill = _decision_and_fill("XAUUSD", "2026-04-04 12:00:00")
    assert hours == 5.0
    assert end == _dt(2026, 4, 4, 17, tzinfo=_tz.utc)
    assert fill == end


def test_2025_3h_exception_fill_is_after_closure_not_decision():
    # Next executable bar is Sunday 2025-10-05 20:00 UTC, not the 16:00 scheduled end.
    end, hours, fill = _decision_and_fill("XAUUSD", "2025-10-04 13:00:00")
    assert hours == 3.0
    assert end == _dt(2025, 10, 4, 16, tzinfo=_tz.utc)
    assert fill == _dt(2025, 10, 5, 20, tzinfo=_tz.utc)
    assert fill > end


def test_snapshot_includes_bar_ending_exactly_at_snapshot_and_excludes_later():
    bar = _dt(2026, 3, 2, 8, tzinfo=_tz.utc)  # ends 12:00
    assert bv.h4_eligibility(bar, _dt(2026, 3, 2, 12, tzinfo=_tz.utc))["eligible"] is True
    assert bv.h4_eligibility(bar, _dt(2026, 3, 2, 11, 59, 59, tzinfo=_tz.utc))["eligible"] is False


# ── Snapshot consistency through the real walk-forward loop ─────────────────
# Drives _run_walkforward on a synthetic 4H frame with a recording stub system.
# The loop hands price_data as close values only (timestamps dropped), so each
# correlation row's identity is encoded in its close: grid rows 5000+row,
# off-grid rows 9000+row. Included rows are mapped back to their opens.

CORR_GRID_BASE = 5000.0
CORR_OFFGRID_BASE = 9000.0
GRID_HOURS = (0, 4, 8, 12, 16, 20)


def _synthetic_4h(n: int, start: datetime) -> pd.DataFrame:
    rows = []
    for i in range(n):
        o = start + timedelta(hours=4 * i)
        base = 2000.0 + i * 0.1
        rows.append({"datetime": pd.Timestamp(o), "open": base, "high": base + 1,
                     "low": base - 1, "close": base + 0.5, "volume": 1.0})
    return pd.DataFrame(rows)


def _synthetic_hourly(n: int, start: datetime, step_hours: int = 1) -> pd.DataFrame:
    rows = []
    for i in range(n):
        o = start + timedelta(hours=i * step_hours)
        rows.append({"datetime": pd.Timestamp(o), "open": 2000.0, "high": 2001.0,
                     "low": 1999.0, "close": 2000.5, "volume": 1.0})
    return pd.DataFrame(rows)


def _synthetic_daily(n: int, first_label_open: datetime) -> pd.DataFrame:
    """D1 bars opening at 07:00 Sydney on each successive calendar day (accepted D1 convention).

    A fixed 24h UTC step would drift across the Sydney DST change (2026-04-05), so each
    open is built from the Sydney wall time of its label date.
    """
    sydney = ZoneInfo("Australia/Sydney")
    first_date = first_label_open.astimezone(sydney).date()
    rows = []
    for i in range(n):
        day = first_date + timedelta(days=i)
        o = datetime(day.year, day.month, day.day, 7, 0, tzinfo=sydney).astimezone(timezone.utc)
        rows.append({"datetime": pd.Timestamp(o), "open": 2000.0, "high": 2001.0,
                     "low": 1999.0, "close": 2000.5, "volume": 1.0})
    return pd.DataFrame(rows)


def _corr_frame(n_4h: int, start: datetime, include_offgrid: bool = False) -> pd.DataFrame:
    """Grid 4H bars every 4h from start; optionally one off-grid bar at 05:00 UTC
    inside the decision range (decisions run about hours 400-440 for n_4h=170)."""
    rows = []
    for i in range(n_4h):
        o = start + timedelta(hours=4 * i)
        rows.append({"datetime": pd.Timestamp(o), "close": CORR_GRID_BASE + i})
    if include_offgrid:
        rows.append({"datetime": pd.Timestamp(start + timedelta(hours=4 * 104 + 5)),
                     "close": CORR_OFFGRID_BASE + 0.0})
    return pd.DataFrame(rows)


class _RecordingSystem:
    """Minimal stand-in for HybridPortfolioSystemV3 as used by _run_walkforward."""

    CALENDAR_STATUS_DISABLED = "DISABLED"
    calendar_mode = "disabled"
    calendar_skipped = 0

    def __init__(self):
        self.signal_calls = []
        self.mtf_calls = []
        self.mtf_confirmation = self

    def analyze_sync(self, dfs, symbol):
        self.mtf_calls.append({"dfs": dict(dfs)})
        return {"signal": "NEUTRAL", "confidence": 0.0}

    async def analyze(self, symbol):  # replaced inside the loop; kept for attribute
        return {"signal": "NEUTRAL", "confidence": 0.0}

    async def generate_signal(self, **kwargs):
        self.signal_calls.append(kwargs)
        return {"signal": "NEUTRAL", "confidence": 0.0, "confidence_pct": 0.0,
                "meets_threshold": False}


async def _drive_loop(monkeypatch, n_4h=170, include_offgrid=False):
    import backtest_production_signal as bps
    monkeypatch.setattr(bps, "WARMUP_CANDLES", 100)
    monkeypatch.setattr(bps, "TIMEOUT_CANDLES", 60)
    monkeypatch.delenv("BT_PRIMARY_TF", raising=False)
    start = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)  # UTC-grid 4H opens
    df4 = _synthetic_4h(n_4h, start)
    tfs = {
        bps.TF_4H: df4,
        bps.TF_1H: _synthetic_hourly(n_4h * 4, start),
        bps.TF_DAILY: _synthetic_daily(n_4h, datetime(2026, 3, 1, 20, 0, tzinfo=UTC)),
        bps.TF_WEEKLY: _synthetic_hourly(n_4h, start, 168),
    }
    corr_frame = _corr_frame(n_4h, start, include_offgrid)
    system = _RecordingSystem()
    cfg = {**bps.PAIRS["XAUUSD"], "spread": 0.0, "commission": 0.0, "slippage": 0.0}
    await bps._run_walkforward("XAUUSD", cfg, tfs, system,
                               corr_dfs={"EURUSD": corr_frame}, strategy_mode="original",
                               confidence_threshold=70.0)
    return system, corr_frame


def _included_corr_opens(price_data, corr_frame):
    """Map the close values the loop passed back to the bar opens they came from."""
    by_close = {float(c): pd.Timestamp(o).to_pydatetime().replace(tzinfo=UTC)
                for o, c in zip(corr_frame["datetime"], corr_frame["close"])}
    return [by_close[float(v)] for v in price_data["EURUSD"].tolist()]


async def test_snapshot_consistent_across_window_mtf_corr_signal(monkeypatch):
    system, corr_frame = await _drive_loop(monkeypatch)
    assert len(system.signal_calls) > 0, "loop produced no decisions"
    assert len(system.signal_calls) == len(system.mtf_calls)

    grid_rows = [(pd.Timestamp(o).to_pydatetime().replace(tzinfo=UTC), c)
                 for o, c in zip(corr_frame["datetime"], corr_frame["close"])
                 if c < CORR_OFFGRID_BASE]
    checked_corr = 0
    for call, mtf in zip(system.signal_calls, system.mtf_calls):
        snap = call["as_of"]
        assert snap.tzinfo is not None
        # H4 window: latest included scheduled end equals the snapshot
        win = call["df_4h"]
        last_open = pd.Timestamp(win["datetime"].iloc[-1]).to_pydatetime().replace(tzinfo=UTC)
        assert last_open + timedelta(hours=4) == snap
        assert all(pd.Timestamp(o).to_pydatetime().replace(tzinfo=UTC) + timedelta(hours=4) <= snap
                   for o in win["datetime"])
        # MTF slices: every bar closes at or before the snapshot (no equality required)
        for tf, df in mtf["dfs"].items():
            if df is None or df.empty:
                continue
            close_step = {"1h": timedelta(hours=1), "4h": timedelta(hours=4),
                          "1day": timedelta(days=1), "1week": timedelta(weeks=1)}[tf]
            for o in df["datetime"]:
                assert pd.Timestamp(o).to_pydatetime().replace(tzinfo=UTC) + close_step <= snap, (tf, o, snap)
        # Correlation, per bar: each included bar's close (open + 4h) is at or before the snapshot
        pdata = call["price_data"]
        assert pdata is not None and "EURUSD" in pdata
        included = _included_corr_opens(pdata, corr_frame)
        for o in included:
            assert o.hour in GRID_HOURS and o.minute == 0, f"off-grid corr bar included: {o}"
            assert o + timedelta(hours=4) <= snap, f"corr bar {o} closes after snapshot {snap}"
        # Exact set: every on-grid bar that closes by the snapshot is included, nothing else
        expected = [o for o, _ in grid_rows if o + timedelta(hours=4) <= snap]
        assert sorted(included) == sorted(expected)
        checked_corr += len(included)
        assert snap == last_open + timedelta(hours=4)
    assert checked_corr > 0


async def test_off_grid_correlation_bar_stops_the_run(monkeypatch):
    # Zero tolerance: an off-grid correlation bar stops the walk-forward run with a clear error
    # naming the feed and the count; no partial feed is used.
    import backtest_production_signal as bps
    with pytest.raises(bps.CorrelationFeedError, match=r"EURUSD: 1 4H bar\(s\) are off the UTC grid"):
        await _drive_loop(monkeypatch, include_offgrid=True)


async def test_grid_only_correlation_feed_runs_to_completion(monkeypatch):
    # Zero rejected bars: execution proceeds as before and every decision is made.
    system, corr_frame = await _drive_loop(monkeypatch, include_offgrid=False)
    assert len(system.signal_calls) > 0
    for call in system.signal_calls:
        assert call["price_data"] is not None and "EURUSD" in call["price_data"]


def test_corr_boundary_bar_closing_exactly_at_snapshot_is_eligible():
    snap = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    open_08 = datetime(2026, 3, 2, 8, 0, tzinfo=UTC)  # closes 12:00 exactly
    assert bv.correlation_mask([open_08], snap, "4h") == [True]


def test_corr_boundary_bar_closing_one_second_after_is_not_eligible():
    snap = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
    open_late = datetime(2026, 3, 2, 8, 0, 1, tzinfo=UTC)  # closes 12:00:01
    assert bv.correlation_mask([open_late], snap, "4h") == [False]
