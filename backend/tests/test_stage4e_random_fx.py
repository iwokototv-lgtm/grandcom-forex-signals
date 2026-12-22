"""
Stage 4E synthetic tests: converted (USD corrected) random-baseline accounting.

Synthetic inputs only: no EURUSD import, no vendor access, no historical backtest.
Covers the shared converted per-unit R (converted_trade_r), the corrected random-baseline
cells (VALID / INSUFFICIENT_SAMPLE / INVALID_FX), FX failure rules, Arm A / Arm B draw
ordering, 200-seed handling, nearest-rank P95, strict beat and equality, index-policy
unavailability, currency consistency and runtime comparison dispatch.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import os
import types

import numpy as np
import pandas as pd
import pytest

import backtest_validation as bv
import backtest_production_signal as bp
import fx_conversion as fxc
from fx_conversion import EurUsdH1Series


UTC = timezone.utc
_dt = datetime

_PAIR = "XAUUSD"
_EUR_PAIR = "XAUEUR"
_TF = "4H"
_COST = {"decimals": 2, "atr_sl": 0.97, "atr_tp1": 0.33, "atr_tp2": 0.67,
         "atr_tp3": 1.0, "pip_value": 0.1}

_SYDNEY = ZoneInfo("Australia/Sydney")
_SYDNEY_OPEN_HOURS = frozenset({23, 3, 7, 11, 15, 19})


# ── fixtures (same construction as tests/test_random_baseline.py) ───────────

def _sydney_open_times(n, start_utc):
    local = start_utc.astimezone(_SYDNEY).replace(tzinfo=None)
    while local.hour not in _SYDNEY_OPEN_HOURS:
        local += timedelta(hours=1)
    out = []
    for _ in range(n):
        out.append(local.replace(tzinfo=_SYDNEY).astimezone(UTC))
        local += timedelta(hours=4)
    return out


def _frame(n=1800, start=_dt(2025, 2, 1, tzinfo=UTC)):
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


# ── trade and fill builders ───────────────────────────────────────────────────

_FILL_PRICES = {"TP1": 2004.0, "TP2": 2008.0, "TP3": 2012.0, "SL": 1991.75, "BE": 2000.0,
                "TIMEOUT": 2001.0}


def _fill(fill_type, ts, fraction, gross_per_unit, candle_index=0):
    return {"fill_type": fill_type, "candle_index": candle_index,
            "scheduled_close_utc": ts, "price": _FILL_PRICES[fill_type],
            "closed_fraction": fraction, "remaining_fraction": 0.0,
            "gross_per_unit": gross_per_unit}


def _trade(entry_time, fills, risk=8.25, entry_cost=0.4345, exit_cost=0.44793,
           sl=1991.75, entry=2000.0, pair=_PAIR, candle_idx=0, fill_time=None):
    # fill_time is the actual entry candle open. Default: the same instant as entry_time, which
    # is the real next-bar open for the fixtures that use T_ENTRY. Tests that model a gap pass it.
    t = bp.Trade(pair=pair, direction="BUY", entry_price=entry, entry_time=entry_time,
                 sl_price=sl, tp1_price=2004.0, tp2_price=2008.0, tp3_price=2012.0,
                 atr_at_entry=5.0, cost_per_unit=entry_cost + exit_cost, candle_idx=candle_idx,
                 confidence=80.0, signal_source="strategy",
                 entry_cost_per_unit=entry_cost, exit_cost_per_unit=exit_cost,
                 fill_time=fill_time if fill_time is not None else entry_time)
    t.initial_risk_per_unit = risk
    t.fills = list(fills)
    t.exit_time = fills[-1]["scheduled_close_utc"] if fills else entry_time
    return t


class _ScriptedFx(EurUsdH1Series):
    """EurUsdH1Series whose lookup is replaced by a callable (synthetic rates only)."""

    def __init__(self, lookup_fn=None):
        start = _dt(2026, 1, 1, tzinfo=UTC)
        opens = [start + timedelta(hours=h) for h in range(24 * 60)]
        super().__init__(opens, [1.10] * len(opens), "synthetic")
        self._fn = lookup_fn

    def lookup(self, event_utc):
        if self._fn is None:
            return super().lookup(event_utc)
        return self._fn(event_utc)


class _Rate:
    def __init__(self, rate, stale=False):
        self.rate = rate
        self._stale = stale

    def to_audit_dict(self):
        return {"fx_rate": self.rate, "fx_stale": self._stale}


def _forbidden_fx():
    """Provider whose lookup fails: proves the FX provider is never touched for a USD quote."""
    def boom(ts):
        raise AssertionError("FX provider accessed for a USD-quoted pair")
    return _ScriptedFx(boom)


def _invalid_fx(ts):
    raise fxc.FxInvalid(fxc.FX_INVALID, "synthetic invalid")


def _acct_usd(fx=None):
    return bp.StrategyAccounting(mode=bp.ACCOUNTING_USD_CORRECTED, fx=fx)


def _acct_eur(fx):
    return bp.StrategyAccounting(mode=bp.ACCOUNTING_USD_CORRECTED, fx=fx)


T_ENTRY = _dt(2026, 1, 5, 1, 0, tzinfo=UTC)
T_TP1 = _dt(2026, 1, 5, 5, 0, tzinfo=UTC)
T_FINAL = _dt(2026, 1, 5, 9, 0, tzinfo=UTC)


# ── shared converted R ────────────────────────────────────────────────────────

def test_reference_10_unit_equivalent_r_is_0_480918():
    # Approved reference: gross 4.85, entry 0.4345, exit 0.44793, risk 8.25 per unit.
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    c = bp.converted_trade_r(t, _PAIR, _acct_usd())
    assert c.status == bp.CONVERTED_R_OK
    assert c.gross_usd_per_unit == pytest.approx(4.85)
    assert c.entry_cost_usd_per_unit == pytest.approx(0.4345)
    assert c.exit_cost_usd_per_unit == pytest.approx(0.44793)
    assert c.risk_usd_per_unit == pytest.approx(8.25)
    assert (c.gross_usd_per_unit - c.entry_cost_usd_per_unit - c.exit_cost_usd_per_unit) == pytest.approx(3.96757)
    assert c.r == pytest.approx(0.480918, abs=1e-6)
    assert c.r == pytest.approx(3.96757 / 8.25)


def test_three_fill_reconciliation_through_converted_trade_r():
    # Approved three-fill reference, EUR quote, entry FX 1.10, stop distance 7.5 (risk 8.25 USD).
    t_tp2 = _dt(2026, 1, 5, 6, 0, tzinfo=UTC)
    t_tp3 = _dt(2026, 1, 5, 8, 0, tzinfo=UTC)
    rates = {T_ENTRY: 1.10, T_TP1: 1.12, t_tp2: 1.14, t_tp3: 1.16}
    series = _ScriptedFx(lambda ts: _Rate(rates[ts]))
    fills = [_fill("TP1", T_TP1, 0.50, 2.5), _fill("TP2", t_tp2, 0.30, 5.0),
             _fill("TP3", t_tp3, 0.20, 7.5)]
    t = _trade(T_ENTRY, fills, risk=7.5, sl=1992.5, entry=2000.0, entry_cost=0.395, exit_cost=0.395)
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == pytest.approx(1.10)
    # Gross contributions: closed_fraction x gross_per_unit x fill FX.
    gross = [f["closed_fraction"] * f["gross_per_unit"] * rates[f["scheduled_close_utc"]] for f in fills]
    assert gross == pytest.approx([1.40000, 1.71000, 1.74000])
    assert sum(gross) == pytest.approx(4.85000)
    # Exit cost contributions: closed_fraction x exit_cost_per_unit x fill FX.
    exits = [f["closed_fraction"] * 0.395 * rates[f["scheduled_close_utc"]] for f in fills]
    assert exits == pytest.approx([0.22120, 0.13509, 0.09164])
    assert sum(exits) == pytest.approx(0.44793)
    assert c.gross_usd_per_unit == pytest.approx(4.85000)
    assert c.entry_cost_usd_per_unit == pytest.approx(0.43450)
    assert c.exit_cost_usd_per_unit == pytest.approx(0.44793)
    assert c.risk_usd_per_unit == pytest.approx(8.25000)
    net = c.gross_usd_per_unit - c.entry_cost_usd_per_unit - c.exit_cost_usd_per_unit
    assert net == pytest.approx(3.96757)
    assert c.r == pytest.approx(0.4809175757575758, rel=1e-12)
    # Audit trail: one entry record plus one record per fill, each with its own FX rate.
    assert [a["leg"] for a in c.fill_audit] == ["entry", "TP1", "TP2", "TP3"]
    assert [a["fx_rate"] for a in c.fill_audit] == pytest.approx([1.10, 1.12, 1.14, 1.16])


def test_identical_fills_give_identical_strategy_and_random_r():
    fills = [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)]
    s = _trade(T_ENTRY, fills)
    r = _trade(T_ENTRY, fills)
    r.signal_source = "random"
    cs = bp.converted_trade_r(s, _PAIR, _acct_usd())
    cr = bp.converted_trade_r(r, _PAIR, _acct_usd())
    assert cs.r == cr.r


def test_different_random_exit_time_uses_its_own_fx_rate():
    series = _ScriptedFx(lambda ts: _Rate(1.10 if ts == T_FINAL else 1.20))
    t = _trade(T_ENTRY, [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)])
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert c.status == bp.CONVERTED_R_OK
    assert c.gross_usd_per_unit == pytest.approx(4.85 * 1.10)
    assert c.entry_rate == pytest.approx(1.20)


def test_multiple_partials_use_their_own_fill_fx():
    rates = {T_TP1: 1.10, T_FINAL: 1.30}
    series = _ScriptedFx(lambda ts: _Rate(rates[ts] if ts in rates else 1.20))
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert rates[T_TP1] != rates[T_FINAL]
    assert c.gross_usd_per_unit == pytest.approx(0.5 * 5.0 * 1.10 + 0.5 * 4.7 * 1.30)
    # Not the aggregate gross times the final rate.
    assert c.gross_usd_per_unit != pytest.approx(4.85 * 1.30)


def test_exit_costs_are_proportional_to_closed_fractions():
    t_a = _dt(2026, 1, 5, 4, 0, tzinfo=UTC)
    t_b = _dt(2026, 1, 5, 6, 0, tzinfo=UTC)
    t_c = _dt(2026, 1, 5, 8, 0, tzinfo=UTC)
    fills = [_fill("TP1", t_a, 0.3, 5.0), _fill("TP2", t_b, 0.3, 6.0), _fill("TIMEOUT", t_c, 0.4, 4.0)]
    t = _trade(T_ENTRY, fills, exit_cost=0.5)
    c = bp.converted_trade_r(t, _PAIR, _acct_usd())
    assert c.exit_cost_usd_per_unit == pytest.approx(0.5 * (0.3 + 0.3 + 0.4))


def test_risk_denominator_is_original_stop_distance_not_adjusted_stop():
    # Stop moved to breakeven after TP1: the R denominator must stay the original 8.25.
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("BE", T_FINAL, 0.5, 0.0)], risk=8.25)
    t.current_sl = 2000.0
    c = bp.converted_trade_r(t, _PAIR, _acct_usd())
    assert c.risk_usd_per_unit == pytest.approx(8.25)
    # Closed fractions sum to 1 across the trade, so the full exit cost is charged once.
    assert c.r == pytest.approx((2.5 - 0.4345 - 0.44793) / 8.25)


def test_xauusd_identity_never_touches_provider():
    t = _trade(T_ENTRY, [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)])
    c = bp.converted_trade_r(t, _PAIR, _acct_usd(fx=_forbidden_fx()))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.0


def test_xauusd_identity_matches_native_usd_per_unit_accounting():
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    c = bp.converted_trade_r(t, _PAIR, _acct_usd(fx=_forbidden_fx()))
    native = (0.5 * 5.0 + 0.5 * 4.7 - 0.4345 - 0.44793) / 8.25
    assert c.r == pytest.approx(native)


def test_legacy_numerics_preserved():
    # Legacy period mean is the mean of native r_net, unchanged by Stage 4E.
    trades = [types.SimpleNamespace(r_net=0.5), types.SimpleNamespace(r_net=1.5)]
    assert bp._period_mean_r(trades) == pytest.approx(1.0)


def test_legacy_dispatch_uses_legacy_recorder_and_not_corrected(monkeypatch):
    calls = []
    monkeypatch.setattr(bp, "_random_baseline_cells", lambda **kw: calls.append("legacy") or {"x": 1})
    monkeypatch.setattr(bp, "_random_baseline_cells_corrected",
                        lambda **kw: calls.append("corrected") or {"x": 2})
    out = bp._random_cells_for_run(
        accounting=bp.StrategyAccounting(mode=bp.ACCOUNTING_LEGACY, fx=None), split_policy="date",
        records=[], pair=_PAIR, tf_token=_TF, primary_tf=bp.TF_4H, cfg=_COST,
        df_4h_full=None, atr_series=None, dt_index=None, cost_entry=0.0, cost_exit=0.0,
        strategy_trades={})
    assert calls == ["legacy"]
    assert out == {"x": 1}


# ── FX failure rules ─────────────────────────────────────────────────────────

def test_missing_entry_fx_rejects_with_fx_missing():
    # Series starts after the entry timestamp: no rate at or before the entry.
    series = EurUsdH1Series([T_FINAL], [1.10], "synthetic")
    t = _trade(T_ENTRY, [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)])
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert c.status == bp.CONVERTED_R_FX_MISSING
    assert c.r is None


def test_invalid_entry_fx_rejects_with_fx_invalid():
    def bad(ts):
        raise fxc.FxInvalid(fxc.FX_INVALID, "synthetic invalid entry rate")
    t = _trade(T_ENTRY, [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)])
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(_ScriptedFx(bad)))
    assert c.status == bp.CONVERTED_R_FX_INVALID


def test_missing_partial_fx_is_fatal():
    # Partial fill beyond the series end: lookup raises FxMissing, which must propagate.
    def missing_on_partial(ts):
        if ts == T_TP1:
            raise fxc.FxMissing("synthetic missing partial")
        return _Rate(1.10)
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    with pytest.raises(fxc.FxError):
        bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(_ScriptedFx(missing_on_partial)))


def test_invalid_partial_fx_is_fatal():
    def bad_on_partial(ts):
        if ts == T_TP1:
            raise fxc.FxInvalid(fxc.FX_INVALID, "synthetic invalid partial")
        return _Rate(1.10)
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    with pytest.raises(fxc.FxError):
        bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(_ScriptedFx(bad_on_partial)))


def test_invalid_final_fx_is_fatal():
    def bad_on_final(ts):
        if ts == T_FINAL:
            raise fxc.FxInvalid(fxc.FX_INVALID, "synthetic invalid final")
        return _Rate(1.10)
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    with pytest.raises(fxc.FxError):
        bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(_ScriptedFx(bad_on_final)))


def test_stale_fx_is_retained_and_flagged():
    series = _ScriptedFx(lambda ts: _Rate(1.10, stale=True))
    t = _trade(T_ENTRY, [_fill("TP1", T_TP1, 0.5, 5.0), _fill("TIMEOUT", T_FINAL, 0.5, 4.7)])
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert c.status == bp.CONVERTED_R_OK
    stale = sum(1 for a in c.fill_audit if a.get("fx_stale"))
    assert stale == 3  # entry + two fills
    assert len(c.fill_audit) == 3


# ── comparison cells ─────────────────────────────────────────────────────────

def _run_corrected(monkeypatch, df, records, fake_sim, *, holds=None, strat=None, acct=None,
                   pair=_PAIR, audit=None):
    holds = holds or {}

    def sim(t, df_, idx, atr_series, exit_tf=None):
        return fake_sim(t, df_, idx)

    monkeypatch.setattr(bp, "_simulate_trade", sim)
    monkeypatch.setattr(bp, "_exit_bar_index",
                        lambda t, dt_index: t.candle_idx + holds.get(t.candle_idx, 1))
    if strat is None:
        strat = {p: [] for p in ("train", "validation", "oos")}
    return bp._random_baseline_cells_corrected(
        records, pair=pair, tf_token=_TF, primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=df,
        atr_series=pd.Series(np.ones(len(df))), dt_index=None,
        cost_entry=0.0, cost_exit=0.0, strategy_trades=strat,
        accounting=acct or _acct_usd(), audit=audit)


def _constant_sim(r_gross=4.85, risk=8.25):
    def sim(t, df_, idx):
        ts = df_["datetime"].iloc[t.candle_idx + 1].to_pydatetime()
        t.fills = [_fill("TIMEOUT", ts, 1.0, r_gross, candle_index=t.candle_idx)]
        t.initial_risk_per_unit = risk
        t.exit_time = ts
        t.entry_cost_per_unit = 0.0
        t.exit_cost_per_unit = 0.0
        t.r_net = 1.0
        return t
    return sim


def test_exactly_200_valid_seeds_and_streams_per_cell(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0, period="validation"), _rec(df, 2, period="validation")]
    strat = {p: [_trade(df["datetime"].iloc[0].to_pydatetime(), [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)])]
             for p in ("train", "validation", "oos")}
    out = _run_corrected(monkeypatch, df, recs, _constant_sim(), strat=strat)
    for key, cell in out.items():
        assert cell["seeds_total"] == bv.RANDOM_MASTER_SEEDS == 200
        assert len(cell["seed_values"]) == 200
        assert len(cell["streams"]) == 200


def test_p95_nearest_rank_is_190th_ordered_value():
    values = [float(i) for i in range(200)]
    p95 = bv.p95_nearest_rank(values)
    assert p95 == sorted(values)[bv.P95_RANK_INDEX] == 189.0


def test_strict_beat_is_pass():
    s = bv.compare_to_seeds(0.6, [0.5] * 200)
    assert s["verdict"] == "PASS"


def test_equality_at_p95_is_fail():
    s = bv.compare_to_seeds(0.5, [0.5] * 200)
    assert s["verdict"] == "FAIL"
    assert s["n_seeds_tied"] == 200


def test_incomplete_seed_distribution_never_passes():
    s = bv.compare_to_seeds(10.0, [0.1] * 199)
    assert s["status"] != bv.SAMPLE_STATUS_OK
    assert s["verdict"] is None
    assert s["p95"] is None


def test_insufficient_sample_when_bucket_empty(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0, period="validation")]  # only validation; train and oos are empty
    out = _run_corrected(monkeypatch, df, recs, _constant_sim())
    for arm in ("A", "B"):
        assert out[f"{arm}|train"]["status"] == "INSUFFICIENT_SAMPLE"
        assert out[f"{arm}|train"]["verdict"] is None


_VAL_START = _dt(2025, 8, 1, tzinfo=UTC)  # inside validation, before the B2 embargo (2025-09-21)
_UNRELATED = ("A|train", "B|train", "A|oos", "B|oos")


def test_invalid_fx_cell_is_invalid_not_insufficient(monkeypatch):
    df = _frame(start=_VAL_START)
    recs = [_rec(df, 0), _rec(df, 2)]
    assert all(r["period"] == bv.decision_period(r["close4h"]) == "validation" for r in recs)
    strat = {p: [] for p in ("train", "validation", "oos")}
    out = _run_corrected(monkeypatch, df, recs, _constant_sim(), strat=strat,
                         acct=_acct_eur(_ScriptedFx(_invalid_fx)), pair=_EUR_PAIR)
    cell = out["A|validation"]
    assert cell["status"] == "INVALID_FX"
    assert cell["status"] != "INSUFFICIENT_SAMPLE"
    assert cell["invalid_observations"]
    assert cell["verdict"] is None
    assert cell["p95"] is None
    for key in _UNRELATED:
        assert out[key]["status"] != "INVALID_FX", key
        assert not out[key]["invalid_observations"], key


def test_no_pass_from_fx_invalid_strategy_population(monkeypatch):
    df = _frame(start=_VAL_START)
    recs = [_rec(df, 0), _rec(df, 2)]
    assert all(r["period"] == "validation" for r in recs)
    bad = _trade(df["datetime"].iloc[0].to_pydatetime(), [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)],
                 pair=_EUR_PAIR)
    series = _ScriptedFx(_invalid_fx)
    strat = {"train": [], "validation": [bad], "oos": []}
    out = _run_corrected(monkeypatch, df, recs, _constant_sim(), strat=strat,
                         acct=_acct_eur(series), pair=_EUR_PAIR)
    for arm in ("A", "B"):
        cell = out[f"{arm}|validation"]
        assert cell["strategy_fx_invalid"]
        assert cell["status"] == "INVALID_FX"
        assert cell["verdict"] is None
        assert cell["p95"] is None


def test_invalid_observation_retained_and_counted(monkeypatch):
    df = _frame(start=_VAL_START)
    recs = [_rec(df, 0), _rec(df, 2)]
    out = _run_corrected(monkeypatch, df, recs, _constant_sim(),
                         acct=_acct_eur(_ScriptedFx(_invalid_fx)), pair=_EUR_PAIR)
    cell = out["A|validation"]
    # Two validation records, each rejected for every seed: 200 seeds x 2 records = 400.
    assert len(cell["invalid_observations"]) == 400
    assert all(o["period"] == "validation" and o["arm"] == "A" for o in cell["invalid_observations"])
    assert len(cell["seed_values"]) == 200  # invalid seeds kept, not dropped
    assert cell["seeds_valid"] == 0
    # Identity fields present on every invalid observation (bps _corrected_bucket_r append).
    obs = cell["invalid_observations"]
    frame_times = {ts.isoformat() for ts in df["datetime"].iloc[[0, 2]].map(lambda x: x.to_pydatetime())}
    assert {"seed", "arm", "period", "candle_index", "entry_time", "status"} <= set(obs[0])
    assert {o["seed"] for o in obs} == set(range(200))
    assert {o["candle_index"] for o in obs} == {0, 2}
    assert {o["status"] for o in obs} == {bp.CONVERTED_R_FX_INVALID}
    assert {o["entry_time"] for o in obs} <= frame_times


def test_fx_invalid_seed_invalidates_the_cell(monkeypatch):
    df = _frame(start=_VAL_START)
    recs = [_rec(df, 0)]
    assert recs[0]["period"] == "validation"
    calls = {"n": 0}

    def flaky(ts):
        calls["n"] += 1
        if calls["n"] == 1:
            raise fxc.FxInvalid(fxc.FX_INVALID, "synthetic invalid one seed")
        return _Rate(1.10)

    out = _run_corrected(monkeypatch, df, recs, _constant_sim(),
                         acct=_acct_eur(_ScriptedFx(flaky)), pair=_EUR_PAIR)
    # Exactly one seed sees an invalid entry rate, so exactly one cell is invalidated.
    assert sum(c["fx_invalid_seeds"] for c in out.values()) == 1
    cell = out["A|validation"]
    assert cell["fx_invalid_seeds"] == 1
    assert cell["status"] == "INVALID_FX"
    assert cell["verdict"] is None
    for key in _UNRELATED:
        assert out[key]["fx_invalid_seeds"] == 0, key
        assert out[key]["status"] != "INVALID_FX", key


def test_arm_a_draw_order_and_counts_match_legacy(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0), _rec(df, 2), _rec(df, 4)]
    strat = {p: [] for p in ("train", "validation", "oos")}
    corrected = _run_corrected(monkeypatch, df, recs, _constant_sim(), strat=strat)
    legacy_calls = {}

    def legacy_sim(t, df_, idx, atr_series, exit_tf=None):
        t.r_net = 1.0
        t.exit_time = ts = df_["datetime"].iloc[t.candle_idx + 1].to_pydatetime()
        t.fills = [_fill("TIMEOUT", ts, 1.0, 4.85, candle_index=t.candle_idx)]
        t.initial_risk_per_unit = 8.25
        return t

    monkeypatch.setattr(bp, "_simulate_trade", legacy_sim)
    monkeypatch.setattr(bp, "_exit_bar_index", lambda t, dt_index: t.candle_idx + 1)
    legacy = bp._random_baseline_cells(
        recs, pair=_PAIR, tf_token=_TF, primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=df,
        atr_series=pd.Series(np.ones(len(df))), dt_index=None,
        cost_entry=0.0, cost_exit=0.0, strategy_trades=strat)
    for period in corrected:
        assert corrected[period]["draws_total"] == legacy[period]["draws_total"]
        assert corrected[period]["excluded_total"] == legacy[period]["excluded_total"]
        assert corrected[period]["eligible_bar_count"] == legacy[period]["eligible_bar_count"]
        assert corrected[period]["eligible_bar_sha256"] == legacy[period]["eligible_bar_sha256"]
        assert [s["key"] for s in corrected[period]["streams"]] == \
               [s["key"] for s in legacy[period]["streams"]]
        assert [s["sha256"] for s in corrected[period]["streams"]] == \
               [s["sha256"] for s in legacy[period]["streams"]]


def test_arm_b_matched_opportunities_preserved(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0, gate2=True), _rec(df, 2, gate2=True), _rec(df, 4, gate2=True)]
    strat = {p: [] for p in ("train", "validation", "oos")}
    corrected = _run_corrected(monkeypatch, df, recs, _constant_sim(), strat=strat)

    def legacy_sim(t, df_, idx, atr_series, exit_tf=None):
        t.r_net = 1.0
        t.exit_time = ts = df_["datetime"].iloc[t.candle_idx + 1].to_pydatetime()
        t.fills = [_fill("TIMEOUT", ts, 1.0, 4.85, candle_index=t.candle_idx)]
        t.initial_risk_per_unit = 8.25
        return t

    monkeypatch.setattr(bp, "_simulate_trade", legacy_sim)
    monkeypatch.setattr(bp, "_exit_bar_index", lambda t, dt_index: t.candle_idx + 1)
    legacy = bp._random_baseline_cells(
        recs, pair=_PAIR, tf_token=_TF, primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=df,
        atr_series=pd.Series(np.ones(len(df))), dt_index=None,
        cost_entry=0.0, cost_exit=0.0, strategy_trades=strat)
    b_keys = [k for k in corrected if k.startswith("B|")]
    assert b_keys
    for k in b_keys:
        # Same frozen Arm B opportunities: identical draws, exclusions and stream digests.
        assert corrected[k]["draws_total"] == legacy[k]["draws_total"]
        assert corrected[k]["excluded_total"] == legacy[k]["excluded_total"]
        assert corrected[k]["eligible_bar_sha256"] == legacy[k]["eligible_bar_sha256"]
        assert [s["sha256"] for s in corrected[k]["streams"]] == \
               [s["sha256"] for s in legacy[k]["streams"]]
        assert len(corrected[k]["seed_values"]) == 200


def test_index_policy_random_comparison_unavailable(monkeypatch):
    def boom(**kw):
        raise AssertionError("random recorder must not run for split_policy=index")
    monkeypatch.setattr(bp, "_random_baseline_cells", boom)
    monkeypatch.setattr(bp, "_random_baseline_cells_corrected", boom)
    for mode in (bp.ACCOUNTING_LEGACY, bp.ACCOUNTING_USD_CORRECTED):
        acct = bp.StrategyAccounting(mode=mode, fx=None)
        out = bp._random_cells_for_run(
            accounting=acct, split_policy="index", records=[], pair=_PAIR, tf_token=_TF,
            primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=None, atr_series=None, dt_index=None,
            cost_entry=0.0, cost_exit=0.0, strategy_trades={})
        assert out["status"] == "unavailable"


def test_strategy_and_random_currency_consistency(monkeypatch):
    df = _frame()
    recs = [_rec(df, 0, period="validation")]
    out = _run_corrected(monkeypatch, df, recs, _constant_sim())
    for cell in out.values():
        assert cell["currency"] == "USD"
        assert cell["accounting"] == "usd_corrected"


def test_runtime_dispatch_corrected_never_reaches_native_recorder(monkeypatch):
    calls = []
    monkeypatch.setattr(bp, "_random_baseline_cells",
                        lambda **kw: calls.append("native") or {})
    monkeypatch.setattr(bp, "_random_baseline_cells_corrected",
                        lambda **kw: calls.append(("corrected", kw["accounting"].mode)) or {})
    acct = _acct_usd()
    bp._random_cells_for_run(
        accounting=acct, split_policy="date", records=[], pair=_PAIR, tf_token=_TF,
        primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=None, atr_series=None, dt_index=None,
        cost_entry=0.0, cost_exit=0.0, strategy_trades={})
    assert calls == [("corrected", bp.ACCOUNTING_USD_CORRECTED)]


# ── Entry-FX timestamp regression (A–J). Entry FX = latest closed EURUSD H1 candle whose
#    close <= the ACTUAL entry candle open (trade.fill_time). Not the decision open, not the
#    scheduled decision close, not the entry candle close. ─────────────────────────────────

def _h(y, mo, d, hh, mm=0):
    return _dt(y, mo, d, hh, mm, tzinfo=UTC)


def _real_fx(open_times, rates):
    """Real EurUsdH1Series (no stubbing): closes are open + 1h, lookup is the production code."""
    return fxc.EurUsdH1Series(open_times, rates, "synthetic")


def _entry_only_trade(entry_time, entry_open, risk=7.5, entry_cost=0.395, exit_cost=0.395):
    """Trade with a decision open (entry_time) and an actual entry open (fill_time)."""
    return _trade(entry_time, [_fill("TIMEOUT", entry_open + timedelta(hours=1), 1.0, 4.85)],
                  risk=risk, entry_cost=entry_cost, exit_cost=exit_cost, fill_time=entry_open)


# A. H1: decision open differs from actual next open; the two eligible FX rates differ.
def test_A_h1_entry_fx_uses_actual_next_open_not_decision_open():
    t_dec = _h(2026, 1, 5, 0)           # decision candle open
    t_entry = _h(2026, 1, 5, 1)         # actual next H1 open
    # Candle opening 00:00 closes 01:00 (= decision open+1h) with rate 1.10; the entry
    # candle opening 01:00 closes 02:00 with rate 1.12. Entry at 01:00 may only use 1.10
    # (the candle closed at 01:00). The bug used the decision open label: rate 1.10 too.
    fx = _real_fx([t_dec - timedelta(hours=1), t_dec, t_entry], [1.09, 1.10, 1.12])
    c = bp.converted_trade_r(_entry_only_trade(t_dec, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.10
    assert c.entry_event_utc == t_entry
    assert c.fill_audit[0]["fx_bar_close_utc"] == t_entry.isoformat()
    # Same trade with the decision open as the only available close differs:
    fx_decision_only = _real_fx([t_dec - timedelta(hours=1)], [1.09])
    c2 = bp.converted_trade_r(_entry_only_trade(t_dec, t_dec), _EUR_PAIR, _acct_eur(fx_decision_only))
    assert c2.entry_rate == 1.09  # decision open picks the earlier candle, not the entry-open one


# B. H4: same rule with a 4-hour decision bar and a 4-hour actual next open.
def test_B_h4_entry_fx_uses_actual_next_open_not_decision_open():
    t_dec = _h(2026, 1, 5, 4)
    t_entry = _h(2026, 1, 5, 8)
    fx = _real_fx([_h(2026, 1, 5, 3), _h(2026, 1, 5, 7)], [1.10, 1.14])
    # Candle opening 07:00 closes 08:00 == t_entry: eligible at the entry open, not at 04:00.
    c = bp.converted_trade_r(_entry_only_trade(t_dec, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.14
    assert c.entry_event_utc == t_entry


# C. Weekend gap: actual next available entry open is far after the scheduled decision close.
def test_C_weekend_gap_uses_actual_next_open_not_scheduled_close():
    t_dec = _h(2026, 1, 9, 20)                 # Friday decision open
    scheduled_close = t_dec + timedelta(hours=4)  # Saturday 00:00 (market closed)
    t_entry = _h(2026, 1, 12, 22)              # Monday actual next open after the gap
    fx = _real_fx([_h(2026, 1, 9, 19), _h(2026, 1, 12, 21)], [1.10, 1.13])
    c = bp.converted_trade_r(_entry_only_trade(t_dec, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.13                # scheduled close would have given 1.10
    assert c.entry_event_utc == t_entry
    assert c.entry_event_utc != scheduled_close


# D. Exact equality: a candle whose close equals the entry open is accepted.
def test_D_exact_close_equality_at_entry_open_is_accepted():
    t_entry = _h(2026, 1, 5, 1)
    fx = _real_fx([t_entry - timedelta(hours=1), t_entry], [1.10, 1.20])
    c = bp.converted_trade_r(_entry_only_trade(t_entry, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.10
    assert c.fill_audit[0]["fx_bar_close_utc"] == t_entry.isoformat()  # close == event, accepted


# E. A candle that closes after the entry open must not be used.
def test_E_fx_candle_closing_after_entry_is_not_used():
    t_entry = _h(2026, 1, 5, 1)
    # Candle opening at the entry time closes one hour later: must not be selected.
    fx = _real_fx([t_entry - timedelta(hours=1), t_entry], [1.10, 1.20])
    c = bp.converted_trade_r(_entry_only_trade(t_entry, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.entry_rate == 1.10
    assert c.entry_rate != 1.20
    assert c.fill_audit[0]["fx_bar_open_utc"] == (t_entry - timedelta(hours=1)).isoformat()


# F. Missing at the decision open, present at the actual entry open: accepted, not FX_MISSING.
def test_F_entry_fx_missing_at_decision_open_but_present_at_entry_open_is_accepted():
    t_entry = _h(2026, 1, 5, 1)
    t_dec = t_entry - timedelta(hours=1)   # its only candle closes at t_entry, after t_dec
    fx = _real_fx([t_entry - timedelta(hours=1)], [1.10])
    with pytest.raises(fxc.FxMissing):
        fx.lookup(t_dec)                   # decision open: no candle closed yet
    c = bp.converted_trade_r(_entry_only_trade(t_dec, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.10


# G. Stale classification is computed from the actual entry event.
def test_G_stale_classification_uses_actual_entry_event():
    t_entry = _h(2026, 1, 5, 1)
    t_dec = _h(2026, 1, 5, 0)              # decision open
    # Candle opens 21:00 on 4 Jan and closes 22:00. Age at the decision open (00:00 on 5 Jan) is
    # exactly 120 min, which is not > 120, so fresh. Age at the actual entry open (01:00) is 180 min: stale.
    fx = _real_fx([_h(2026, 1, 4, 21)], [1.10])
    dec_rate = fx.lookup(t_dec)
    entry_rate = fx.lookup(t_entry)
    assert dec_rate.stale is False
    assert entry_rate.stale is True and entry_rate.age_minutes > 120
    c = bp.converted_trade_r(_entry_only_trade(t_dec, t_entry), _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    assert c.fill_audit[0]["fx_stale"] is True          # flagged from the entry event


# H. Strategy, Arm A and Arm B each use their own actual entry open (random arms constructed at
#    runtime through _random_baseline_cells_corrected). The strategy comparison population uses
#    the same converted_trade_r path (see test_strategy_and_random_currency_consistency); its
#    construction in the walk-forward loop is not exercised end-to-end here.
def test_H_random_arms_construct_trades_with_actual_entry_open(monkeypatch):
    df = _frame(start=_VAL_START)
    recs = [_rec(df, 0), _rec(df, 2)]
    captured = []
    base = _constant_sim()

    def capture(t, df_, idx):
        captured.append(t)
        return base(t, df_, idx)

    _run_corrected(monkeypatch, df, recs, capture,
                   acct=_acct_eur(_ScriptedFx(lambda ts: _Rate(1.10))), pair=_EUR_PAIR)
    assert captured, "no random trades were constructed"
    for t in captured:
        i = t.candle_idx
        assert t.fill_time == df["datetime"].iloc[i + 1].to_pydatetime()   # actual entry open
        assert t.entry_time == df["datetime"].iloc[i].to_pydatetime()      # decision open label
        assert t.fill_time != t.entry_time


# I. Corrected entry cost, original USD stop risk and net R reconcile with the correct entry rate.
def test_I_entry_cost_risk_and_net_r_reconcile_with_actual_entry_rate():
    t_dec = _h(2026, 1, 5, 0)
    t_entry = _h(2026, 1, 5, 1)             # entry FX 1.10 here; decision-open FX would be 1.50
    t_tp2 = _h(2026, 1, 5, 6)
    t_tp3 = _h(2026, 1, 5, 8)
    rates = {t_entry: 1.10, T_TP1: 1.12, t_tp2: 1.14, t_tp3: 1.16}
    series = _ScriptedFx(lambda ts: _Rate(rates[ts]) if ts in rates else _Rate(1.50))
    fills = [_fill("TP1", T_TP1, 0.50, 2.5), _fill("TP2", t_tp2, 0.30, 5.0),
             _fill("TP3", t_tp3, 0.20, 7.5)]
    t = _trade(t_dec, fills, risk=7.5, entry_cost=0.395, exit_cost=0.395, fill_time=t_entry)
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert c.status == bp.CONVERTED_R_OK
    assert c.entry_rate == 1.10
    assert c.risk_usd_per_unit == pytest.approx(8.25, abs=1e-12)
    assert c.entry_cost_usd_per_unit == pytest.approx(0.4345, abs=1e-12)
    assert c.gross_usd_per_unit == pytest.approx(4.85, abs=1e-12)
    assert c.exit_cost_usd_per_unit == pytest.approx(0.44793, abs=1e-12)
    assert c.r == pytest.approx(0.4809175757575758, rel=1e-12)


# J. Legacy mode keeps its numerics: the corrected entry-FX path is refused in legacy mode, so
#    it cannot change legacy results. Legacy numerics are also pinned by test_legacy_numerics_preserved.
def test_J_corrected_entry_path_refused_in_legacy_mode():
    t_entry = _h(2026, 1, 5, 1)
    t = _entry_only_trade(t_entry - timedelta(hours=1), t_entry)
    legacy = bp.StrategyAccounting(mode=bp.ACCOUNTING_LEGACY, fx=None)
    with pytest.raises(ValueError):
        bp.converted_trade_r(t, _EUR_PAIR, legacy)


# ── Strategy walk-forward timestamp path (runtime, synthetic fixture, no historical data) ──
# Drives the real _run_walkforward loop in strategy_mode "tb_confirmed" with a precomputed
# breakout series (one BUY bar), a stub calendar-only system object and a stub simulator that
# records the Trade objects the loop constructs. Then the real converted_trade_r runs on them.

def _ohlc_frame(n, start):
    times = _sydney_open_times(n, start)
    dts = pd.to_datetime(times, utc=True)
    op = 3000.0 + np.arange(n) * 0.1          # distinct open per bar: entry open != decision open
    return pd.DataFrame({"datetime": dts, "open": op, "high": op + 1.0,
                         "low": op - 1.0, "close": op + 0.05})


def _h1_fx_for(df, pad_hours=6):
    """Synthetic H1 EURUSD candles: one per hour across the frame, rate rises 0.0001 per hour."""
    start = df["datetime"].iloc[0].to_pydatetime() - timedelta(hours=pad_hours)
    end = df["datetime"].iloc[-1].to_pydatetime() + timedelta(hours=pad_hours)
    opens, rates = [], []
    t = start
    k = 0
    while t <= end:
        opens.append(t)
        rates.append(1.10 + 0.0001 * k)
        t += timedelta(hours=1)
        k += 1
    return fxc.EurUsdH1Series(opens, rates, "synthetic"), dict(zip(opens, rates))


def test_strategy_walkforward_entry_timestamp_and_converted_r(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import ml_engine.trend_breakout as tb_mod

    df = _ohlc_frame(1800, _dt(2025, 2, 1, tzinfo=UTC))
    sig_idx = 400                              # well after WARMUP_CANDLES, within the frame
    signals = pd.Series(["NEUTRAL"] * len(df))
    signals.iloc[sig_idx] = "BUY"
    monkeypatch.setattr(tb_mod, "trend_breakout_series", lambda *a, **k: signals)

    # Stub system: only calendar attributes are read on the tb_confirmed path (MTF/generate_signal
    # is not reached when the breakout series supplies the signal).
    system = SimpleNamespace(calendar_mode="disabled", calendar_skipped=0,
                             CALENDAR_STATUS_DISABLED="DISABLED")
    captured = []

    def stub_sim(t, df_, idx, atr_series, exit_tf=None):
        captured.append(t)
        ts = df_["datetime"].iloc[idx + 1].to_pydatetime()
        t.initial_risk_per_unit = abs(t.entry_price - t.sl_price)   # original stop distance
        t.fills = [_fill("TIMEOUT", ts, 1.0, 4.85, candle_index=t.candle_idx)]
        t.exit_time = ts
        bp._set_exit_close(t, ts, exit_tf or bp.TF_4H)   # same exit-bar close the real simulator records
        return t

    monkeypatch.setattr(bp, "_simulate_trade", stub_sim)
    tfs = {bp.TF_4H: df, bp.TF_1H: None, bp.TF_DAILY: None, bp.TF_WEEKLY: None}
    cfg = {"spread": 0.0, "commission": 0.0, "slippage": 0.0, "decimals": 2, "atr_sl": 0.97,
           "atr_tp1": 0.33, "atr_tp2": 0.67, "atr_tp3": 1.0, "pip_value": 0.1}
    asyncio.run(bp._run_walkforward(_PAIR, cfg, tfs, system, corr_dfs=None,
                                    strategy_mode="tb_union", confidence_threshold=70.0,
                                    accounting=None))

    mine = [t for t in captured if t.candle_idx == sig_idx and t.signal_source == "strategy"]
    assert mine, "no strategy trade constructed at the breakout bar"
    t = mine[0]
    dec_open = df["datetime"].iloc[sig_idx].to_pydatetime()
    entry_open = df["datetime"].iloc[sig_idx + 1].to_pydatetime()
    assert t.signal_source == "strategy"
    assert t.entry_time == dec_open                          # decision candle open label
    assert t.fill_time == entry_open                         # actual entry opening timestamp
    assert t.fill_time != t.entry_time
    assert t.entry_price == float(df["open"].iloc[sig_idx + 1])   # price from the entry candle
    assert t.decision_time == dec_open + timedelta(hours=4)  # decision scheduled close, unchanged

    fx, rate_by_open = _h1_fx_for(df)
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(fx))
    assert c.status == bp.CONVERTED_R_OK
    # Latest fully closed H1 candle at the entry open is the one opening at entry-1h (closes at entry).
    expected_open = entry_open - timedelta(hours=1)
    assert c.entry_rate == pytest.approx(rate_by_open[expected_open], rel=1e-12)
    assert c.entry_event_utc == entry_open
    assert c.fill_audit[0]["fx_bar_close_utc"] == entry_open.isoformat()
    assert c.fill_audit[0]["fx_bar_open_utc"] == expected_open.isoformat()
    # Decision-open lookup would have used a different candle (different rate): the fix matters.
    dec_rate = rate_by_open[dec_open - timedelta(hours=1)]
    assert dec_rate != pytest.approx(c.entry_rate, rel=1e-9)
    # Entry cost and original USD stop risk use the entry rate.
    assert c.entry_cost_usd_per_unit == pytest.approx(t.entry_cost_per_unit * c.entry_rate, rel=1e-12)
    assert c.risk_usd_per_unit == pytest.approx(t.initial_risk_per_unit * c.entry_rate, rel=1e-12)



# ── Stage 4E audit storage (R10/R11): identity, fatal evidence, once-per-period, IDs ──────────

def _audit_records(sink):
    """Publish all streams and read back every record, keyed by stream name."""
    import fx_audit_writer as w
    out = sink.close_all()
    return {name: list(w.iter_records(os.path.join(sink.directory, info["path"])))
            for name, info in out.items()}


def test_xauusd_identity_audit_record_has_null_eurusd_source_and_no_provider(monkeypatch, tmp_path):
    import fx_audit_writer as w
    df = _frame(start=_VAL_START)
    sink = w.AuditSink(str(tmp_path))
    _run_corrected(monkeypatch, df, [_rec(df, 0)], _constant_sim(), acct=_acct_usd(fx=_forbidden_fx()),
                   pair=_PAIR, audit=sink)
    arm_a = [r for n, rs in _audit_records(sink).items() if "__A__" in n for r in rs]
    exits = [r for r in arm_a if r["event_type"] == "exit"]
    assert exits, "expected exit evidence for the XAUUSD arm A trade"
    for r in arm_a:
        assert r["conversion_status"] == "IDENTITY"
        assert r["fx_rate"] == 1.0
        assert r["fx_base_currency"] == "USD" and r["fx_quote_currency"] == "USD"
        for k in ("fx_symbol", "fx_bar_open_utc", "fx_bar_close_utc", "fx_source_sha256", "fx_age_minutes"):
            assert r[k] is None, k


def test_fatal_exit_writes_failed_fx_fatal_record_and_reraises(monkeypatch, tmp_path):
    import fx_audit_writer as w
    df = _frame(start=_VAL_START)
    calls = {"n": 0}

    def lookup(ts):
        # First lookup (entry) succeeds; every later lookup (partial/final exit) is fatal.
        calls["n"] += 1
        if calls["n"] == 1:
            return _Rate(1.10)
        raise fxc.FxInvalid(fxc.FX_INVALID, "synthetic exit invalid")

    def sim(t, df_, idx):
        ts = df_["datetime"].iloc[t.candle_idx + 1].to_pydatetime()
        t.fills = [_fill("TIMEOUT", ts, 1.0, 4.85, candle_index=t.candle_idx)]
        t.initial_risk_per_unit = 8.25
        t.exit_time = ts
        t.entry_cost_per_unit = 0.0
        t.exit_cost_per_unit = 0.0
        t.r_net = 1.0
        return t

    sink = w.AuditSink(str(tmp_path))
    with pytest.raises(fxc.FxError):
        _run_corrected(monkeypatch, df, [_rec(df, 0)], sim, acct=_acct_usd(fx=_ScriptedFx(lookup)),
                       pair=_EUR_PAIR, audit=sink)
    fatal = [r for rs in _audit_records(sink).values() for r in rs
             if r.get("conversion_status") == "FAILED_FX_FATAL"]
    assert fatal, "fatal exit evidence must be written before the exception propagates"
    for r in fatal:
        assert r["fx_rate"] is None and r["fx_bar_open_utc"] is None
        assert r["failure_code"]


def test_strategy_audit_written_once_per_period(monkeypatch, tmp_path):
    import fx_audit_writer as w
    df = _frame(start=_VAL_START)
    strat_trade = _trade(T_ENTRY, [_fill("TIMEOUT", T_FINAL, 1.0, 4.85)], candle_idx=5)
    strat = {"train": [], "validation": [strat_trade], "oos": []}
    sink = w.AuditSink(str(tmp_path))
    _run_corrected(monkeypatch, df, [_rec(df, 0), _rec(df, 2)], _constant_sim(), strat=strat,
                   acct=_acct_usd(), pair=_PAIR, audit=sink)
    streams = _audit_records(sink)
    strat_names = [n for n in streams if "__STRATEGY__" in n]
    assert strat_names == [n for n in strat_names if n.endswith("__validation")]
    assert len(strat_names) == 1, strat_names  # one strategy stream, not one per arm
    exits = [r for r in streams[strat_names[0]] if r["event_type"] == "exit"]
    assert len(exits) == 1, "strategy observation must be written once, not once per arm"
    assert exits[0]["master_seed"] == -1


def test_opportunity_shared_across_arms_observation_and_event_distinct(monkeypatch, tmp_path):
    import fx_audit_writer as w
    df = _frame(start=_VAL_START)
    sink = w.AuditSink(str(tmp_path))
    _run_corrected(monkeypatch, df, [_rec(df, 0)], _constant_sim(), acct=_acct_usd(), pair=_PAIR,
                   audit=sink)
    streams = _audit_records(sink)
    arm_a = [r for n, rs in streams.items() if "__A__" in n for r in rs]
    arm_b = [r for n, rs in streams.items() if "__B__" in n for r in rs]
    assert arm_a and arm_b
    # One opportunity (candle 0), shared by every Arm A and Arm B record.
    assert len({r["opportunity_id"] for r in arm_a + arm_b}) == 1
    # Each observation (seed) gets its own id, and it differs from the opportunity id.
    obs_ids = {r["observation_id"] for r in arm_a}
    assert len(obs_ids) == 200  # one observation per master seed
    assert obs_ids.isdisjoint({r["opportunity_id"] for r in arm_a})
    # Within one observation, the entry (fill_sequence 0) and exit event ids are distinct.
    by_obs = {}
    for r in arm_a:
        by_obs.setdefault(r["observation_id"], []).append(r["event_id"])
    assert all(len(ev) == len(set(ev)) for ev in by_obs.values())
    assert all(len(ev) == 2 for ev in by_obs.values())


def test_audit_failure_status_keeps_failure_classes_distinct():
    # R14 D2: each exception raised inside the audit window maps to its own failure status.
    assert bp._audit_failure_status(bp._fxaw.AuditVerifyError("x")) == bp._fxaw.STATUS_FAILED_AUDIT_VERIFY
    assert bp._audit_failure_status(bp._fxaw.AuditWriteError("x")) == bp._fxaw.STATUS_FAILED_AUDIT_WRITE
    assert bp._audit_failure_status(fxc.FxError("FX_RATE_INVALID", "x")) == bp._fxaw.STATUS_FAILED_FX_FATAL
    assert bp._audit_failure_status(KeyboardInterrupt()) == bp._fxaw.STATUS_INTERRUPTED
    assert bp._audit_failure_status(RuntimeError("x")) == bp._fxaw.STATUS_FAILED_RUN
    statuses = {bp._audit_failure_status(e) for e in (
        bp._fxaw.AuditVerifyError("x"), bp._fxaw.AuditWriteError("x"), fxc.FxError("FX_RATE_INVALID", "x"))}
    assert len(statuses) == 3


# ── R15 item 3: post-publication verification failure must never leave a COMPLETE, successful run ──

def _one_record_sink(tmp_path):
    import fx_audit_writer as w
    sink = w.AuditSink(str(tmp_path))
    sink.emit("STRATEGY__1H__train", {"schema_version": 1, "master_seed": -1, "candle_index": 0,
                                      "dir_rank": 0, "fill_sequence": 0, "status": "IDENTITY"})
    return sink


def test_post_publication_verify_failure_demotes_manifest_and_publishes_no_success(monkeypatch, tmp_path):
    import fx_audit_writer as w
    sink = _one_record_sink(tmp_path)

    def _verify_fails(run_dir):
        raise w.AuditVerifyError("synthetic post-publication mismatch")
    monkeypatch.setattr(bp._fxaw, "verify_run", _verify_fails)

    with pytest.raises(w.AuditVerifyError, match="synthetic post-publication mismatch"):
        bp._publish_audit_run(sink, str(tmp_path))

    final = json.load(open(os.path.join(str(tmp_path), w.MANIFEST_NAME)))
    assert final["status"] == w.STATUS_FAILED_AUDIT_VERIFY      # never left COMPLETE
    assert final["artifacts"] == []
    rejected = json.load(open(os.path.join(str(tmp_path), w.MANIFEST_REJECTED_NAME)))
    assert rejected["status"] == w.STATUS_COMPLETE              # diagnostics preserved
    assert len(rejected["artifacts"]) == 1
    # the caller classifies it as a verification failure, not as fatal FX or a write error
    exc = w.AuditVerifyError("synthetic post-publication mismatch")
    assert bp._audit_failure_status(exc) == w.STATUS_FAILED_AUDIT_VERIFY


def test_quarantine_failure_is_reported_on_the_exception(monkeypatch, tmp_path):
    import fx_audit_writer as w
    sink = _one_record_sink(tmp_path)

    def _verify_fails(run_dir):
        raise w.AuditVerifyError("synthetic mismatch")

    def _quarantine_fails(run_dir, reason):
        raise w.AuditWriteError("synthetic rename failure")
    monkeypatch.setattr(bp._fxaw, "verify_run", _verify_fails)
    monkeypatch.setattr(bp._fxaw, "quarantine_complete_manifest", _quarantine_fails)

    with pytest.raises(w.AuditVerifyError) as info:
        bp._publish_audit_run(sink, str(tmp_path))
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "COMPLETE manifest may remain" in notes
    assert "synthetic rename failure" in notes


def test_xaueur_three_fill_reference_reconstructed_from_persisted_gzip_records(tmp_path):
    """R15 item 4: run converted_trade_r, persist via the writer, read the gzip JSONL back from
    disk and rebuild the per-unit R from those records alone (not from the returned fill_audit)."""
    import fx_audit_writer as w
    t_tp2 = _dt(2026, 1, 5, 6, 0, tzinfo=UTC)
    t_tp3 = _dt(2026, 1, 5, 8, 0, tzinfo=UTC)
    rates = {T_ENTRY: 1.10, T_TP1: 1.12, t_tp2: 1.14, t_tp3: 1.16}
    series = _ScriptedFx(lambda ts: _Rate(rates[ts]))
    fills = [_fill("TP1", T_TP1, 0.50, 2.5), _fill("TP2", t_tp2, 0.30, 5.0),
             _fill("TP3", t_tp3, 0.20, 7.5)]
    t = _trade(T_ENTRY, fills, risk=7.5, sl=1992.5, entry=2000.0, entry_cost=0.395, exit_cost=0.395)
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    assert c.status == bp.CONVERTED_R_OK

    sink = w.AuditSink(str(tmp_path))
    bp._emit_trade_audit(sink, t, c, pair=_EUR_PAIR, primary_tf=_TF, arm="A",
                         period="train", seed=0)
    out = sink.close_all()
    (name, info), = out.items()
    path = os.path.join(str(tmp_path), info["path"])
    assert path.endswith(".jsonl.gz")
    persisted = list(w.iter_records(path))
    assert len(persisted) == 4
    entry = [r for r in persisted if r["event_type"] == "entry"]
    exits = sorted((r for r in persisted if r["event_type"] == "exit"),
                   key=lambda r: r["fill_sequence"])
    assert len(entry) == 1 and [r["fill_sequence"] for r in exits] == [1, 2, 3]
    assert entry[0]["fill_sequence"] == 0
    # Persisted prices must equal the Trade entry and each fill record, in emission order.
    assert entry[0]["execution_price"] == t.entry_price == 2000.0
    assert [r["execution_price"] for r in exits] == [f["price"] for f in t.fills] == [2004.0, 2008.0, 2012.0]

    # Independent reconstruction from persisted fields only (per original unit).
    e_rate = entry[0]["fx_rate"]
    risk_usd = entry[0]["initial_risk_per_unit"] * e_rate
    gross_usd = sum(r["closed_fraction"] * r["gross_per_unit"] * r["fx_rate"] for r in exits)
    exit_usd = sum(r["closed_fraction"] * r["exit_cost_per_unit"] * r["fx_rate"] for r in exits)
    entry_usd = entry[0]["entry_cost_per_unit"] * e_rate
    r_value = (gross_usd - entry_usd - exit_usd) / risk_usd

    assert [r["fx_rate"] for r in exits] == pytest.approx([1.12, 1.14, 1.16])
    assert e_rate == pytest.approx(1.10)
    assert [r["closed_fraction"] * r["gross_per_unit"] * r["fx_rate"] for r in exits] == \
        pytest.approx([1.40, 1.71, 1.74])
    assert gross_usd == pytest.approx(4.85)
    assert entry_usd == pytest.approx(0.4345)
    assert [r["closed_fraction"] * r["exit_cost_per_unit"] * r["fx_rate"] for r in exits] == \
        pytest.approx([0.22120, 0.13509, 0.09164])
    assert exit_usd == pytest.approx(0.44793)
    assert risk_usd == pytest.approx(8.25)
    assert gross_usd - entry_usd - exit_usd == pytest.approx(3.96757)
    assert r_value == pytest.approx(0.4809175757575758, rel=1e-12)
    # The rebuilt value agrees with the implementation's returned R.
    assert r_value == pytest.approx(c.r, rel=1e-12)


def test_fatal_exit_after_valid_entry_and_tp1_reconciles_persisted_counters(tmp_path):
    """R15 item 5: entry OK, TP1 OK, TP2 lookup fatal. The persisted records keep the successful
    entry and TP1 conversions, add one FAILED_FX_FATAL exit, and the counters reconcile from disk."""
    import fx_audit_writer as w
    t_tp2 = _dt(2026, 1, 5, 6, 0, tzinfo=UTC)

    def lookup(ts):
        if ts == t_tp2:
            raise fxc.FxError("FX_RATE_INVALID", "synthetic fatal failure on TP2")
        return _Rate(1.10 if ts == T_ENTRY else 1.12)

    fills = [_fill("TP1", T_TP1, 0.50, 2.5), _fill("TP2", t_tp2, 0.30, 5.0),
             _fill("TP3", _dt(2026, 1, 5, 8, 0, tzinfo=UTC), 0.20, 7.5)]
    t = _trade(T_ENTRY, fills, risk=7.5, entry_cost=0.395, exit_cost=0.395)
    with pytest.raises(fxc.FxError) as info:
        bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(_ScriptedFx(lookup)))
    evidence = info.value.audit_evidence
    assert [e["event_type"] for e in evidence] == ["entry", "exit", "exit"]
    assert [e["conversion_status"] for e in evidence] == ["OK", "OK", "FAILED_FX_FATAL"]

    sink = w.AuditSink(str(tmp_path))
    bp._emit_trade_audit(sink, t, None, pair=_EUR_PAIR, primary_tf=_TF, arm="A",
                         period="train", seed=0, entries=evidence)
    out = sink.close_all()
    (name, info_a), = out.items()
    path = os.path.join(str(tmp_path), info_a["path"])
    persisted = list(w.iter_records(path))
    assert [(r["event_type"], r["conversion_status"]) for r in persisted] == \
        [("entry", "OK"), ("exit", "OK"), ("exit", "FAILED_FX_FATAL")]
    assert [r["fill_sequence"] for r in persisted] == [0, 1, 2]

    totals = w.counters_from_file(path)["totals"]
    assert totals["entry_records"] == 1
    assert totals["exit_records"] == 2
    assert totals["eurusd_ok"] == 2          # entry and TP1 conversions preceding the fatal exit
    assert totals["fatal_exit"] == 1
    assert totals["invalid_entry"] == 0
    assert totals["failed"] == 1
    assert totals["lookups"] == 3
    assert totals["attempts"] == 3
    summary = w.observation_summary(totals)
    assert summary["attempted_observations"] == 1
    assert summary["fatal_exit_observations"] == 1
    assert summary["completed_valid_observations"] == 0


# ── R16 item 1: audit references in the real result-document path ─────────────

def _corrected_run(tmp_path):
    """Publish a real corrected audit run (one XAUEUR entry and three exits) and return its reference."""
    import fx_audit_writer as w
    t_tp2 = _dt(2026, 1, 5, 6, 0, tzinfo=UTC)
    t_tp3 = _dt(2026, 1, 5, 8, 0, tzinfo=UTC)
    rates = {T_ENTRY: 1.10, T_TP1: 1.12, t_tp2: 1.14, t_tp3: 1.16}
    series = _ScriptedFx(lambda ts: _Rate(rates[ts]))
    fills = [_fill("TP1", T_TP1, 0.50, 2.5), _fill("TP2", t_tp2, 0.30, 5.0),
             _fill("TP3", t_tp3, 0.20, 7.5)]
    t = _trade(T_ENTRY, fills, risk=7.5, sl=1992.5, entry=2000.0, entry_cost=0.395, exit_cost=0.395)
    c = bp.converted_trade_r(t, _EUR_PAIR, _acct_eur(series))
    run_dir = str(tmp_path / "run")
    os.makedirs(run_dir)
    sink = w.AuditSink(run_dir)
    bp._emit_trade_audit(sink, t, c, pair=_EUR_PAIR, primary_tf=_TF, arm="A", period="train", seed=0)
    ref = bp._publish_audit_run(sink, run_dir)
    return run_dir, ref


def _pair_result(ref, mode):
    return bp.PairResult(pair=_EUR_PAIR, data_source="synthetic", candles_4h=0, split_idx=0,
                         accounting_mode=mode, audit_ref=ref)


_TOP_KEYS = {"config", "pairs", "script", "timestamp", "version"}


def test_corrected_result_document_carries_verified_audit_references(tmp_path):
    run_dir, ref = _corrected_run(tmp_path)
    doc = bp.build_result_document([_pair_result(ref, bp.ACCOUNTING_USD_CORRECTED)])
    assert set(doc) == _TOP_KEYS
    audit = doc["pairs"][0]["audit"]
    assert audit["schema_version"] == 1 and audit["verification_status"] == "VERIFIED"
    assert audit["manifest_path"] == "manifest.json"
    manifest_bytes = open(os.path.join(run_dir, "manifest.json"), "rb").read()
    import hashlib
    assert audit["manifest_sha256"] == hashlib.sha256(manifest_bytes).hexdigest()
    assert audit["total_records"] == 4
    (art,) = audit["artifacts"]
    assert (art["instrument"], art["timeframe"], art["arm"], art["period"]) == (_EUR_PAIR, _TF, "A", "train")
    assert os.path.isfile(os.path.join(run_dir, art["path"]))
    assert art["record_count"] == 4 and len(art["sha256"]) == 64
    # Compact: no detailed conversion records are embedded.
    assert "fill_audit" not in json.dumps(doc) and "event_id" not in json.dumps(doc)


def test_legacy_result_document_has_no_audit_key_and_same_top_level(tmp_path):
    doc = bp.build_result_document([_pair_result(None, bp.ACCOUNTING_LEGACY)])
    assert set(doc) == _TOP_KEYS
    assert "audit" not in doc["pairs"][0]


def test_corrected_document_without_reference_is_refused(tmp_path):
    with pytest.raises(bp.AuditReferenceError, match="no verified audit reference"):
        bp.build_result_document([_pair_result(None, bp.ACCOUNTING_USD_CORRECTED)])


def test_corrected_document_with_inconsistent_reference_is_refused(tmp_path):
    _, ref = _corrected_run(tmp_path)
    bad = json.loads(json.dumps(ref))
    bad["total_records"] = ref["total_records"] + 1
    with pytest.raises(bp.AuditReferenceError, match="does not reconcile"):
        bp.build_result_document([_pair_result(bad, bp.ACCOUNTING_USD_CORRECTED)])
    unverified = json.loads(json.dumps(ref))
    unverified["verification_status"] = "FAILED"
    with pytest.raises(bp.AuditReferenceError, match="not verified"):
        bp.build_result_document([_pair_result(unverified, bp.ACCOUNTING_USD_CORRECTED)])


class _InsertSpy:
    def __init__(self):
        self.inserted = []

    def insert_one(self, doc):
        self.inserted.append(doc)
        return types.SimpleNamespace(inserted_id="id")


def test_save_path_inserts_nothing_when_corrected_reference_is_missing(monkeypatch):
    spy = _InsertSpy()

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __getitem__(self, name):
            return {"backtest_production_signal": spy}

        def close(self):
            pass
    monkeypatch.setattr(bp, "_PYMONGO_AVAILABLE", True, raising=False)
    monkeypatch.setattr(bp, "MongoClient", _Client, raising=False)
    monkeypatch.setenv("MONGO_URL", "mongodb://stub")
    result = bp.save_results_to_mongodb([_pair_result(None, bp.ACCOUNTING_USD_CORRECTED)])
    assert result is None and spy.inserted == []


def test_save_path_inserts_one_document_for_a_verified_corrected_run(monkeypatch, tmp_path):
    _, ref = _corrected_run(tmp_path)
    spy = _InsertSpy()

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __getitem__(self, name):
            return {"backtest_production_signal": spy}

        def close(self):
            pass
    monkeypatch.setattr(bp, "_PYMONGO_AVAILABLE", True, raising=False)
    monkeypatch.setattr(bp, "MongoClient", _Client, raising=False)
    monkeypatch.setenv("MONGO_URL", "mongodb://stub")
    assert bp.save_results_to_mongodb([_pair_result(ref, bp.ACCOUNTING_USD_CORRECTED)]) == "id"
    (doc,) = spy.inserted
    assert set(doc) == _TOP_KEYS and "audit" in doc["pairs"][0]


def test_quarantine_failure_after_verify_failure_fails_closed(monkeypatch, tmp_path):
    """R16 item 4: post-publication verify fails and then quarantine also fails. The failure propagates,
    no audit reference is returned (so no result document can be built), the diagnostic says quarantine
    failed, and the leftover COMPLETE manifest is the only file on disk, which is not acceptance evidence."""
    import fx_audit_writer as w
    sink = _one_record_sink(tmp_path)
    builds = []

    def _verify_fails(run_dir):
        raise w.AuditVerifyError("synthetic mismatch after publication")

    def _quarantine_fails(run_dir, reason):
        raise w.AuditWriteError("synthetic quarantine rename failure")
    monkeypatch.setattr(bp._fxaw, "verify_run", _verify_fails)
    monkeypatch.setattr(bp._fxaw, "quarantine_complete_manifest", _quarantine_fails)
    monkeypatch.setattr(bp, "build_result_document", lambda *a, **k: builds.append(1) or {})

    ref = None
    with pytest.raises(w.AuditVerifyError) as info:
        ref = bp._publish_audit_run(sink, str(tmp_path))
    notes = " ".join(getattr(info.value, "__notes__", []))
    assert "quarantine failed, COMPLETE manifest may remain" in notes
    assert "synthetic quarantine rename failure" in notes
    assert ref is None and builds == []
    # The leftover manifest is COMPLETE, and no rejected copy exists: only the runner's result.json
    # path can establish success, and that path requires a verified result, which never gets written here.
    left = json.load(open(os.path.join(str(tmp_path), w.MANIFEST_NAME)))
    assert left["status"] == w.STATUS_COMPLETE
    assert not os.path.exists(os.path.join(str(tmp_path), w.MANIFEST_REJECTED_NAME))


# ── R17: corrected index policy keeps strategy evidence, random comparison stays unavailable ──

def _index_random_call(acct, audit, strat):
    return bp._random_cells_for_run(
        accounting=acct, split_policy="index", records=[], pair=_EUR_PAIR, tf_token=_TF,
        primary_tf=bp.TF_4H, cfg=_COST, df_4h_full=None, atr_series=None, dt_index=None,
        cost_entry=0.0, cost_exit=0.0, strategy_trades=strat, audit=audit)


def _index_strategy_trades():
    t_tp2 = _dt(2026, 1, 5, 6, 0, tzinfo=UTC)
    t_tp3 = _dt(2026, 1, 5, 8, 0, tzinfo=UTC)
    rates = {T_ENTRY: 1.10, T_TP1: 1.12, t_tp2: 1.14, t_tp3: 1.16}
    fills = [_fill("TP1", T_TP1, 0.50, 2.5), _fill("TP2", t_tp2, 0.30, 5.0),
             _fill("TP3", t_tp3, 0.20, 7.5)]
    t = _trade(T_ENTRY, fills, risk=7.5, sl=1992.5, entry=2000.0, entry_cost=0.395, exit_cost=0.395)
    t.signal_source = "strategy"
    return {"train": [t], "validation": [], "oos": []}, _ScriptedFx(lambda ts: _Rate(rates[ts]))


def test_index_corrected_publishes_strategy_evidence_with_verified_refs(tmp_path, monkeypatch):
    def boom(**kw):
        raise AssertionError("random recorder must not run for split_policy=index")
    monkeypatch.setattr(bp, "_random_baseline_cells", boom)
    monkeypatch.setattr(bp, "_random_baseline_cells_corrected", boom)
    strat, fx = _index_strategy_trades()
    run_dir = str(tmp_path / "run")
    os.makedirs(run_dir)
    import fx_audit_writer as w
    sink = w.AuditSink(run_dir)
    out = _index_random_call(_acct_eur(fx), sink, strat)
    assert out == {"status": "unavailable", "reason": "split_policy=index"}
    ref = bp._publish_audit_run(sink, run_dir)
    arts = ref["artifacts"]
    assert arts and all(a["arm"] == "STRATEGY" for a in arts)      # no A or B streams
    assert {a["period"] for a in arts} == {"train"}
    assert ref["total_records"] == sum(a["record_count"] for a in arts) == 4
    assert ref["verification_status"] == "VERIFIED"
    pr = bp.PairResult(pair=_EUR_PAIR, data_source="synthetic", candles_4h=0, split_idx=0,
                       accounting_mode=bp.ACCOUNTING_USD_CORRECTED, audit_ref=ref)
    doc = bp.build_result_document([pr])
    assert set(doc) == _TOP_KEYS
    assert doc["pairs"][0]["audit"]["manifest_sha256"] == ref["manifest_sha256"]
    assert "fill_audit" not in json.dumps(doc)


def test_index_corrected_without_trades_fails_explicitly(tmp_path):
    import fx_audit_writer as w
    _, fx = _index_strategy_trades()
    run_dir = str(tmp_path / "run_empty")
    os.makedirs(run_dir)
    sink = w.AuditSink(run_dir)
    _index_random_call(_acct_eur(fx), sink, {"train": [], "validation": [], "oos": []})
    with pytest.raises(w.AuditVerifyError, match="no artifacts"):
        bp._publish_audit_run(sink, run_dir)
    assert not os.path.exists(os.path.join(run_dir, w.MANIFEST_NAME))


def test_index_corrected_requires_corrected_accounting(tmp_path):
    with pytest.raises(ValueError, match="requires corrected USD"):
        bp._index_strategy_evidence_corrected(
            pair=_PAIR, accounting=bp.StrategyAccounting(mode=bp.ACCOUNTING_LEGACY, fx=None),
            primary_tf=bp.TF_4H, strategy_trades={}, audit=None)


def test_index_legacy_has_no_sink_and_no_audit_key(tmp_path):
    out = _index_random_call(bp.StrategyAccounting(mode=bp.ACCOUNTING_LEGACY, fx=None), None,
                             {"train": [], "validation": [], "oos": []})
    assert out == {"status": "unavailable", "reason": "split_policy=index"}
    pr = bp.PairResult(pair=_PAIR, data_source="synthetic", candles_4h=0, split_idx=0,
                       accounting_mode=bp.ACCOUNTING_LEGACY, audit_ref=None)
    doc = bp.build_result_document([pr])
    assert set(doc) == _TOP_KEYS and "audit" not in doc["pairs"][0]
