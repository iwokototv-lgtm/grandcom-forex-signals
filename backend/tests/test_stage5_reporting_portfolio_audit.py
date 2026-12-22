"""
Stage 5 synthetic tests: nested reporting block, PORTFOLIO audit sink streaming, ledger reconciliation,
fatal FX propagation and PORTFOLIO writer verification. Expected values are hand-computed from the
Stage 4B reference position (see test_stage4b_partial_fx.py for the derivation).

Reference: net 39.6757 USD, rounded initial stop risk 82.50 USD, booked R = 39.6757 / 82.50 = 0.4809175757575758.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest

import backtest_validation as bv
import backtest_production_signal as bp
import fx_audit_writer as fxaw
from fx_conversion import EurUsdH1Series, FxError

UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
H1_OPEN = [T0 + timedelta(hours=i) for i in range(6)]
H1_CLOSE = [T0 + timedelta(hours=i + 1) for i in range(6)]
EX_RATES = [1.10, 1.105, 1.12, 1.14, 1.16, 1.16]
FLAT = [2000.0] * 6

REF_NET_USD = 39.6757
REF_RISK_USD = 82.50
REF_BOOKED_R = 0.4809175757575758
ABS_TOL = 1e-6     # monetary reconciliation, account currency units
R_TOL = 1e-9       # dimensionless R (six-decimal serialisation is checked separately)


def _eur_spec():
    return bv.LotSpec(symbol="XAU/EUR", quote_ccy="EUR", contract_size=100.0,
                      min_lot=0.01, lot_step=0.01, max_lot=100.0)


def _fx():
    return EurUsdH1Series(H1_OPEN, EX_RATES, source_name="synthetic-stage5")


def _fill(ft, idx, price, closed, remaining, gpu):
    return {"fill_type": ft, "candle_index": idx, "scheduled_close_utc": H1_CLOSE[idx],
            "price": price, "closed_fraction": closed, "remaining_fraction": remaining,
            "gross_per_unit": gpu}


def _tp_fills():
    return [_fill("TP1", 2, 2002.5, 0.5, 0.5, 2.5),
            _fill("TP2", 3, 2005.0, 0.3, 0.2, 5.0),
            _fill("TP3", 4, 2007.5, 0.2, 0.0, 7.5)]


def _cand():
    return bv.Candidate(
        cid=1, entry_index=1, exit_index=4, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=4.25,
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[1], exit_close_utc=H1_CLOSE[4],
        fills=_tp_fills(),
    )


def _run(fx=None, **kw):
    return bv.simulate_portfolio(
        [_cand()], FLAT, 10000.0, 0.85, 3, 300.0,
        lot_spec=_eur_spec(),
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
        fx=_fx() if fx is None else fx,
        partial_exit_accounting="per_fill", **kw,
    )


# ---------------------------------------------------------------------------
# Booked R denominator and net P&L reference
# ---------------------------------------------------------------------------

def test_reference_net_and_booked_r():
    res = _run()
    assert len(res.accepted) == 1
    b = res.accepted[0]
    assert b.price_risk == pytest.approx(REF_RISK_USD, abs=ABS_TOL)
    assert b.net_usd == pytest.approx(REF_NET_USD, abs=ABS_TOL)
    assert b.r_multiple == pytest.approx(REF_BOOKED_R, abs=R_TOL)
    # Costs are excluded from the denominator: intended and cost risk are separate quantities.
    assert b.cost_risk > 0 and b.intended_risk > 0
    assert b.price_risk != b.intended_risk


# ---------------------------------------------------------------------------
# Sink streaming: records go to the sink at the conversion event, not into res.fx_audit
# ---------------------------------------------------------------------------

def test_sink_receives_records_and_legacy_list_is_unchanged():
    legacy = _run()
    streamed = []
    sunk = _run(fx_audit_sink=streamed.append)
    assert sunk.fx_audit == []                       # nothing accumulated in memory when streaming
    assert legacy.fx_audit                           # legacy mode keeps the in-memory list
    assert streamed == legacy.fx_audit              # identical content and order
    stages = [r["stage"] for r in streamed]
    assert "entry" in stages and "fill" in stages and "mark" in stages


def test_sink_mark_records_are_not_exits():
    streamed = []
    _run(fx_audit_sink=streamed.append)
    stages = [r["stage"] for r in streamed]
    assert "mark" in stages                          # open-position valuations are streamed
    # Fixture closes by TP fills, so no final exit record; marks must not be counted as exits.
    assert stages.count("exit") == 0


# ---------------------------------------------------------------------------
# Reconciliation: cash, unrealised and equity
# ---------------------------------------------------------------------------

def test_reconciliation_ending_unrealised_zero_and_equity_matches_net():
    res = _run()
    # The end guard guarantees no open position remains: final equity equals cash.
    assert res.final_balance == pytest.approx(10000.0 + sum(b.net_usd for b in res.accepted), abs=ABS_TOL)
    assert res.equity_curve[-1] == pytest.approx(res.final_balance, abs=ABS_TOL)


def test_reconciliation_curve_starts_at_start_balance():
    res = _run()
    assert res.equity_curve[0] == pytest.approx(10000.0, abs=ABS_TOL)


# ---------------------------------------------------------------------------
# Fatal FX: an error on a fill conversion propagates (never silently skipped)
# ---------------------------------------------------------------------------

class _FatalAtFill:
    def __init__(self, inner):
        self._inner = inner

    def lookup(self, ts):
        if ts >= H1_CLOSE[2]:
            raise FxError("FX_RATE_INVALID", "synthetic fatal FX at fill")
        return self._inner.lookup(ts)


def test_fatal_fx_on_fill_propagates():
    with pytest.raises(FxError):
        _run(fx=_FatalAtFill(_fx()), fx_audit_sink=lambda r: None)


# ---------------------------------------------------------------------------
# Reporting block: currency labels and the booked versus unsized R split
# ---------------------------------------------------------------------------

def _split(ccy, booked_r_total, r_net_total):
    s = bp.SplitStats(label="in-sample")
    s.start_balance = 10000.0
    s.final_balance = 10000.0 + REF_NET_USD
    s.gross_pnl = 48.5
    s.entry_costs = 4.345
    s.exit_costs = 4.4793
    s.total_costs = s.entry_costs + s.exit_costs
    s.net_pnl = REF_NET_USD
    s.monthly_pnl = {"2026-01": REF_NET_USD}
    s.max_drawdown_usd = 0.0
    s.risk = {"ccy": ccy, "intended_risk": 85.0, "price_risk": REF_RISK_USD, "cost_risk": 2.0}
    s.booked_r_total = booked_r_total
    s.r_net_total = r_net_total
    return s


def test_reporting_usd_corrected_xaueur_labels():
    s = _split("USD", REF_BOOKED_R, 0.5)
    rep = bp._reporting_block(s, "XAUEUR", bp.ACCOUNTING_USD_CORRECTED)
    assert rep["account_currency"] == "USD"
    assert rep["quote_currency"] == "EUR"
    assert rep["trading_account_currency"] == "USD"
    assert rep["legacy_usd_fields_hold_native_quote"] is False
    assert rep["booked_portfolio_r"] == round(REF_BOOKED_R, 6)
    assert rep["unsized_comparison_r"] == 0.5
    assert rep["ending_unrealised_pnl"] == 0.0
    assert rep["entry_costs"] == pytest.approx(4.345, abs=ABS_TOL) and rep["exit_costs"] == pytest.approx(4.4793, abs=ABS_TOL)
    assert rep["entry_costs"] + rep["exit_costs"] == pytest.approx(rep["total_costs"], abs=ABS_TOL)
    assert rep["gross_realised_pnl"] - rep["total_costs"] == pytest.approx(rep["net_realised_pnl"], abs=ABS_TOL)
    assert rep["monthly_pnl"]["currency"] == "USD" and rep["monthly_pnl"]["sum"] == pytest.approx(REF_NET_USD, abs=ABS_TOL)


def test_reporting_legacy_xaueur_flags_native_eur_fields():
    s = _split("EUR", None, 0.5)
    rep = bp._reporting_block(s, "XAUEUR", bp.ACCOUNTING_LEGACY)
    assert rep["account_currency"] == "EUR"
    assert rep["legacy_usd_fields_hold_native_quote"] is True
    assert rep["booked_portfolio_r"] is None         # not aggregated: no ledger booked R on this split
    assert rep["monthly_pnl"]["currency"] == "EUR"  # legacy ledger currency labels the monthly values


def test_reporting_xauusd_identity_is_usd():
    s = _split("USD", REF_BOOKED_R, 0.5)
    rep = bp._reporting_block(s, "XAUUSD", bp.ACCOUNTING_USD_CORRECTED)
    assert rep["account_currency"] == "USD" and rep["quote_currency"] == "USD"
    assert rep["legacy_usd_fields_hold_native_quote"] is False


# ---------------------------------------------------------------------------
# PORTFOLIO writer: schema, deterministic ordering and verification
# ---------------------------------------------------------------------------

def _pf_rec(seq, stage):
    return {"schema_version": 1, "arm": fxaw.ARM_PORTFOLIO, "event_seq": seq,
            "event_type": stage, "stage": stage, "cid": 1}


def test_portfolio_stream_publishes_kind_counters_and_verifies(tmp_path):
    sink = fxaw.AuditSink(str(tmp_path))
    name = "PORTFOLIO|XAUUSD|4H|IS"
    for seq, stage in enumerate(["entry", "fill", "mark", "exit"]):
        sink.emit_portfolio(name, _pf_rec(seq, stage))
    info = sink.close_all()[name]
    assert info["kind"] == fxaw.KIND_PORTFOLIO
    assert info["counters"]["mark"] == 1
    assert info["counters"]["exit"] == 1              # the exit, not the mark
    path = os.path.join(str(tmp_path), sink.file_name(name))
    out = fxaw.verify_gzip_jsonl(path, expected_count=4, key_fn=fxaw.portfolio_key_tuple)
    assert out is not None


def test_portfolio_non_increasing_event_seq_is_rejected(tmp_path):
    sink = fxaw.AuditSink(str(tmp_path))
    name = "PORTFOLIO|XAUUSD|4H|OOS"
    sink.emit_portfolio(name, _pf_rec(5, "entry"))
    with pytest.raises(Exception):
        sink.emit_portfolio(name, _pf_rec(5, "exit"))  # equal key: strictly increasing order required
    sink.abort_all()


def test_identity_quote_emits_identity_records_only_to_sink():
    # USD-quoted instrument (fx=None): no FX lookup, so identity records must be streamed to the sink
    # at entry, fill, mark and exit, and must not appear in the legacy res.fx_audit list.
    usd_spec = bv.LotSpec(symbol="XAU/USD", quote_ccy="USD", contract_size=100.0,
                          min_lot=0.01, lot_step=0.01, max_lot=100.0)
    records = []
    res = bv.simulate_portfolio(
        [_cand()], FLAT, 10000.0, 0.85, 3, 300.0, lot_spec=usd_spec,
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE, fx=None,
        partial_exit_accounting="per_fill", fx_audit_sink=records.append,
    )
    assert res.fx_audit == []
    assert records, "identity records must be streamed"
    assert all(r["fx_rate"] is None and r["fx_rate_convention"] == "identity" for r in records)
    assert all(r["fx_stale"] is False for r in records)
    stages = [r["stage"] for r in records]
    assert stages[0] == "entry"
    assert stages.count("fill") == 3 and stages.count("mark") >= 1
    assert [r["fill_type"] for r in records if r["stage"] == "fill"] == ["TP1", "TP2", "TP3"]
    # Without a sink the identity path stays silent and the legacy list stays empty.
    res2 = bv.simulate_portfolio(
        [_cand()], FLAT, 10000.0, 0.85, 3, 300.0, lot_spec=usd_spec,
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE, fx=None,
        partial_exit_accounting="per_fill",
    )
    assert res2.fx_audit == []
    assert res2.net_usd == res.net_usd



# ---------------------------------------------------------------------------
# Narrow gap test: stale FX reaches the PORTFOLIO sink
# ---------------------------------------------------------------------------

def test_stale_fx_is_flagged_in_portfolio_records():
    # FX bars run from T0-10h to T0-5h, so the last closed bar closes at T0-4h: every conversion event
    # (01:00 UTC onward) is about 300 minutes after its bar close and inside the trading window, so each
    # record must carry fx_stale True. Stale rates are retained, so the simulation still completes.
    stale_fx = EurUsdH1Series([T0 - timedelta(hours=10) + timedelta(hours=i) for i in range(6)],
                              EX_RATES, source_name="synthetic-stage5-stale")
    recs = []
    res = _run(fx=stale_fx, fx_audit_sink=recs.append)
    assert res.fx_audit == []
    assert recs, "sink received no records"
    assert all(r["fx_stale"] is True for r in recs)
    assert all(r["fx_age_minutes"] >= 120 for r in recs)
    assert res.fx_stale_conversions == len(recs)


# ---------------------------------------------------------------------------
# Real ledger path: SplitStats from an actual simulate_portfolio result (no hand-set costs)
# ---------------------------------------------------------------------------

def _trade_for_cand():
    # Minimal bp.Trade whose candle_idx matches the candidate cid, so the ledger's
    # entry-month attribution uses the real entry_time of the signal bar.
    return bp.Trade(
        pair="XAUEUR", direction="BUY", entry_price=2000.0, entry_time=H1_OPEN[1],
        sl_price=1992.5, tp1_price=2002.5, tp2_price=2005.0, tp3_price=2007.5,
        atr_at_entry=5.0, cost_per_unit=0.79, candle_idx=1, confidence=80.0,
        signal_source="strategy",
    )


def test_ledger_costs_and_monthly_flow_into_split_stats():
    pr = _run()
    stats = bp._stats_from_ledger([_trade_for_cand()], pr, "in-sample", "XAUEUR")
    assert stats.entry_costs == pytest.approx(pr.entry_cost_usd, abs=ABS_TOL)
    assert stats.exit_costs == pytest.approx(pr.exit_cost_usd, abs=ABS_TOL)
    assert stats.entry_costs == pytest.approx(4.345, abs=ABS_TOL)
    assert stats.exit_costs == pytest.approx(4.4793, abs=ABS_TOL)
    assert stats.entry_costs + stats.exit_costs == pytest.approx(stats.total_costs, abs=ABS_TOL)
    assert stats.gross_pnl - stats.total_costs == pytest.approx(stats.net_pnl, abs=ABS_TOL)
    assert stats.net_pnl == pytest.approx(REF_NET_USD, abs=ABS_TOL)
    # Entry-month attribution: the signal bar opens 2026-01-05 01:00 UTC, so the net lands in 2026-01.
    assert list(stats.monthly_pnl.keys()) == ["2026-01"]
    assert stats.monthly_pnl["2026-01"] == pytest.approx(REF_NET_USD, abs=ABS_TOL)
    rep = bp._reporting_block(stats, "XAUEUR", bp.ACCOUNTING_USD_CORRECTED)
    assert rep["monthly_pnl"]["months"] == ["2026-01"]
    assert rep["monthly_pnl"]["currency"] == "USD"
    assert rep["monthly_pnl"]["sum"] == pytest.approx(REF_NET_USD, abs=ABS_TOL)


# ---------------------------------------------------------------------------
# Simulator-generated fills (actual _simulate_trade) through Candidate and simulate_portfolio
# ---------------------------------------------------------------------------

def _simulated_trade_candidates():
    import pandas as pd
    import backtest_production_signal as bps
    rows = [(2000.0, 2000.2, 1999.9, 2000.0),   # bar 0: signal bar (entry open 2000)
            (2000.0, 2000.4, 1999.8, 2000.1),   # bar 1: entry candle (fill_time = open of bar 1)
            (2000.1, 2003.0, 2000.0, 2002.8),   # bar 2: TP1 touched (2002.5)
            (2002.8, 2006.0, 2002.6, 2005.5),   # bar 3: TP2 touched (2005.0)
            (2005.5, 2008.0, 2005.2, 2007.8)]   # bar 4: TP3 touched (2007.5)
    df = pd.DataFrame([{"datetime": H1_OPEN[i], "open": o, "high": h, "low": l, "close": c}
                       for i, (o, h, l, c) in enumerate(rows)])
    atr = pd.Series([2.0] * len(rows))
    tr = bp.Trade(
        pair="XAUEUR", direction="BUY", entry_price=2000.0, entry_time=H1_OPEN[0], sl_price=1992.5,
        tp1_price=2002.5, tp2_price=2005.0, tp3_price=2007.5, atr_at_entry=2.0, cost_per_unit=0.79,
        candle_idx=0, confidence=80.0, signal_source="strategy",
        entry_cost_per_unit=0.395, exit_cost_per_unit=0.395,
    )
    tr.fill_time = df["datetime"].iloc[1].to_pydatetime()
    tr = bps._simulate_trade(tr, df, 0, atr, exit_tf="1h")
    tr.exit_index = bps._exit_bar_index(tr, pd.Index(df["datetime"]))
    return tr, bps._to_candidates([tr])


def test_simulated_fills_flow_through_candidate_and_ledger():
    tr, cands = _simulated_trade_candidates()
    # Prices and fill timestamps are the simulator's, and carried unchanged onto the Candidate.
    assert [f["fill_type"] for f in tr.fills] == ["TP1", "TP2", "TP3"]
    assert [f["price"] for f in tr.fills] == pytest.approx([2002.5, 2005.0, 2007.5], abs=1e-9)
    assert [f["scheduled_close_utc"] for f in tr.fills] == [H1_CLOSE[2], H1_CLOSE[3], H1_CLOSE[4]]
    assert cands[0].fills == tr.fills
    assert cands[0].gross_per_unit == pytest.approx(4.25, abs=1e-9)

    sink = []
    pr = bv.simulate_portfolio(cands, FLAT, 10000.0, 0.85, 3, 300.0, lot_spec=_eur_spec(),
                               entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE, fx=_fx(),
                               partial_exit_accounting="per_fill", fx_audit_sink=sink.append)
    assert len(pr.accepted) == 1
    b = pr.accepted[0]
    units = b.units
    assert units == pytest.approx(10.0, abs=1e-9)

    # Closed fractions applied exactly once: 0.5 + 0.3 + 0.2 = 1.0; remaining quantities 5, 2, 0.
    closed = [f["closed_fraction"] * units for f in tr.fills]
    remaining = [f["remaining_fraction"] * units for f in tr.fills]
    assert closed == pytest.approx([5.0, 3.0, 2.0], abs=1e-9)
    assert remaining == pytest.approx([5.0, 2.0, 0.0], abs=1e-9)
    assert sum(closed) == pytest.approx(units, abs=1e-9)

    # PORTFOLIO fill records match the sized contributions: native gross × FX = converted gross.
    fill_recs = [r for r in sink if r["stage"] == "fill"]
    assert [r["fill_type"] for r in fill_recs] == ["TP1", "TP2", "TP3"]
    assert [r["fx_rate"] for r in fill_recs] == pytest.approx([1.12, 1.14, 1.16], abs=1e-12)
    native = [c_units * f["gross_per_unit"] for c_units, f in zip(closed, tr.fills)]
    assert native == pytest.approx([12.5, 15.0, 15.0], abs=ABS_TOL)
    converted = [n * r["fx_rate"] for n, r in zip(native, fill_recs)]
    assert converted == pytest.approx([14.0, 17.1, 17.4], abs=ABS_TOL)
    assert sum(converted) == pytest.approx(pr.gross_usd, abs=ABS_TOL)
    assert pr.gross_usd == pytest.approx(48.5, abs=ABS_TOL)

    # Costs: entry from the open candle, exit per closed fill; net reconciles to the persisted evidence.
    entry_rec = [r for r in sink if r["stage"] == "entry"][0]
    assert pr.entry_cost_usd == pytest.approx(units * 0.395 * entry_rec["fx_rate"], abs=ABS_TOL)
    exit_costs = sum(c * 0.395 * r["fx_rate"] for c, r in zip(closed, fill_recs))
    assert pr.exit_cost_usd == pytest.approx(exit_costs, abs=ABS_TOL)
    assert b.net_usd == pytest.approx(pr.gross_usd - pr.entry_cost_usd - pr.exit_cost_usd, abs=ABS_TOL)
    assert b.net_usd == pytest.approx(REF_NET_USD, abs=ABS_TOL)
    assert pr.final_balance == pytest.approx(10000.0 + REF_NET_USD, abs=ABS_TOL)
    assert b.r_multiple == pytest.approx(REF_BOOKED_R, abs=R_TOL)


# ---------------------------------------------------------------------------
# Concurrent positions (item 2): B = new entry on a candle where an older position
# receives a partial exit; A = same-candle fill, which per_fill validation rejects.
# ---------------------------------------------------------------------------

def _second_candidate():
    # Enters on candle 3 (the candle where cid 1 takes its TP2 partial), exits on candle 4.
    return bv.Candidate(
        cid=3, entry_index=3, exit_index=4, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=7.5,
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[3], exit_close_utc=H1_CLOSE[4],
        fills=[_fill("TP3", 4, 2007.5, 1.0, 0.0, 7.5)],
    )


class _Sink:
    def __init__(self):
        self.records = []

    def append(self, rec):
        self.records.append(rec)


def _run_concurrent(closes=FLAT, sink=None):
    return bv.simulate_portfolio(
        [_cand(), _second_candidate()], closes, 10000.0, 0.85, 3, 1000.0,
        lot_spec=_eur_spec(),
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE, fx=_fx(),
        partial_exit_accounting="per_fill",
        **({} if sink is None else {"fx_audit_sink": sink.append}),
    )


def test_new_entry_sizing_ignores_same_candle_close_and_partial_valuation():
    # Candle 3 close differs between the two runs; cid 3 is sized at its entry open (H1_OPEN[3]),
    # and cid 1's TP2 partial on candle 3 is valued at the candle close. Sizing must not move.
    flat = _run_concurrent(FLAT)
    moved = _run_concurrent([2000.0, 2000.0, 2000.0, 2100.0, 2000.0, 2000.0])
    by_flat = {b.cid: b for b in flat.accepted}
    by_moved = {b.cid: b for b in moved.accepted}
    assert set(by_flat) == {1, 3}
    for cid in (1, 3):
        assert by_moved[cid].units == pytest.approx(by_flat[cid].units, abs=R_TOL)
        assert by_moved[cid].price_risk == pytest.approx(by_flat[cid].price_risk, abs=ABS_TOL)
    assert by_flat[3].units == pytest.approx(10.0, abs=R_TOL)
    assert by_flat[3].price_risk == pytest.approx(84.0, abs=ABS_TOL)


def test_concurrent_ordering_quantities_cash_and_equity():
    sink = _Sink()
    res = _run_concurrent(sink=sink)
    assert res.rejections == {}
    by = {b.cid: b for b in res.accepted}
    assert by[1].units == pytest.approx(10.0, abs=R_TOL)
    assert by[3].units == pytest.approx(10.0, abs=R_TOL)
    assert by[1].price_risk == pytest.approx(REF_RISK_USD, abs=ABS_TOL)
    assert by[1].net_usd == pytest.approx(REF_NET_USD, abs=ABS_TOL)
    assert by[3].net_usd == pytest.approx(77.994, abs=ABS_TOL)
    # Cash and equity: no open position after the last exit, so equity equals cash.
    assert res.final_balance == pytest.approx(10000.0 + REF_NET_USD + 77.994, abs=ABS_TOL)
    assert res.gross_usd == pytest.approx(135.5, abs=ABS_TOL)
    assert res.equity_curve[-1] == pytest.approx(res.final_balance, abs=ABS_TOL)
    # Deterministic order: (event time, stage, cid, fill type) as emitted by the simulator.
    order = [(r["stage"], r["cid"], r.get("fill_type"), int(r["fx_event_utc"][11:13])) for r in sink.records]
    assert order == [
        ("entry", 1, None, 1), ("mark", 1, None, 2),
        ("fill", 1, "TP1", 3), ("mark", 1, None, 3), ("entry", 3, None, 3),
        ("fill", 1, "TP2", 4), ("mark", 1, None, 4), ("mark", 3, None, 4),
        ("fill", 1, "TP3", 5), ("fill", 3, "TP3", 5),
    ]
    # Closed fractions: cid 1 closes 5/3/2 units; cid 3 closes its 10 units at TP3.
    fills_1 = [r for r in sink.records if r["cid"] == 1 and r["stage"] == "fill"]
    assert [r["fx_rate"] for r in fills_1] == [1.12, 1.14, 1.16]


def test_same_candle_fill_is_rejected_and_next_candle_fill_is_legal():
    same = bv.Candidate(
        cid=1, entry_index=1, exit_index=4, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=4.25,
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[1], exit_close_utc=H1_CLOSE[4],
        fills=[_fill("TP1", 1, 2002.5, 0.5, 0.5, 2.5)] + _tp_fills()[1:],
    )
    with pytest.raises(ValueError, match="outside"):
        bv._validate_fill_records(same, len(FLAT), H1_CLOSE)
    # The legal first fill on entry_index + 1 passes the same validator.
    bv._validate_fill_records(_cand(), len(FLAT), H1_CLOSE)


# ---------------------------------------------------------------------------
# Fatal FX (item 4): the failed PORTFOLIO event is persisted, and the production abort path
# leaves no COMPLETE manifest and no published stream.
# ---------------------------------------------------------------------------

def test_fatal_fx_persists_failed_event_and_leaves_no_complete_manifest(tmp_path):
    import glob
    import json

    # Simulator level: the failed fill event is emitted with the failure status before the error propagates.
    sink = _Sink()
    with pytest.raises(FxError, match="FX_RATE_INVALID"):
        _run(fx=_FatalAtFill(_fx()), fx_audit_sink=sink.append)
    failed = [r for r in sink.records if r.get("conversion_status") == "FAILED_FX_FATAL"]
    assert len(failed) == 1
    assert failed[0]["stage"] == "fill" and failed[0]["cid"] == 1 and failed[0]["fill_type"] == "TP1"
    assert failed[0]["fx_rate"] is None and failed[0]["fx_error_code"] == "FX_RATE_INVALID"
    counters = fxaw._new_portfolio_counters()
    for rec in sink.records:
        fxaw.accumulate_portfolio_counters(counters, dict(rec, conversion_status=rec.get("conversion_status", "OK")))
    assert counters["fatal"] == 1 and counters["failed"] == 1

    # Production path: stream through the bps sink, abort on the exception, write the failure manifest.
    audit = fxaw.AuditSink(str(tmp_path))
    stream = bp._portfolio_stream_sink(audit, "PORTFOLIO|XAUEUR|1H|fatal")
    try:
        _run(fx=_FatalAtFill(_fx()), fx_audit_sink=stream)
    except BaseException as exc:
        audit.abort_all()
        status = bp._audit_failure_status(exc)
        fxaw.write_failure_manifest(str(tmp_path), status, f"{type(exc).__name__}: {exc}")
    assert status == fxaw.STATUS_FAILED_FX_FATAL
    with open(os.path.join(str(tmp_path), fxaw.MANIFEST_NAME), encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert manifest["status"] == "FAILED_FX_FATAL"
    assert manifest["status"] != fxaw.STATUS_COMPLETE
    assert glob.glob(os.path.join(str(tmp_path), "*.jsonl.gz")) == []

    # Diagnostic reference: the manifest names the retained partial as incomplete evidence, never as an artifact.
    import gzip
    import hashlib
    refs = manifest["retained_partial_artifacts"]
    assert len(refs) == 1
    ref = refs[0]
    assert ref["path"] == "PORTFOLIO_XAUEUR_1H_fatal.jsonl.gz.partial"
    assert not os.path.isabs(ref["path"]) and ".." not in ref["path"]
    partial = os.path.join(str(tmp_path), ref["path"])
    assert os.path.isfile(partial)
    with open(partial, "rb") as fh:
        raw = fh.read()
    assert ref["bytes"] == len(raw)
    assert ref["sha256"] == hashlib.sha256(raw).hexdigest()
    assert ref["designation"] == "INCOMPLETE_RECOVERY_EVIDENCE"
    assert ref["published"] is False
    assert ref["verification_status"] == "DECODED"
    assert ref["decoded_records"] == 3
    assert manifest["artifacts"] == [] and manifest["total_records"] == 0
    assert manifest["status"] == fxaw.STATUS_FAILED_FX_FATAL

    # The retained bytes still decode: successful entry and mark, then the failed TP1 fill.
    decoded = [json.loads(line) for line in gzip.decompress(raw).decode("utf-8").splitlines()]
    assert len(decoded) == 3
    assert [r["stage"] for r in decoded] == ["entry", "mark", "fill"]
    assert decoded[0]["conversion_status"] == "OK" and decoded[0]["fx_rate"] == 1.1
    assert decoded[1]["conversion_status"] == "OK" and decoded[1]["fx_rate"] == 1.105
    assert decoded[2]["conversion_status"] == "FAILED_FX_FATAL" and decoded[2]["fill_type"] == "TP1"
    assert decoded[2]["fx_rate"] is None and decoded[2]["fx_error_code"] == "FX_RATE_INVALID"


def test_portfolio_records_carry_quantities_that_reconstruct_from_persisted_fields():
    # Original, closed and remaining quantities are persisted on fill, exit and mark records. For each
    # record original = closed + remaining exactly (no residual beyond float representation), and the
    # reference three-fill case closes 5 + 3 + 2 of 10 units.
    sink = _Sink()
    _run(fx=_fx(), fx_audit_sink=sink.append)
    fills = [r for r in sink.records if r["stage"] == "fill"]
    assert [r["fill_type"] for r in fills] == ["TP1", "TP2", "TP3"]
    assert [round(r["units_closed"], 9) for r in fills] == [5.0, 8.0, 10.0]
    assert [round(r["units_remaining"], 9) for r in fills] == [5.0, 2.0, 0.0]
    for r in sink.records:
        if r["stage"] in ("fill", "mark", "exit"):
            assert abs(r["units_original"] - r["units_closed"] - r["units_remaining"]) <= R_TOL
    assert all(r["units_original"] == 10.0 for r in sink.records if r["stage"] in ("fill", "mark", "exit"))
    marks = [r for r in sink.records if r["stage"] == "mark"]
    assert marks and marks[0]["units_remaining"] == 10.0 and marks[0]["units_closed"] == 0.0
