"""
Task 63: random-baseline design tests (200 seeds, per-key SHA256 streams, nearest-rank P95).

Covers: Arm A draw ordering and independent blocking, Arm B frozen-list materialisation,
SHA256 seed derivation and stream independence, P95 nearest-rank and strict comparison,
invalid and non-finite seed handling, and pip-unexecutable attempts (execution constraint).
"""

import hashlib
import math
import random

import pytest

import backtest_validation as bv


# ── Arm A: draw ordering, blocking, draw consumption ─────────────────────────

def test_arm_a_blocked_inclusive_through_exit_bar():
    # Open trade exits on bar 10. Decision 9 would enter bar 10 (inside) -> blocked.
    assert bv.arm_a_blocked(9, 10) is True
    # Decision 10 enters bar 11, strictly after the exit bar -> allowed.
    assert bv.arm_a_blocked(10, 10) is False


def test_arm_a_not_blocked_without_open_trade():
    assert bv.arm_a_blocked(5, None) is False


def test_arm_a_decision_blocked_returns_none_and_draw_is_caller_consumed():
    stream = random.Random(0)
    u = stream.random()
    # Blocked bar: decision None, but the caller has already consumed one draw.
    assert bv.arm_a_decision(9, 10, u) is None
    # The stream advanced by exactly one draw regardless of blocking.
    probe = random.Random(0)
    probe.random()
    assert stream.random() == probe.random()


def test_arm_a_decision_allowed_uses_draw_direction():
    assert bv.arm_a_decision(10, 10, 0.2) == "BUY"
    assert bv.arm_a_decision(10, 10, 0.8) == "SELL"


def test_draw_direction_boundary():
    assert bv.draw_direction(0.4999) == "BUY"
    assert bv.draw_direction(0.5) == "SELL"


# ── Arm B: frozen list materialisation ────────────────────────────────────────

def test_arm_b_frozen_keeps_gate_passing_not_strategy_open():
    records = [
        {"idx": 1, "gate2": True,  "strat_open": False},   # kept
        {"idx": 2, "gate2": True,  "strat_open": True},    # strategy open: not in list
        {"idx": 3, "gate2": False, "strat_open": False},   # gate failed: not in list
        {"idx": 4, "gate2": True,  "strat_open": False},   # kept (even if pip would fail)
    ]
    frozen = bv.arm_b_frozen(records)
    assert [r["idx"] for r in frozen] == [1, 4]


def test_arm_b_frozen_does_not_depend_on_pip():
    # Pip-failing entries carry no pip field that could remove them from the list.
    records = [{"idx": 7, "gate2": True, "strat_open": False, "pip_strategy": False}]
    assert len(bv.arm_b_frozen(records)) == 1


# ── Pip execution constraint ─────────────────────────────────────────────────

def test_pip_ok_boundary_is_inclusive():
    # Binary-exact values so the boundary is not a float artefact (100.0 - 99.9 < 0.1 in float).
    assert bv.pip_ok(100.0, 99.5, 0.5) is True      # distance exactly pip_value passes
    assert bv.pip_ok(100.0, 99.75, 0.5) is False


def test_pip_ok_direction_independent():
    assert bv.pip_ok(100.0, 100.5, 0.1) is True
    assert bv.pip_ok(100.0, 99.5, 0.1) is True


# ── SHA256 seed derivation and stream independence ───────────────────────────

def test_rng_key_format():
    assert bv.rng_key(0, "A", "XAUUSD", "4H", "train") == "0|A|XAUUSD|4H|train"


def test_stream_seed_is_full_sha256_integer():
    key = "0|A|XAUUSD|4H|train"
    expected = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16)
    assert bv.stream_seed(key) == expected


def test_stream_digest_is_sha256_hex():
    key = "3|B|XAUEUR|1H|oos"
    assert bv.stream_digest(key) == hashlib.sha256(key.encode("utf-8")).hexdigest()


def test_make_stream_reproducible():
    a = bv.make_stream(5, "B", "XAUUSD", "4H", "validation")
    b = bv.make_stream(5, "B", "XAUUSD", "4H", "validation")
    assert [a.random() for _ in range(5)] == [b.random() for _ in range(5)]


def test_streams_independent_across_keys():
    base = [bv.make_stream(0, "A", "XAUUSD", "4H", "train").random() for _ in range(1)][0]
    variants = [
        bv.make_stream(1, "A", "XAUUSD", "4H", "train").random(),
        bv.make_stream(0, "B", "XAUUSD", "4H", "train").random(),
        bv.make_stream(0, "A", "XAUEUR", "4H", "train").random(),
        bv.make_stream(0, "A", "XAUUSD", "1H", "train").random(),
        bv.make_stream(0, "A", "XAUUSD", "4H", "oos").random(),
    ]
    assert all(v != base for v in variants)
    assert len(set(variants + [base])) == 6


def test_200_seed_range():
    assert bv.RANDOM_MASTER_SEEDS == 200
    assert bv.P95_RANK_INDEX == 189


# ── P95 nearest rank and strict comparison ────────────────────────────────────

def test_p95_nearest_rank_is_rank_190():
    values = [float(v) for v in range(1, 201)]        # 1..200, already sorted
    assert bv.p95_nearest_rank(values) == 190.0        # v[190] 1-based = index 189


def test_p95_sorts_before_ranking():
    values = [float(v) for v in range(200, 0, -1)]     # descending input
    assert bv.p95_nearest_rank(values) == 190.0


def test_compare_strict_greater_is_pass():
    values = [float(v) for v in range(1, 201)]         # P95 = 190
    out = bv.compare_to_seeds(190.5, values)
    assert out["verdict"] == "PASS"
    assert out["p95"] == 190.0


def test_compare_tie_at_p95_is_fail_and_counted_as_tie():
    values = [float(v) for v in range(1, 201)]
    out = bv.compare_to_seeds(190.0, values)
    assert out["verdict"] == "FAIL"
    assert out["n_seeds_tied"] == 1
    assert out["n_seeds_beaten"] == 189                # seeds 1..189 strictly below 190


def test_compare_counts_beaten_strictly():
    values = [float(v) for v in range(1, 201)]
    out = bv.compare_to_seeds(0.5, values)
    assert out["n_seeds_beaten"] == 0
    assert out["n_seeds_tied"] == 0
    assert out["verdict"] == "FAIL"


# ── Invalid and non-finite seeds: INSUFFICIENT_SAMPLE, never dropped ─────────

def test_short_seed_list_is_insufficient():
    out = bv.compare_to_seeds(1.0, [0.0] * 199)
    assert out["status"] == bv.SAMPLE_STATUS_INSUFFICIENT
    assert out["p95"] is None and out["verdict"] is None


def test_any_nan_seed_makes_cell_insufficient():
    values = [0.0] * 199 + [float("nan")]
    assert bv.p95_nearest_rank(values) is None
    out = bv.compare_to_seeds(1.0, values)
    assert out["status"] == bv.SAMPLE_STATUS_INSUFFICIENT


def test_none_seed_makes_cell_insufficient_not_dropped():
    values = [0.0] * 199 + [None]
    cell = bv.cell_summary(1.0, values)
    assert cell["status"] == bv.SAMPLE_STATUS_INSUFFICIENT
    assert cell["invalid_seeds"] == 1
    assert len(cell["seed_values"]) == 200            # not dropped or replaced


def test_inf_seed_is_invalid():
    values = [0.0] * 199 + [math.inf]
    cell = bv.cell_summary(1.0, values)
    assert cell["status"] == bv.SAMPLE_STATUS_INSUFFICIENT
    assert cell["invalid_seeds"] == 1


def test_valid_200_seeds_give_ok_status():
    values = [float(v) for v in range(1, 201)]
    cell = bv.cell_summary(500.0, values)
    assert cell["status"] == bv.SAMPLE_STATUS_OK
    assert cell["verdict"] == "PASS"
    assert cell["invalid_seeds"] == 0


# ── Cell summary: strategy value and unexecutable/unsimulated handling ───────

def test_cell_strategy_none_is_insufficient():
    cell = bv.cell_summary(None, [0.0] * 200)
    assert cell["status"] == bv.SAMPLE_STATUS_INSUFFICIENT
    assert cell["verdict"] is None


def test_cell_strategy_nonfinite_is_insufficient():
    cell = bv.cell_summary(float("nan"), [0.0] * 200)
    assert cell["status"] == bv.SAMPLE_STATUS_INSUFFICIENT


def test_cell_unexecutable_arm_b_entry_is_insufficient():
    # Arm B frozen entry that cannot be simulated (pip failure) makes the cell insufficient.
    values = [float(v) for v in range(1, 201)]
    cell = bv.cell_summary(500.0, values, unexecutable_total=1, frozen_list=True)
    assert cell["status"] == bv.SAMPLE_STATUS_INSUFFICIENT
    assert cell["unexecutable_total"] == 1
    assert cell["verdict"] is None


def test_cell_unexecutable_arm_a_does_not_change_status():
    # Arm A pip failures are recorded, never redrawn, and do not invalidate the cell.
    values = [float(v) for v in range(1, 201)]
    cell = bv.cell_summary(500.0, values, unexecutable_total=3, frozen_list=False)
    assert cell["status"] == bv.SAMPLE_STATUS_OK
    assert cell["unexecutable_total"] == 3


# ── Task 63 list hashes (bar-list-v1) ────────────────────────────────────────

from datetime import datetime, timedelta, timezone


def _hrec(idx):
    base = datetime(2025, 3, 1, tzinfo=timezone.utc)
    return {"idx": idx, "dt": base + timedelta(hours=4 * idx)}


def test_bar_list_hash_reproducible():
    recs = [_hrec(i) for i in range(5)]
    a = bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", recs)
    b = bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", [dict(r) for r in recs])
    assert a == b
    assert len(a) == 64 and all(c in "0123456789abcdef" for c in a)


def test_bar_list_hash_matches_documented_serialization():
    recs = [_hrec(0), _hrec(2)]
    text = ("bar-list-v1\nlist=eligible\ninstrument=XAUUSD\ntimeframe=4H\n"
            "period=train\nrows=2\n0|2025-03-01T00:00:00Z\n2|2025-03-01T08:00:00Z\n")
    assert bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", recs) == \
        hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_bar_list_hash_changes_with_membership():
    full = [_hrec(i) for i in range(5)]
    dropped = [_hrec(i) for i in (0, 1, 2, 4)]
    assert bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", full) != \
        bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", dropped)


def test_bar_list_hash_changes_with_order():
    recs = [_hrec(i) for i in range(4)]
    swapped = [recs[0], recs[2], recs[1], recs[3]]
    assert bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", recs) != \
        bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", swapped)


def test_bar_list_hash_separates_instrument_timeframe_period_and_list():
    recs = [_hrec(i) for i in range(3)]
    base = bv.bar_list_sha256("XAUUSD", "4H", "eligible", "train", recs)
    assert base != bv.bar_list_sha256("XAUEUR", "4H", "eligible", "train", recs)
    assert base != bv.bar_list_sha256("XAUUSD", "1H", "eligible", "train", recs)
    assert base != bv.bar_list_sha256("XAUUSD", "4H", "eligible", "oos", recs)
    assert base != bv.bar_list_sha256("XAUUSD", "4H", "entry_frozen", "train", recs)


def test_bar_list_hash_empty_list_is_defined():
    empty = bv.bar_list_sha256("XAUUSD", "4H", "entry_frozen", "oos", [])
    text = "bar-list-v1\nlist=entry_frozen\ninstrument=XAUUSD\ntimeframe=4H\nperiod=oos\nrows=0\n"
    assert empty == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_utc_bar_stamp_rejects_naive_and_normalises_offset():
    with pytest.raises(ValueError):
        bv.utc_bar_stamp(datetime(2025, 3, 1))
    aware = datetime(2025, 3, 1, 9, 0, tzinfo=timezone(timedelta(hours=9)))
    assert bv.utc_bar_stamp(aware) == "2025-03-01T00:00:00Z"


# ── Task 63 manifest: stream completeness, draw counts, exclusions, pip invalidation ──

import types
from datetime import datetime as _dt
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import backtest_production_signal as bp

_PAIR = "XAUUSD"
_TF = "4H"
_COST = {"decimals": 2, "atr_sl": 0.97, "atr_tp1": 0.33, "atr_tp2": 0.67,
         "atr_tp3": 1.0, "pip_value": 0.1}


_SYDNEY = ZoneInfo("Australia/Sydney")
# H4 opens on the Sydney schedule: local wall-clock hours, 4 wall hours apart.
_SYDNEY_OPEN_HOURS = frozenset({23, 3, 7, 11, 15, 19})


def _sydney_open_times(n, start_utc):
    # Independent of the production helper: stdlib + zoneinfo only.
    local = start_utc.astimezone(_SYDNEY).replace(tzinfo=None)
    while local.hour not in _SYDNEY_OPEN_HOURS:
        local += timedelta(hours=1)
    out = []
    for _ in range(n):
        out.append(local.replace(tzinfo=_SYDNEY).astimezone(timezone.utc))
        local += timedelta(hours=4)
    return out


def _frame(n=1800, start=_dt(2025, 2, 1, tzinfo=timezone.utc)):
    times = _sydney_open_times(n, start)
    dts = pd.to_datetime(times, utc=True)
    return pd.DataFrame({"datetime": dts, "open": np.full(n, 3000.0)})


def _rec(df, idx, atr=1.0, gate2=True, period=None):
    dt = df["datetime"].iloc[idx].to_pydatetime()
    close = dt + timedelta(hours=4)
    if period is None:
        period = bv.decision_period(close)
    return {"idx": idx, "period": period, "dt": dt, "close4h": close,
            "atr": atr, "gate2": gate2, "strat_open": False}


def _run(monkeypatch, df, records, holds=None, seen_tfs=None):
    holds = holds or {}

    def fake_sim(t, df_, idx, atr_series, exit_tf=None):
        if seen_tfs is not None:
            seen_tfs.append(exit_tf)
        t.r_net = 1.0
        t.exit_time = df_["datetime"].iloc[t.candle_idx + holds.get(t.candle_idx, 1)].to_pydatetime()
        return t

    monkeypatch.setattr(bp, "_simulate_trade", fake_sim)
    monkeypatch.setattr(bp, "_exit_bar_index",
                        lambda t, dt_index: t.candle_idx + holds.get(t.candle_idx, 1))
    strat = {p: [types.SimpleNamespace(r_net=1.0)] for p in ("train", "validation", "oos")}
    return bp._random_baseline_cells(
        records, pair=_PAIR, tf_token=_TF, primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=df,
        atr_series=pd.Series(np.ones(len(df))), dt_index=None,
        cost_entry=0.0, cost_exit=0.0, strategy_trades=strat)


def test_random_baseline_passes_4h_primary_timeframe_to_simulator(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0), _rec(df, 2)]
    seen = []
    _run(monkeypatch, df, recs, seen_tfs=seen)
    assert seen, "simulator was never called"
    assert all(tf == bp.TF_4H for tf in seen)


def test_manifest_every_stream_has_digest_and_count(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0), _rec(df, 2), _rec(df, 4)]
    cells = _run(monkeypatch, df, recs)
    assert set(cells) == {f"{a}|{p}" for a in ("A", "B") for p in ("train", "validation", "oos")}
    for cell in cells.values():
        assert len(cell["streams"]) == bv.RANDOM_MASTER_SEEDS
        for s in cell["streams"]:
            key = bv.rng_key(s["master_seed"], s["arm"], _PAIR, _TF, s["period"])
            assert s["key"] == key
            assert s["sha256"] == bv.stream_digest(key)
            assert isinstance(s["draws"], int)
        assert sorted(s["master_seed"] for s in cell["streams"]) == list(range(bv.RANDOM_MASTER_SEEDS))


def test_manifest_draws_include_discarded_arm_a_draws(monkeypatch):
    df = _frame()
    # idx0 holds two bars (exit at idx2), so decision idx1 is blocked; idx3 is allowed.
    recs = [_rec(df, 0), _rec(df, 1), _rec(df, 3)]
    cells = _run(monkeypatch, df, recs, holds={0: 2})
    a_train = cells["A|train"]
    assert all(s["draws"] == 3 for s in a_train["streams"])
    assert a_train["draws_total"] == 3 * bv.RANDOM_MASTER_SEEDS
    b_train = cells["B|train"]
    assert all(s["draws"] == 3 for s in b_train["streams"])


def _idx_of(df, when_utc):
    hits = [i for i, v in enumerate(df["datetime"].tolist()) if v.to_pydatetime() == when_utc]
    assert len(hits) == 1, when_utc
    return hits[0]


def test_manifest_crossing_counted_per_seed_and_total(monkeypatch):
    df = _frame()
    # Decision 2025-06-10 01:00 UTC (11:00 AEST), exit 126 bars later at 2025-07-01 01:00 UTC (>= B1): crossing for both arms.
    idx_cross = _idx_of(df, _dt(2025, 6, 10, 1, tzinfo=timezone.utc))
    crossing = _rec(df, idx_cross)
    keep_oos = _rec(df, _idx_of(df, _dt(2025, 11, 1, tzinfo=timezone.utc)))
    cells = _run(monkeypatch, df, [crossing, keep_oos], holds={idx_cross: 126})
    n = bv.RANDOM_MASTER_SEEDS
    for arm in ("A", "B"):
        train = cells[f"{arm}|train"]
        assert train["excluded_by_reason"] == {bv.PURGE_EMBARGO: 0, bv.PURGE_OUTSIDE: 0,
                                               bv.PURGE_CROSSING: n}
        assert train["excluded_total"] == n
        assert all(s["excluded"][bv.PURGE_CROSSING] == 1 for s in train["streams"])
        assert cells[f"{arm}|oos"]["excluded_total"] == 0


def test_manifest_embargo_and_outside_counted_defensively(monkeypatch):
    df = _frame()
    # Upstream filters these before records; passed here to exercise the counters only.
    # Records are chronological and hold 1 bar, so Arm A is never blocked.
    outside = _rec(df, 0, period="train")
    outside["close4h"] = _dt(2024, 1, 1, 4, tzinfo=timezone.utc)
    embargo = _rec(df, _idx_of(df, _dt(2025, 6, 25, 1, tzinfo=timezone.utc)), period="train")
    cells = _run(monkeypatch, df, [outside, embargo])
    n = bv.RANDOM_MASTER_SEEDS
    for arm in ("A", "B"):
        train = cells[f"{arm}|train"]
        assert train["excluded_by_reason"] == {bv.PURGE_EMBARGO: n, bv.PURGE_OUTSIDE: n,
                                               bv.PURGE_CROSSING: 0}
        assert all(s["excluded"] == {bv.PURGE_EMBARGO: 1, bv.PURGE_OUTSIDE: 1,
                                     bv.PURGE_CROSSING: 0} for s in train["streams"])


def test_cell_pip_unexecutable_arm_b_invalidates_arm_a_does_not(monkeypatch):
    df = _frame()
    # Gate-2 record that fails the pip check: unexecutable for B; A also sees it (eligible).
    bad = _rec(df, 0, atr=0.05, gate2=True)
    good = _rec(df, 2, atr=1.0, gate2=False)  # not gate-2: A-only, B excludes it
    cells = _run(monkeypatch, df, [bad, good])
    b = cells["B|train"]
    a = cells["A|train"]
    assert b["unexecutable_total"] == bv.RANDOM_MASTER_SEEDS
    assert b["status"] == "INSUFFICIENT_SAMPLE"
    assert a["unexecutable_total"] == bv.RANDOM_MASTER_SEEDS
    assert a["status"] != "INSUFFICIENT_SAMPLE"
    # The pip-failing B entry is still in the frozen list and drew on every stream.
    assert all(s["draws"] == 1 and s["unexecutable"] == 1 for s in b["streams"])


def test_per_seed_and_aggregate_counts_are_separate(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0), _rec(df, 2)]
    cells = _run(monkeypatch, df, recs)
    a = cells["A|train"]
    per_seed_draws = {s["draws"] for s in a["streams"]}
    assert per_seed_draws == {2}                      # one stream: two draws
    assert a["draws_total"] == 2 * bv.RANDOM_MASTER_SEEDS  # aggregate over 200 streams
    assert a["draws_total"] != a["streams"][0]["draws"]
