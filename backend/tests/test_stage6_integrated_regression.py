"""
Stage 6 synthetic regression: the three validation gaps deferred from Stage 5.

A. Drawdown reconstruction from the sampled equity curve (bar-close samples only), compared with the
   reported monetary and percentage drawdown, for the three-fill reference and a concurrent fixture.
B. Same-candle execution review: a fill on a position's own entry candle is rejected, while a new
   entry on a candle where an older position takes a partial exit is accepted and sized at its entry open.
C. Corrupt partial recovery evidence: the failure manifest keeps the corrupt partial, reports the decode
   failure, leaves the fatal FX classification intact and publishes nothing as complete.

Helpers are copied from the Stage 5 file rather than imported, so the accepted test module stays frozen.
No implementation code is changed by this file.
"""
import glob
import hashlib
import json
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
ABS_TOL = 1e-6
R_TOL = 1e-9


def _eur_spec():
    return bv.LotSpec(symbol="XAU/EUR", quote_ccy="EUR", contract_size=100.0,
                      min_lot=0.01, lot_step=0.01, max_lot=100.0)


def _fx():
    return EurUsdH1Series(H1_OPEN, EX_RATES, source_name="synthetic-stage6")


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


def _second_candidate():
    # Enters on candle 3, the candle where cid 1 takes its TP2 partial; exits on candle 4.
    return bv.Candidate(
        cid=3, entry_index=3, exit_index=4, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=7.5,
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[3], exit_close_utc=H1_CLOSE[4],
        fills=[_fill("TP3", 4, 2007.5, 1.0, 0.0, 7.5)],
    )


def _run(closes=FLAT, cands=None, **kw):
    return bv.simulate_portfolio(
        [_cand()] if cands is None else cands, closes, 10000.0, 0.85, 3,
        300.0 if cands is None else 1000.0,
        lot_spec=_eur_spec(),
        entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE, fx=_fx(),
        partial_exit_accounting="per_fill", **kw,
    )


class _Sink:
    def __init__(self):
        self.records = []

    def append(self, rec):
        self.records.append(rec)


class _FatalAtFill:
    def __init__(self, inner):
        self._inner = inner

    def lookup(self, ts):
        if ts >= H1_CLOSE[2]:
            raise FxError("FX_RATE_INVALID", "synthetic fatal FX at fill")
        return self._inner.lookup(ts)


# ---------------------------------------------------------------------------
# A. Drawdown reconstruction
# ---------------------------------------------------------------------------

def _brute_drawdown(curve):
    """Pairwise reference: for every later sample i and earlier peak j, drawdown = curve[j] - curve[i]."""
    max_usd = 0.0
    max_pct = 0.0
    for i in range(len(curve)):
        for j in range(i + 1):
            d = curve[j] - curve[i]
            if d > max_usd:
                max_usd = d
            if curve[j] > 0 and d / curve[j] * 100.0 > max_pct:
                max_pct = d / curve[j] * 100.0
    return max_usd, max_pct


def _assert_drawdown_matches(res, start_balance=10000.0):
    curve = res.equity_curve
    # Bar-close sampling only: start point plus one value per closed bar.
    assert len(curve) == len(FLAT) + 1
    assert curve[0] == pytest.approx(start_balance, abs=ABS_TOL)
    brute_usd, brute_pct = _brute_drawdown(curve)
    # Percentage drawdown must equal the pairwise reference.
    assert res.max_drawdown_pct == pytest.approx(brute_pct, abs=R_TOL)
    # Monetary: reported value is the drawdown at the percentage maximum (the accepted definition).
    # Recompute that point from the curve, independently of the pairwise search.
    peak = curve[0]
    best_pct, usd_at_best_pct = 0.0, 0.0
    for v in curve:
        peak = max(peak, v)
        pct = (peak - v) / peak * 100.0
        if pct > best_pct:
            best_pct, usd_at_best_pct = pct, peak - v
    assert res.max_drawdown_usd == pytest.approx(usd_at_best_pct, abs=ABS_TOL)
    return brute_usd


def test_reference_drawdown_reconstructs_from_bar_close_curve():
    res = _run()
    brute_usd = _assert_drawdown_matches(res)
    # The reference position has one entry cost dip; the largest dip is at the entry bar.
    assert res.max_drawdown_usd == pytest.approx(brute_usd, abs=ABS_TOL)
    assert res.max_drawdown_usd == pytest.approx(4.345, abs=ABS_TOL)


def test_concurrent_drawdown_reconstructs_from_bar_close_curve():
    res = _run(cands=[_cand(), _second_candidate()])
    assert res.rejections == {}
    _assert_drawdown_matches(res)


# ---------------------------------------------------------------------------
# B. Same-candle execution review
# ---------------------------------------------------------------------------

def test_fill_on_own_entry_candle_is_rejected():
    # Case 1: a position receiving a fill on its own entry candle (candle index equal to entry_index).
    same = bv.Candidate(
        cid=1, entry_index=1, exit_index=4, side="BUY",
        entry_raw=2000.0, stop=1992.5, gross_per_unit=4.25,
        entry_cost=0.395, exit_cost=0.395,
        entry_open_utc=H1_OPEN[1], exit_close_utc=H1_CLOSE[4],
        fills=[_fill("TP1", 1, 2002.5, 0.5, 0.5, 2.5)] + _tp_fills()[1:],
    )
    with pytest.raises(ValueError, match="outside"):
        bv._validate_fill_records(same, len(FLAT), H1_CLOSE)
    bv._validate_fill_records(_cand(), len(FLAT), H1_CLOSE)


def test_new_entry_on_partial_candle_is_legal_and_sized_at_entry_open():
    # Case 2: cid 3 enters on candle 3, where cid 1 takes its TP2 partial. This is a different
    # scenario from case 1, and the accepted rules allow it. Sizing uses the entry open only.
    base = _run(cands=[_cand(), _second_candidate()])
    assert base.rejections == {}
    by = {b.cid: b for b in base.accepted}
    assert set(by) == {1, 3}
    assert by[3].units == pytest.approx(10.0, abs=R_TOL)
    assert by[3].price_risk == pytest.approx(84.0, abs=ABS_TOL)
    # Moving only candle 3's close (the same-candle valuation input) must not change cid 3 sizing.
    moved = _run(closes=[2000.0, 2000.0, 2000.0, 2100.0, 2000.0, 2000.0],
                 cands=[_cand(), _second_candidate()])
    by_moved = {b.cid: b for b in moved.accepted}
    assert by_moved[3].units == pytest.approx(by[3].units, abs=R_TOL)
    assert by_moved[3].price_risk == pytest.approx(by[3].price_risk, abs=ABS_TOL)


# ---------------------------------------------------------------------------
# C. Corrupt partial recovery evidence
# ---------------------------------------------------------------------------

def test_corrupt_partial_is_retained_reported_undecoded_and_never_complete(tmp_path):
    audit = fxaw.AuditSink(str(tmp_path))
    stream = bp._portfolio_stream_sink(audit, "PORTFOLIO|XAUEUR|1H|corrupt")
    try:
        bv.simulate_portfolio(
            [_cand()], FLAT, 10000.0, 0.85, 3, 300.0,
            lot_spec=_eur_spec(), entry_open_utc=H1_OPEN, scheduled_close_utc=H1_CLOSE,
            fx=_FatalAtFill(_fx()), partial_exit_accounting="per_fill", fx_audit_sink=stream,
        )
        pytest.fail("fatal FX did not raise")
    except BaseException as exc:
        audit.abort_all()
        status = bp._audit_failure_status(exc)
        reason = f"{type(exc).__name__}: {exc}"
        # Corrupt the retained partial after the abort, before the manifest is written.
        partials = glob.glob(os.path.join(str(tmp_path), "*" + fxaw.PARTIAL_SUFFIX))
        assert len(partials) == 1
        corrupt = b"not gzip at all"
        with open(partials[0], "wb") as fh:
            fh.write(corrupt)
        fxaw.write_failure_manifest(str(tmp_path), status, reason)

    # Fatal FX classification is preserved.
    assert status == fxaw.STATUS_FAILED_FX_FATAL
    with open(os.path.join(str(tmp_path), fxaw.MANIFEST_NAME), encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert manifest["status"] == "FAILED_FX_FATAL"
    assert "FX_RATE_INVALID" in manifest["reason"]
    assert manifest["status"] != fxaw.STATUS_COMPLETE
    assert manifest["artifacts"] == [] and manifest["total_records"] == 0

    # The corrupt evidence is retained, not deleted or renamed.
    refs = manifest["retained_partial_artifacts"]
    assert len(refs) == 1
    ref = refs[0]
    assert ref["path"] == "PORTFOLIO_XAUEUR_1H_corrupt.jsonl.gz.partial"
    partial = os.path.join(str(tmp_path), ref["path"])
    assert os.path.isfile(partial)
    with open(partial, "rb") as fh:
        raw = fh.read()
    assert raw == corrupt
    assert ref["bytes"] == len(corrupt)
    assert ref["sha256"] == hashlib.sha256(corrupt).hexdigest()
    # Verification reports the decode failure accurately, with no record count.
    assert ref["verification_status"].startswith("DECODE_FAILED")
    assert ref["decoded_records"] is None
    assert ref["designation"] == "INCOMPLETE_RECOVERY_EVIDENCE"
    assert ref["published"] is False

    # No published artifact and no COMPLETE manifest.
    assert glob.glob(os.path.join(str(tmp_path), "*.jsonl.gz")) == []
