import os
import pandas as pd
import pytest
from ml_engine import research_weekend_policy as p


def _df(rows):
    # rows: (utc_ts, o, h, l, c)
    d = pd.DataFrame(rows, columns=["datetime", "open", "high", "low", "close"])
    d["datetime"] = pd.to_datetime(d["datetime"], utc=True)
    d["volume"] = 0
    return d


def _flat_h1(start, n, price=3000.0):
    ts = pd.date_range(start, periods=n, freq="1h", tz="UTC")
    return [(t, price, price, price, price) for t in ts]


def test_policy_off_by_default(monkeypatch):
    monkeypatch.delenv(p.ENV_FLAG, raising=False)
    assert p.policy_enabled() is False
    monkeypatch.setenv(p.ENV_FLAG, "1")
    assert p.policy_enabled() is True


def test_aedt_window_edges():
    # AEDT (Sydney +11 in April? use Jan = AEDT): window Fri 21:00 incl to Sun 20:00 excl
    assert p.in_window(pd.Timestamp("2025-01-10 21:00", tz="UTC"))       # Fri 21:00 incl
    assert not p.in_window(pd.Timestamp("2025-01-10 20:00", tz="UTC"))   # Fri 20:00 excl
    assert p.in_window(pd.Timestamp("2025-01-12 19:00", tz="UTC"))       # Sun 19:00 incl
    assert not p.in_window(pd.Timestamp("2025-01-12 20:00", tz="UTC"))   # Sun 20:00 excl (session boundary kept)


def test_aest_window_edges():
    # AEST (Sydney +10): Jul; window Fri 22:00 incl to Sun 21:00 excl
    assert p.in_window(pd.Timestamp("2025-07-11 22:00", tz="UTC"))
    assert not p.in_window(pd.Timestamp("2025-07-11 21:00", tz="UTC"))
    assert p.in_window(pd.Timestamp("2025-07-13 20:00", tz="UTC"))
    assert not p.in_window(pd.Timestamp("2025-07-13 21:00", tz="UTC"))


def test_weekday_flat_run_not_flagged():
    # Tue 2025-01-07: six flat H1 bars must never be filler (weekday start)
    rows = _flat_h1("2025-01-07 00:00", 8)
    mask, res = p.filler_mask(_df(rows), "H1")
    assert mask.sum() == 0 and res.qualifying_runs == 0


def test_weekend_flat_run_in_window_flagged_and_boundary_kept():
    # Sat 2025-01-11 00:00 .. 07:00 UTC: 8 flat H1 bars, inside AEDT window -> all 8 flagged
    rows = _flat_h1("2025-01-11 00:00", 8)
    # Sunday 20:00 UTC (outside AEDT window) flat bar begins a run, stays
    rows += _flat_h1("2025-01-12 20:00", 8)
    mask, res = p.filler_mask(_df(rows), "H1")
    assert mask.iloc[:8].all()
    assert not mask.iloc[8:].any()
    assert res.filler_in_window == 8


def test_run_below_minimum_not_flagged():
    rows = _flat_h1("2025-01-11 00:00", 5)  # 5 < 6
    mask, res = p.filler_mask(_df(rows), "H1")
    assert mask.sum() == 0


def test_missing_slot_breaks_run():
    rows = _flat_h1("2025-01-11 00:00", 3) + _flat_h1("2025-01-11 04:00", 4)  # 03:00 missing
    mask, res = p.filler_mask(_df(rows), "H1")
    assert mask.sum() == 0  # no run of 6 on the scheduled grid


def test_volatile_bar_breaks_run():
    rows = _flat_h1("2025-01-11 00:00", 3)
    rows.append((pd.Timestamp("2025-01-11 03:00", tz="UTC"), 3000, 3050, 2950, 3000))  # not near-flat
    rows += _flat_h1("2025-01-11 04:00", 4)
    mask, res = p.filler_mask(_df(rows), "H1")
    assert mask.sum() == 0


def test_apply_policy_keeps_timing_frame_intact():
    rows = _flat_h1("2025-01-11 00:00", 8) + _flat_h1("2025-01-07 00:00", 3)
    df = _df(rows).sort_values("datetime").reset_index(drop=True)
    ind, timing, res = p.apply_policy(df, "H1")
    assert len(timing) == len(df)                 # timing frame is the full original frame
    assert len(ind) == len(df) - res.filler_in_window
    assert res.filler_in_window == 8
    assert not ind["datetime"].isin(res.excluded_timestamps).any()


def test_h4_adjacency_rule_flags_neighbour_only_when_flat_and_in_window():
    # two-bar H4 run on Sat 2025-01-11 (Sydney AEDT grid 03/07/11/15/19/23 local = 00/04/08/12/16/20 UTC)
    rows = [
        (pd.Timestamp("2025-01-11 00:00", tz="UTC"), 3000, 3000, 3000, 3000),
        (pd.Timestamp("2025-01-11 04:00", tz="UTC"), 3000, 3000, 3000, 3000),
        (pd.Timestamp("2025-01-11 08:00", tz="UTC"), 3000, 3050, 2950, 3000),  # neighbour, not flat
    ]
    mask, res = p.filler_mask(_df(rows), "H4")
    assert mask.iloc[:2].all() and not mask.iloc[2]
    assert res.e2_adjacent_excluded == 0
