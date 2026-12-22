"""Task 5: research configs (BASELINE, TREND_ONLY, EXIT_ONLY, COMBINED) synthetic verification.

Research only. Config selection is read at import of backtest_production_signal, so the
bps-level checks run in a subprocess with a controlled environment.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from ml_engine import mean_reversion_research_config as mrrc  # noqa: E402
from ml_engine.mean_reversion_trend_gated import (  # noqa: E402
    REJECT_EQUAL_EMA, REJECT_SELL_NOT_BEARISH, REJECT_BUY_NOT_BULLISH,
    REJECT_INSUFFICIENT_HISTORY, trend_gate,
)


def _probe(config_env, extra_env=None):
    """Import bps in a subprocess with the given BT_RESEARCH_CONFIG; return JSON or the error."""
    env = {k: v for k, v in os.environ.items() if k not in ("BT_RESEARCH_CONFIG", "BT_ATR_TP3")}
    if config_env is not None:
        env["BT_RESEARCH_CONFIG"] = config_env
    env.update(extra_env or {})
    code = (
        "import json, backtest_production_signal as b\n"
        "print(json.dumps({'cfg': b.RESEARCH_CONFIG.name, 'gate': b._RESEARCH_TREND_GATE,"
        " 'pairs': {p: {k: v for k, v in c.items() if k.startswith('atr_')} for p, c in b.PAIRS.items()},"
        " 'decimals': {p: c['decimals'] for p, c in b.PAIRS.items()}}))\n"
    )
    return subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env,
                          capture_output=True, text=True, timeout=240)


def _load(config_env, extra_env=None):
    r = _probe(config_env, extra_env)
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout.strip().splitlines()[-1])


# ── Config resolution (pure) ─────────────────────────────────────────────────

def test_default_is_baseline_and_no_override():
    cfg = mrrc.resolve(None)
    assert cfg.name == "baseline" and cfg.trend_gate is False and cfg.exit_profile == "baseline"
    assert mrrc.exit_atr_tp3(cfg) is None
    assert mrrc.resolve("") == cfg


@pytest.mark.parametrize("name,gate,exit_prof", [
    ("baseline", False, "baseline"),
    ("trend_only", True, "baseline"),
    ("exit_only", False, "tp3_2r"),
    ("combined", True, "tp3_2r"),
])
def test_four_configs_are_exactly_the_specified_combinations(name, gate, exit_prof):
    cfg = mrrc.resolve(name.upper())  # case-insensitive
    assert (cfg.trend_gate, cfg.exit_profile) == (gate, exit_prof)


def test_exit_override_only_touches_final_target():
    assert mrrc.exit_atr_tp3(mrrc.resolve("exit_only")) == 3.0
    assert mrrc.exit_atr_tp3(mrrc.resolve("trend_only")) is None


@pytest.mark.parametrize("bad", ["bogus", "tp3", "trend", "baseline2"])
def test_unknown_config_fails_explicitly(bad):
    with pytest.raises(ValueError, match="not valid"):
        mrrc.resolve(bad)


def test_effective_dict_reports_all_fields():
    d = mrrc.effective_dict(mrrc.resolve("combined"))
    assert d == {"name": "combined", "trend_gate": True, "exit_profile": "tp3_2r",
                 "atr_tp3_override": 3.0}


def test_timeframe_label_is_explicit_for_h1():
    assert mrrc.check_timeframe(mrrc.resolve("baseline"), "4h").startswith("4h")
    assert "not comparable to 4h" in mrrc.check_timeframe(mrrc.resolve("baseline"), "1h")
    with pytest.raises(ValueError):
        mrrc.check_timeframe(mrrc.resolve("baseline"), "1d")


# ── bps import-time wiring (subprocess) ──────────────────────────────────────

def test_default_bps_equals_baseline_values():
    unset = _load(None)
    base = _load("baseline")
    assert unset == base
    assert unset["cfg"] == "baseline" and unset["gate"] is False
    assert all(v["atr_tp3"] == 1.5 for v in unset["pairs"].values())


def test_exit_only_changes_only_final_target():
    base = _load("baseline")
    ex = _load("exit_only")
    assert ex["gate"] is False and ex["cfg"] == "exit_only"
    for pair in base["pairs"]:
        b, e = base["pairs"][pair], ex["pairs"][pair]
        assert set(b) == set(e)
        assert e["atr_tp3"] == 3.0 and b["atr_tp3"] == 1.5
        assert {k: b[k] for k in b if k != "atr_tp3"} == {k: e[k] for k in e if k != "atr_tp3"}


def test_trend_only_changes_gate_not_exits():
    base = _load("baseline")
    tr = _load("trend_only")
    assert tr["gate"] is True and tr["pairs"] == base["pairs"]


def test_combined_applies_both_independently():
    comb = _load("combined")
    ex = _load("exit_only")
    tr = _load("trend_only")
    assert comb["gate"] is True and comb["cfg"] == "combined"
    assert comb["pairs"] == ex["pairs"]
    assert tr["pairs"] == _load("baseline")["pairs"]


def test_invalid_env_fails_at_import():
    r = _probe("bogus")
    assert r.returncode != 0 and "not valid" in r.stderr


def test_exit_profile_with_bt_atr_tp3_conflicts_explicitly():
    r = _probe("exit_only", {"BT_ATR_TP3": "2.0"})
    assert r.returncode != 0 and "both set the final target" in r.stderr


def test_random_arm_levels_follow_selected_exit_config():
    """The random arm uses _baseline_levels with the same PAIRS cfg as the strategy."""
    code = (
        "import json, backtest_production_signal as b\n"
        "print(json.dumps(list(b._baseline_levels('BUY', 100.0, 1.0, b.PAIRS['XAUUSD']))))\n"
    )
    out = {}
    for name in ("baseline", "exit_only"):
        env = {k: v for k, v in os.environ.items() if k != "BT_ATR_TP3"}
        env["BT_RESEARCH_CONFIG"] = name
        r = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env,
                           capture_output=True, text=True, timeout=240)
        assert r.returncode == 0, r.stderr[-800:]
        out[name] = json.loads(r.stdout.strip().splitlines()[-1])
    sl_b, tp1_b, tp2_b, tp3_b = out["baseline"]
    sl_e, tp1_e, tp2_e, tp3_e = out["exit_only"]
    assert (sl_b, tp1_b, tp2_b) == (sl_e, tp1_e, tp2_e)
    assert tp3_b != tp3_e and tp3_e > tp3_b


# ── Trend gate: direction eligibility only, closed bars only ─────────────────

def _daily(closes, start="2025-01-01"):
    # Real D1 session opens (07:00 Sydney). Production daily bars are on this grid; a bar
    # off it has no known close and is never admitted by the gate.
    from datetime import date, timedelta
    from d1_session import d1_open_utc
    d0 = date.fromisoformat(start)
    idx = pd.DatetimeIndex([pd.Timestamp(d1_open_utc(d0 + timedelta(days=i))) for i in range(len(closes))], tz="UTC")
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes}, index=idx)


def _ts(df, back=0):
    # Decision at the last bar's real close (inclusive), plus `back` days.
    from d1_session import d1_close_utc
    return pd.Timestamp(d1_close_utc(df.index[-1].to_pydatetime())) + pd.Timedelta(days=back)


def test_uptrend_allows_buy_rejects_sell_without_flipping():
    df = _daily(np.linspace(100, 200, 80))
    ts = _ts(df)
    ok_b, rb, _ = trend_gate("BUY", df, ts)
    ok_s, rs, _ = trend_gate("SELL", df, ts)
    assert (ok_b, rb) == (True, "OK")
    assert (ok_s, rs) == (False, REJECT_SELL_NOT_BEARISH)


def test_downtrend_allows_sell_rejects_buy_symmetric():
    df = _daily(np.linspace(200, 100, 80))
    ts = _ts(df)
    assert trend_gate("SELL", df, ts)[:2] == (True, "OK")
    assert trend_gate("BUY", df, ts)[:2] == (False, REJECT_BUY_NOT_BULLISH)


def test_flat_closes_reject_both_directions():
    df = _daily(np.full(80, 150.0))
    ts = _ts(df)
    assert trend_gate("BUY", df, ts)[:2] == (False, REJECT_EQUAL_EMA)
    assert trend_gate("SELL", df, ts)[:2] == (False, REJECT_EQUAL_EMA)


def test_insufficient_history_rejects_explicitly():
    df = _daily(np.linspace(100, 200, 20))
    assert trend_gate("BUY", df, _ts(df))[:2] == (False, REJECT_INSUFFICIENT_HISTORY)


def test_forming_daily_bar_does_not_influence_gate():
    """A bar opening at the decision day's 00:00 is still forming at decision_ts and must be ignored.

    Appending a steep forming bar must leave the decision and the closed-bar count unchanged.
    """
    base = _daily(np.linspace(100, 200, 80))
    ts = _ts(base)  # the last closed bar's real close
    forming = _daily(np.concatenate([base["close"].values, [10.0]]))
    # the appended bar opens before ts but closes after it, so it is not closed at ts
    from d1_session import d1_close_utc
    assert pd.Timestamp(d1_close_utc(forming.index[-1].to_pydatetime())) > ts
    _, r1, i1 = trend_gate("BUY", base, ts)
    _, r2, i2 = trend_gate("BUY", forming, ts)
    assert (r1, i1["closed_bars"], i1["ema_fast"], i1["ema_slow"]) == \
           (r2, i2["closed_bars"], i2["ema_fast"], i2["ema_slow"])


# ── Accounting compatibility ─────────────────────────────────────────────────

def test_portfolio_result_defaults_to_legacy_accounting():
    import backtest_validation as bv
    fields = {f.name: f.default for f in bv.PortfolioResult.__dataclass_fields__.values()}
    assert fields["partial_exit_accounting"] == "legacy"
    assert "per_fill" in bv.PARTIAL_EXIT_MODES
