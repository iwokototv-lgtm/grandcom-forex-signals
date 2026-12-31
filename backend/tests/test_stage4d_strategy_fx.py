"""
Stage 4D synthetic tests: strategy-level FX integration (synthetic FX only).

Covers the explicit StrategyAccounting configuration, the per-ledger keyword builder, the three
strategy ledgers on both split policies, the XAUUSD no-provider guarantee, legacy numerical
preservation, independent starting balances, empty validation ledgers and FX rejection
propagation. No historical data, no EURUSD import, no vendor access.
"""
from datetime import datetime, timedelta, timezone

import pytest

import backtest_validation as bv
import backtest_production_signal as bps
from fx_conversion import EurUsdH1Series, FX_MISSING


UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
N = 10
BAR_OPEN = [T0 + timedelta(hours=i) for i in range(N)]
BAR_CLOSE = [bps._exit_close_utc(d, bps.TF_1H) for d in BAR_OPEN]
CLOSES = [2000.0] * N
# FX series on the same hourly grid; rate constant 1.10 so conversions are easy to check.
FX_OPEN = [T0 + timedelta(hours=i) for i in range(N + 2)]
FX_RATES = [1.10] * (N + 2)
PWIN_DATE = {bv.PERIOD_TRAIN: (0, 4), bv.PERIOD_VALIDATION: (4, 4), bv.PERIOD_OOS: (4, N)}
PWIN_DATE_FULL = {bv.PERIOD_TRAIN: (0, 4), bv.PERIOD_VALIDATION: (4, 7), bv.PERIOD_OOS: (7, N)}


class RecordingFx(EurUsdH1Series):
    """Valid series whose every public method records a call. Used to prove XAUUSD never touches it."""
    calls = 0

    def __init__(self):
        super().__init__(FX_OPEN, FX_RATES, source_name="synthetic-stage4d-recording")
        for name in ("rate_at", "entry_rate", "exit_rate", "mark_rate", "lookup", "get_rate"):
            if hasattr(self, name):
                setattr(self, name, self._record(getattr(self, name)))

    def _record(self, fn):
        def wrapper(*a, **k):
            RecordingFx.calls += 1
            return fn(*a, **k)
        return wrapper


def _fx(start_hour=0):
    opens = [T0 + timedelta(hours=start_hour + i) for i in range(N + 2 - start_hour)]
    return EurUsdH1Series(opens, [1.10] * len(opens), source_name="synthetic-stage4d")


def _cand(cid, entry_index, exit_index, side="BUY", gross=4.0, fills=None):
    """Build a completed bps Trade. The ledger converts it via _to_candidates:
    candle_idx = entry_index - 1 (entry = open of candle_idx + 1), fill_time = entry open,
    exit_bar_close_utc = scheduled close of the exit bar."""
    t = bps.Trade(
        pair="XAUEUR", direction=side, entry_price=2000.0, entry_time=BAR_OPEN[entry_index],
        sl_price=1990.0, tp1_price=2004.0, tp2_price=2008.0, tp3_price=2012.0,
        atr_at_entry=5.0, cost_per_unit=0.4, candle_idx=entry_index - 1, confidence=80.0,
        signal_source="strategy", entry_cost_per_unit=0.2, exit_cost_per_unit=0.2,
        exit_index=exit_index,
    )
    t.fill_time = BAR_OPEN[entry_index]
    t.exit_bar_close_utc = BAR_CLOSE[exit_index]
    t.gross_pnl = gross
    # per_fill accounting requires fill records. Default: one full close at the exit bar
    # (closed 1.0, remaining 0.0) whose gross_per_unit equals the trade gross.
    t.fills = list(fills) if fills else [{
        "fill_type": "TIMEOUT", "candle_index": exit_index, "scheduled_close_utc": BAR_CLOSE[exit_index],
        "price": 2000.0 + gross, "closed_fraction": 1.0, "remaining_fraction": 0.0,
        "gross_per_unit": gross}]
    t.exit_price = 2000.0 + gross
    t.exit_time = BAR_CLOSE[exit_index]
    return t


def _sim(pair, accounting, trades_is=(), trades_val=(), trades_oos=(), pwin=PWIN_DATE, split="date",
         index_split_idx=4, n_4h=N):
    return bps._simulate_strategy_ledgers(
        pair=pair, split_policy=split, accounting=accounting,
        trades_is=list(trades_is), trades_val=list(trades_val), trades_oos=list(trades_oos),
        closes=CLOSES, bar_open_utc=BAR_OPEN, primary_tf=bps.TF_1H, pwin=pwin,
        index_split_idx=index_split_idx, n_4h=n_4h,
    )


# ── 1. Explicit configuration ───────────────────────────────────────────────

def test_default_accounting_is_legacy_and_has_no_fx():
    assert bps.STRATEGY_ACCOUNTING.mode == bps.ACCOUNTING_LEGACY
    assert bps.STRATEGY_ACCOUNTING.fx is None


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        bps.StrategyAccounting(mode="usd")


def test_non_series_fx_rejected():
    with pytest.raises(TypeError):
        bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx="not-a-series")


# ── 2. Per-ledger keyword builder ───────────────────────────────────────────

def test_legacy_builder_returns_no_extras_for_both_instruments():
    acct = bps.StrategyAccounting()
    assert bps._strategy_ledger_kwargs("XAUEUR", acct, BAR_OPEN, BAR_CLOSE, N) == {}
    assert bps._strategy_ledger_kwargs("XAUUSD", acct, BAR_OPEN, BAR_CLOSE, N) == {}


def test_corrected_xauusd_is_identity_with_no_provider():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED)
    kw = bps._strategy_ledger_kwargs("XAUUSD", acct, None, None, N)
    assert kw == {"account_currency": "USD", "fx": None, "partial_exit_accounting": "per_fill"}


def test_corrected_xaueur_without_provider_fails_before_simulation():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED)
    with pytest.raises(ValueError, match="provider"):
        bps._strategy_ledger_kwargs("XAUEUR", acct, BAR_OPEN, BAR_CLOSE, N)


def test_corrected_xaueur_missing_timestamps_fails():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    with pytest.raises(ValueError, match="timestamps"):
        bps._strategy_ledger_kwargs("XAUEUR", acct, None, BAR_CLOSE, N)
    with pytest.raises(ValueError, match="timestamps"):
        bps._strategy_ledger_kwargs("XAUEUR", acct, BAR_OPEN, None, N)


def test_corrected_xaueur_wrong_timestamp_length_fails():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    with pytest.raises(ValueError, match="cover all"):
        bps._strategy_ledger_kwargs("XAUEUR", acct, BAR_OPEN[:-1], BAR_CLOSE, N)


def test_corrected_xaueur_valid_config_selects_usd_per_fill_with_provider():
    fx = _fx()
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=fx)
    kw = bps._strategy_ledger_kwargs("XAUEUR", acct, BAR_OPEN, BAR_CLOSE, N)
    assert kw == {"account_currency": "USD", "fx": fx, "partial_exit_accounting": "per_fill"}


# ── 3. XAUUSD never accesses the provider; propagation through the ledger ──

def test_xauusd_corrected_never_calls_provider():
    RecordingFx.calls = 0
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=RecordingFx())
    pr = _sim("XAUUSD", acct, trades_oos=[_cand(1, 1, 3)], pwin=PWIN_DATE)["strategy_oos"]
    assert RecordingFx.calls == 0
    assert pr.account_currency == "USD"
    assert pr.partial_exit_accounting == "per_fill"


def test_xaueur_corrected_propagates_usd_and_per_fill_to_all_three_ledgers():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    out = _sim("XAUEUR", acct, trades_is=[_cand(1, 1, 2)], trades_oos=[_cand(2, 5, 6)],
               pwin=PWIN_DATE)
    for key in ("strategy_is", "strategy_val", "strategy_oos"):
        assert out[key].account_currency == "USD", key
        assert out[key].partial_exit_accounting == "per_fill", key


def test_each_ledger_keeps_independent_starting_balance():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    out = _sim("XAUEUR", acct, trades_is=[_cand(1, 1, 2)], trades_oos=[_cand(2, 5, 6)], pwin=PWIN_DATE)
    for key in ("strategy_is", "strategy_val", "strategy_oos"):
        assert out[key].start_balance == bps.ACCOUNT_BALANCE == 10_000.0, key


def test_empty_validation_ledger_reconciles_to_zero():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    out = _sim("XAUEUR", acct, trades_oos=[_cand(2, 5, 6)], pwin=PWIN_DATE)
    val = out["strategy_val"]
    assert len(val.accepted) == 0
    assert sum(val.rejections.values()) == 0


def test_index_policy_routes_three_ledgers_with_corrected_config():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    out = _sim("XAUEUR", acct, trades_oos=[_cand(2, 5, 6)], split="index", index_split_idx=4, n_4h=N)
    assert set(out) == {"strategy_is", "strategy_val", "strategy_oos"}
    assert out["strategy_oos"].account_currency == "USD"
    assert len(out["strategy_val"].accepted) == 0


# ── 4. Legacy default numerical preservation ───────────────────────────────

def test_legacy_ledger_matches_direct_legacy_simulation():
    trades = [_cand(1, 1, 3), _cand(2, 4, 6)]
    via_helper = _sim("XAUUSD", bps.StrategyAccounting(), trades_oos=trades, pwin=PWIN_DATE)["strategy_oos"]
    direct = bv.simulate_checked(
        bps._to_candidates(trades), CLOSES, 4, N, start_balance=bps.ACCOUNT_BALANCE, risk_pct=bps.RISK_PER_TRADE_PCT,
        max_concurrent=(bps.MAX_CONCURRENT_POSITIONS if bps.CAPS_ENABLED else None),
        max_exposure_pct=(bps.MAX_EXPOSURE_PCT if bps.CAPS_ENABLED else None),
        lot_spec=bps.LOT_SPECS["XAUUSD"], entry_open_utc=BAR_OPEN,
        scheduled_close_utc=BAR_CLOSE)
    assert via_helper.partial_exit_accounting == "legacy"
    assert via_helper.account_currency == "USD"
    assert [a.cid for a in via_helper.accepted] == [a.cid for a in direct.accepted]
    assert via_helper.final_balance == direct.final_balance


# ── 5. FX rejection propagation through the strategy ledger ────────────────

def test_entry_before_fx_coverage_rejects_as_fx_missing_in_strategy_ledger():
    # Entry open 01:00 (bar 1). The synthetic FX series starts at 03:00, so no candle closes
    # at or before the entry event: the candidate must be rejected as FX_MISSING, not simulated.
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx(start_hour=3))
    out = _sim("XAUEUR", acct, trades_oos=[_cand(9, 1, 3)], pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})
    oos = out["strategy_oos"]
    assert len(oos.accepted) == 0
    assert oos.rejections.get(FX_MISSING, 0) == 1


# ── Shared helpers for A–F ──────────────────────────────────────────────────

from fx_conversion import FxMissing, FxInvalid, FX_RATE_INVALID, FX_INVALID  # noqa: E402

HH = lambda h, m=0: T0 + timedelta(hours=h, minutes=m)  # noqa: E731


def _gap_fx():
    # Covers 00:00 (close 01:00, rate 1.10) then a gap until 06:00 (rate 1.20 from 06:00 on).
    opens = [HH(0), HH(6), HH(7), HH(8), HH(9), HH(10), HH(11)]
    rates = [1.10, 1.20, 1.20, 1.20, 1.20, 1.20, 1.20]
    return EurUsdH1Series(opens, rates, source_name="synthetic-stage4d-gap")


class FailingFx(EurUsdH1Series):
    """Valid series that raises a chosen error on the lookup at one event time, and records calls."""

    def __init__(self, opens, rates, fail_at, exc):
        super().__init__(opens, rates, source_name="synthetic-stage4d-failing")
        self.fail_at = fail_at
        self.exc = exc
        self.calls = []

    def lookup(self, event_utc):
        self.calls.append(event_utc)
        if event_utc == self.fail_at:
            raise self.exc
        return super().lookup(event_utc)


def _fx_std():
    return EurUsdH1Series(FX_OPEN, FX_RATES, source_name="synthetic-stage4d")


# ── A. Stale FX audit propagation ───────────────────────────────────────────

def test_A_stale_entry_and_fill_conversions_flagged_with_exact_counts():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_gap_fx())
    fills = [
        {"fill_type": "TP1", "candle_index": 5, "scheduled_close_utc": BAR_CLOSE[5], "price": 2002.5,
         "closed_fraction": 0.5, "remaining_fraction": 0.5, "gross_per_unit": 2.5},
        {"fill_type": "TIMEOUT", "candle_index": 6, "scheduled_close_utc": BAR_CLOSE[6], "price": 2004.0,
         "closed_fraction": 0.5, "remaining_fraction": 0.0, "gross_per_unit": 4.0},
    ]
    # Entry open 04:00 (entry_index 4): latest closed candle is open 00:00, closed 01:00, age 180 min.
    t = _cand(1, 4, 6, gross=3.25, fills=fills)
    out = _sim("XAUEUR", acct, trades_oos=[t], pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})
    pr = out["strategy_oos"]
    assert len(pr.accepted) == 1, "stale FX must retain the trade, not reject it"
    stale_rows = [r for r in pr.fx_audit if r["fx_stale"]]
    assert pr.fx_stale_conversions == len(stale_rows) >= 2
    entry_row = [r for r in pr.fx_audit if r["stage"] == "entry"][0]
    assert entry_row["fx_stale"] is True and entry_row["fx_rate"] == 1.10
    assert entry_row["fx_age_minutes"] == pytest.approx(180.0)
    assert entry_row["fx_bar_close_utc"] == HH(1).isoformat()
    tp1_row = [r for r in pr.fx_audit if r["stage"] == "fill" and r["fill_type"] == "TP1"][0]
    assert tp1_row["fx_stale"] is True and tp1_row["fx_age_minutes"] == pytest.approx(300.0)  # event 06:00 - bar close 01:00
    timeout_row = [r for r in pr.fx_audit if r["stage"] == "fill" and r["fill_type"] == "TIMEOUT"][0]
    assert timeout_row["fx_stale"] is False and timeout_row["fx_rate"] == 1.20
    for r in stale_rows:
        assert r["fx_age_minutes"] > 120.0
        assert r["fx_in_trading_window"] is True


def test_A_fresh_entry_is_not_flagged():
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_gap_fx())
    out = _sim("XAUEUR", acct, trades_oos=[_cand(1, 1, 3)], pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})
    entry_row = [r for r in out["strategy_oos"].fx_audit if r["stage"] == "entry"][0]
    assert entry_row["fx_stale"] is False and entry_row["fx_age_minutes"] == pytest.approx(0.0)


# ── B. Fatal FX failure propagation (stub-injected; real series cannot fail later) ──

_FATAL_CASES = [
    ("partial_fill_missing", HH(4), lambda: FxMissing("synthetic partial"), FxMissing),
    ("partial_fill_invalid", HH(4), lambda: FxInvalid(FX_RATE_INVALID, "synthetic partial"), FxInvalid),
    ("final_fill_missing", HH(5), lambda: FxMissing("synthetic final"), FxMissing),
    ("final_fill_invalid", HH(5), lambda: FxInvalid(FX_RATE_INVALID, "synthetic final"), FxInvalid),
    ("mark_missing", HH(2), lambda: FxMissing("synthetic mark"), FxMissing),
    ("mark_invalid", HH(2), lambda: FxInvalid(FX_RATE_INVALID, "synthetic mark"), FxInvalid),
]


def _probe_fills():
    return [
        {"fill_type": "TP1", "candle_index": 3, "scheduled_close_utc": BAR_CLOSE[3], "price": 2002.5,
         "closed_fraction": 0.5, "remaining_fraction": 0.5, "gross_per_unit": 2.5},
        {"fill_type": "TIMEOUT", "candle_index": 4, "scheduled_close_utc": BAR_CLOSE[4], "price": 2004.0,
         "closed_fraction": 0.5, "remaining_fraction": 0.0, "gross_per_unit": 4.0},
    ]


@pytest.mark.parametrize("name,when,make_exc,exc_type", _FATAL_CASES, ids=[c[0] for c in _FATAL_CASES])
def test_B_fatal_fx_failure_propagates_and_no_ledger_is_returned(name, when, make_exc, exc_type):
    fx = FailingFx(FX_OPEN, FX_RATES, fail_at=when, exc=make_exc())
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=fx)
    with pytest.raises(exc_type):
        _sim("XAUEUR", acct, trades_oos=[_cand(1, 1, 4, gross=3.25, fills=_probe_fills())],
             pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})
    # The failing lookup must be the last one: nothing continued past it.
    assert fx.calls and fx.calls[-1] == when


# ── C. Trade-to-candidate fill propagation ──────────────────────────────────

def test_C_fill_records_reach_candidate_and_booked_trade_without_loss_or_duplication():
    fills = _probe_fills()
    t = _cand(1, 1, 4, gross=3.25, fills=fills)
    cands = bps._to_candidates([t])
    assert len(cands) == 1
    c = cands[0]
    assert c.entry_index == 1 and c.exit_index == 4  # entry = candle_idx + 1
    assert len(c.fills) == len(fills) == 2
    assert [f["candle_index"] for f in c.fills] == [3, 4]
    assert [f["fill_type"] for f in c.fills] == ["TP1", "TIMEOUT"]
    assert [f["closed_fraction"] for f in c.fills] == [0.5, 0.5]
    assert [f["price"] for f in c.fills] == [2002.5, 2004.0]
    assert sum(f["closed_fraction"] * f["gross_per_unit"] for f in c.fills) == pytest.approx(3.25)
    fx = _fx_std()
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=fx)
    pr = _sim("XAUEUR", acct, trades_oos=[t], pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})["strategy_oos"]
    assert len(pr.accepted) == 1
    booked = pr.accepted[0]
    fill_rows = [r for r in pr.fx_audit if r["stage"] == "fill"]
    assert [r["fill_type"] for r in fill_rows] == ["TP1", "TIMEOUT"]  # no missing, no duplicates
    assert [r["fx_event_utc"] for r in fill_rows] == [BAR_CLOSE[3].isoformat(), BAR_CLOSE[4].isoformat()]
    # Gross in USD equals units × Σ(fraction × gross_per_unit) × rate (constant 1.10).
    assert booked.gross_usd == pytest.approx(booked.units * 3.25 * 1.10, rel=1e-9)


# ── D. End-to-end financial reconciliation (approved synthetic 10-unit example) ──

def test_D_partial_exit_reconciliation_through_strategy_integration(monkeypatch):
    monkeypatch.setattr(bps, "RISK_PER_TRADE_PCT", 0.85)
    monkeypatch.setattr(bps, "MAX_EXPOSURE_PCT", 300.0)
    rates = [1.10, 1.105, 1.12, 1.14, 1.16, 1.16]
    fx = EurUsdH1Series(FX_OPEN[:6], rates, source_name="synthetic-stage4d-D")
    fills = [
        {"fill_type": "TP1", "candle_index": 2, "scheduled_close_utc": BAR_CLOSE[2], "price": 2002.5,
         "closed_fraction": 0.5, "remaining_fraction": 0.5, "gross_per_unit": 2.5},
        {"fill_type": "TP2", "candle_index": 3, "scheduled_close_utc": BAR_CLOSE[3], "price": 2005.0,
         "closed_fraction": 0.3, "remaining_fraction": 0.2, "gross_per_unit": 5.0},
        {"fill_type": "TP3", "candle_index": 4, "scheduled_close_utc": BAR_CLOSE[4], "price": 2007.5,
         "closed_fraction": 0.2, "remaining_fraction": 0.0, "gross_per_unit": 7.5},
    ]
    t = _cand(1, 1, 4, gross=4.25, fills=fills)
    t.sl_price = 1992.5
    t.entry_cost_per_unit = 0.395
    t.exit_cost_per_unit = 0.395
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=fx)
    pr = _sim("XAUEUR", acct, trades_oos=[t], pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})["strategy_oos"]
    assert len(pr.accepted) == 1 and sum(pr.rejections.values()) == 0
    b = pr.accepted[0]
    assert b.units == pytest.approx(10.0)
    assert b.gross_usd == pytest.approx(48.5, abs=1e-6)
    assert b.entry_cost_usd == pytest.approx(4.345, abs=1e-6)
    assert b.exit_cost_usd == pytest.approx(4.4793, abs=1e-6)
    assert b.price_risk == pytest.approx(82.5, abs=1e-6)
    net = b.gross_usd - b.entry_cost_usd - b.exit_cost_usd
    assert net == pytest.approx(39.6757, abs=1e-6)
    assert b.r_multiple == pytest.approx(0.480918, abs=1e-4)
    assert pr.start_balance == 10_000.0
    assert pr.final_balance == pytest.approx(10039.6757, abs=1e-4)
    assert pr.equity_curve[-1] == pytest.approx(pr.final_balance, abs=1e-9)


# ── E. Random-comparison safeguard (guard-level; _run_walkforward is async and heavy) ──

def test_E_random_comparison_dispatch_by_mode_and_split_policy(monkeypatch):
    # Behavioural: the dispatch in _random_cells_for_run picks the callee for each mode and policy.
    # Stage 4E superseded the Stage 4D corrected-mode 'unavailable' guard with converted random R.
    calls = []

    def _rec(name):
        def _f(*args, **kwargs):
            calls.append((name, kwargs.get("accounting")))
            return {"status": "ok", "callee": name}
        return _f

    monkeypatch.setattr(bps, "_random_baseline_cells", _rec("legacy"))
    monkeypatch.setattr(bps, "_random_baseline_cells_corrected", _rec("corrected"))
    monkeypatch.setattr(bps, "_index_strategy_evidence_corrected", lambda **kw: calls.append(("index_evidence", None)))
    common = dict(records=[], pair="XAUEUR", tf_token="1H", primary_tf="1H", cfg={}, df_4h_full=None,
                  atr_series=None, dt_index=None, cost_entry=0.0, cost_exit=0.0, strategy_trades={})
    corrected = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=_fx())
    legacy = bps.StrategyAccounting()

    out = bps._random_cells_for_run(accounting=corrected, split_policy="index", audit=None, **common)
    assert out == {"status": "unavailable", "reason": "split_policy=index"}
    assert calls == [], "index policy must not compute random cells in either mode"

    out = bps._random_cells_for_run(accounting=corrected, split_policy="date", audit=None, **common)
    assert out["callee"] == "corrected" and calls == [("corrected", corrected)]
    assert "legacy" not in [c[0] for c in calls], "converted strategy R must never reach native random R"

    calls.clear()
    out = bps._random_cells_for_run(accounting=legacy, split_policy="date", audit=None, **common)
    assert out["callee"] == "legacy" and [c[0] for c in calls] == ["legacy"]


# ── F. Invalid entry FX distinct from missing entry FX ──────────────────────

def test_F_invalid_entry_fx_rejects_as_fx_invalid_not_fx_missing():
    fx = FailingFx(FX_OPEN, FX_RATES, fail_at=HH(1), exc=FxInvalid(FX_RATE_INVALID, "synthetic entry"))
    acct = bps.StrategyAccounting(mode=bps.ACCOUNTING_USD_CORRECTED, fx=fx)
    oos = _sim("XAUEUR", acct, trades_oos=[_cand(1, 1, 3)],
               pwin={**PWIN_DATE, bv.PERIOD_OOS: (0, N)})["strategy_oos"]
    assert len(oos.accepted) == 0
    assert oos.rejections.get(FX_INVALID, 0) == 1
    assert oos.rejections.get(FX_MISSING, 0) == 0
