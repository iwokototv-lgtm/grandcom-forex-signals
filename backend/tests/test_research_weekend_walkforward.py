"""Walk-forward integration for the research weekend policy (Data Task 6C).

Fast tests: fixture preflight counts and timeframe label mapping (in-process).
Slow tests: the real _run_walkforward on the synthetic fixture for H1 and H4 across
the four frozen configs with the policy ON, plus flag-off controls. Each run is a
fresh subprocess because RESEARCH_CONFIG is resolved at module import. Enable with
RUN_WF_INTEGRATION=1 (each H1 run takes tens of minutes).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "tests"))
sys.path.insert(0, str(BACKEND))

from walkforward_fixture import filler_inject as fi  # noqa: E402
from walkforward_fixture import drive2  # noqa: E402

CONFIGS = ["baseline", "trend_only", "exit_only", "combined"]

# Constructed expectations (derived from the injector's construction, not from the CSV).
EXPECTED_EXCLUDED = {"H4": 1691, "H1": 7487}
EXPECTED_RUNS = {"H4": 167, "H1": 161}
EXPECTED_ROWS = {"H4": 6756, "H1": 27024}
SEED = {"H4": 11, "H1": 12}

RUN_SLOW = os.environ.get("RUN_WF_INTEGRATION") == "1"


def _policy():
    from ml_engine import research_weekend_policy as p
    return p


def test_tf_label_maps_bps_constants():
    import backtest_production_signal as bps
    assert bps._rwp_tf_label(bps.TF_1H) == "H1"
    assert bps._rwp_tf_label(bps.TF_4H) == "H4"


@pytest.mark.parametrize("tf", ["H4", "H1"])
def test_fixture_preflight_exact_counts(tf):
    p = _policy()
    base = drive2.walk(drive2.opens(tf, drive2.START, drive2.END), SEED[tf])
    df = fi.inject(base, tf)
    assert len(df) == EXPECTED_ROWS[tf]
    mask, res = p.filler_mask(df, tf)
    assert res.filler_in_window == EXPECTED_EXCLUDED[tf]
    assert res.qualifying_runs == EXPECTED_RUNS[tf]
    assert res.runs_crossing_window == 0
    assert res.e2_adjacent_excluded == 0
    # Filler exclusions must be exactly the flattened in-window bars.
    flat = ((df["high"] - df["low"]) / df["close"]) <= 1e-4
    assert int(flat.sum()) == EXPECTED_EXCLUDED[tf]
    assert int((mask & flat).sum()) == EXPECTED_EXCLUDED[tf]


def test_d1_is_unfiltered_and_not_injected():
    # The policy covers H1/H4 only. D1 must return the unmodified base frame.
    frame = drive2.make_frames("D1", 13)
    base = drive2.walk(drive2.opens("D1", drive2.START, drive2.END), 13)
    assert frame.equals(base)


def _run_combo(tf, cfg, policy_on):
    env = {k: v for k, v in os.environ.items() if k not in ("AI_API_KEY", "BT_RESEARCH_WEEKEND_POLICY")}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "MONGO_URL": "", "BT_RESEARCH_CONFIG": cfg})
    if policy_on:
        env["BT_RESEARCH_WEEKEND_POLICY"] = "1"
    proc = subprocess.run(
        [sys.executable, str(BACKEND / "tests" / "walkforward_fixture" / "drive2.py"), tf],
        cwd=str(BACKEND), env=env, capture_output=True, text=True, timeout=6 * 3600,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    results = [json.loads(l[len("RESULT "):]) for l in proc.stdout.splitlines() if l.startswith("RESULT ")]
    assert len(results) == 1
    return results[0]


@pytest.mark.skipif(not RUN_SLOW, reason="set RUN_WF_INTEGRATION=1 to run the real walk-forward")
@pytest.mark.parametrize("tf", ["H4", "H1"])
def test_policy_on_all_configs(tf):
    results = {c: _run_combo(tf, c, True) for c in CONFIGS}
    for c, r in results.items():
        assert r["policy"] == "1"
        assert r["signals_raw"] > 0, c
        assert r["signals_used"] > 0, f"{c}: no eligible decisions"
        assert r["is_trades"] + r["val_trades"] + r["oos_trades"] > 0, f"{c}: no completed trades"
        ps = r["purge_breakdown"]["strategy"]
        assert ps["train"] + ps["validation"] + ps["test"] == r["signals_used"], c
        assert ps["crossing_excluded"] == 0 and ps["outside_interval"] == 0, c
    # Trend gate removes decisions relative to the same-exit baseline.
    assert results["trend_only"]["signals_used"] < results["baseline"]["signals_used"]
    assert results["combined"]["signals_used"] == results["trend_only"]["signals_used"]
    # Exit override does not change decisions.
    assert results["exit_only"]["signals_used"] == results["baseline"]["signals_used"]


@pytest.mark.skipif(not RUN_SLOW, reason="set RUN_WF_INTEGRATION=1 to run the real walk-forward")
@pytest.mark.parametrize("tf", ["H4", "H1"])
def test_flag_off_control_differs(tf):
    on = _run_combo(tf, "baseline", True)
    off = _run_combo(tf, "baseline", False)
    assert off["policy"] == ""
    assert off["signals_raw"] > on["signals_raw"]
    assert off["signals_used"] > on["signals_used"]
