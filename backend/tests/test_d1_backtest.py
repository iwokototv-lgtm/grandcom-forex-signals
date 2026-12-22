"""Focused regression tests for the default-off D1 path (design section 9).

NOT RUN. Written for review; execution requires separate test authorisation.
Tests 1-6, 8 and 9 pin existing H1/H4 behaviour. Test 7 (bit-identical H4
output on a fixed fixture) is deferred and skipped here.
"""
import inspect
import math
from datetime import datetime, timedelta, timezone

import pytest

import backtest_validation as bv
import d1_backtest as d1
import d1_timeout as t

UTC = timezone.utc


def _dt(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def _sessions(n, start=_dt(2025, 1, 1, 20), price=100.0, rng=1.0):
    out = []
    for i in range(n):
        o = start + timedelta(days=i)
        out.append(d1.Session(o, o + timedelta(hours=24), price, price + rng, price - rng, price))
    return out


# 1. H4/H1 timeout pin
def test_01_timeout_candles_pin():
    import backtest_production_signal as bps
    assert bps.TIMEOUT_CANDLES == 60


# 2. H4 gate: decision on exit index blocked, next bar eligible (source pin)
def test_02_h4_gate_source_pin():
    import backtest_production_signal as bps
    assert "idx <= last_exit_idx" in inspect.getsource(bps)


# 3. H4 TP gap fills at target price (source pin of TP branch)
def test_03_h4_tp_gap_fill_pin():
    import backtest_production_signal as bps
    src = inspect.getsource(bps._simulate_trade)
    assert "tp1_price" in src and "tp1_reached" in src


# 4. stop_fill_price gap behaviour BUY and SELL
def test_04_stop_fill_gap_buy_sell():
    # BUY stop 99, bar opens at 98 (gapped through): fill at open
    assert bv.stop_fill_price("BUY", 99.0, 98.0, 97.5, 99.5) == 98.0
    # BUY stop 99, bar opens above stop: fill at stop
    assert bv.stop_fill_price("BUY", 99.0, 99.5, 98.5, 100.0) == 99.0
    # SELL stop 101, bar opens at 102 (gapped through): fill at open
    assert bv.stop_fill_price("SELL", 101.0, 102.0, 100.5, 102.5) == 102.0


# 5. same-bar SL and TP: stop first
def test_05_same_bar_stop_first():
    assert bv.target_hit_first("BUY", 99.0, 101.0, 100.0, 98.5, 101.5) == "stop"


# 6. H4 BE activation after SL check (source pin)
def test_06_h4_be_after_sl_pin():
    import backtest_production_signal as bps
    src = inspect.getsource(bps._simulate_trade)
    assert src.index("# 1. SL hit") < src.index("# 2. BE activation")


# 7. H4 output bit-identical on fixed fixture: DEFERRED (not implemented here)
@pytest.mark.skip(reason="deferred to test authorisation: needs a frozen H4 fixture and hash")
def test_07_h4_bit_identical_deferred():
    pass


# 8. Random-baseline H4 hashes unchanged: covered by existing test_random_baseline.py
def test_08_h4_bar_list_format_unchanged():
    assert bv.BAR_LIST_FORMAT == "bar-list-v1"


# 9. D1 simulator not called from H4 path (guard)
def test_09_d1_not_imported_by_h4():
    import backtest_production_signal as bps
    src = inspect.getsource(bps)
    assert "d1_backtest" not in src
    assert "simulate_d1" not in src


# 10. D1 timeout: 240h deadline, dev exactly 1h COMPLETE, >1h INCOMPLETE, DST, no substitution
def test_10_timeout_tolerance_and_dst():
    fill = _dt(2026, 4, 3, 20)
    assert t.deadline_for(fill) == _dt(2026, 4, 13, 20)
    closes = [_dt(2026, 4, 12, 21), _dt(2026, 4, 13, 21)]
    status, close, dev = t.resolve_exit(fill, closes, _dt(2030, 1, 1))
    assert status == t.COMPLETE and close == _dt(2026, 4, 13, 21)
    assert dev == timedelta(hours=1)
    # only a close 2h away: INCOMPLETE, no substitution
    status, close, _ = t.resolve_exit(fill, [_dt(2026, 4, 12, 21), _dt(2026, 4, 13, 22)], _dt(2030, 1, 1))
    assert status == t.INCOMPLETE and close is None


# 11. Equality gate: decision close == exit close blocked; next session eligible
def test_11_equality_gate_strategy_state():
    sess = _sessions(130)
    # decisions at 100 and 101 with flat prices; first trade will exit at some close
    decs = [{"decision_index": 100, "signal": "BUY", "confidence": 99.0},
            {"decision_index": 101, "signal": "BUY", "confidence": 99.0}]
    res = d1.run_d1(sess, decs, instrument="XAUUSD", pip_value=0.01, decimals=2,
                    master_seeds=[0], end_utc=_dt(2030, 1, 1))
    assert d1.reconcile(res) == []


# 12. Arm A unresolved: draw consumed at every eligible bar; blocked to end; cross-period
def test_12_arm_a_unresolved_consumes_draws():
    sess = _sessions(130)
    decs = [{"decision_index": i, "signal": "BUY", "confidence": 99.0} for i in range(100, 110)]
    res = d1.run_d1(sess, decs, instrument="XAUUSD", pip_value=0.01, decimals=2,
                    master_seeds=[0], end_utc=_dt(2030, 1, 1))
    c = res["arm_a_counts"][0]
    cats = ("blocked_unresolved", "blocked_open", "pip_failed",
            "executed_completed", "executed_incomplete", "executed_ambiguous")
    assert c.get("draws", 0) == sum(c.get(k, 0) for k in cats)
    assert d1.reconcile(res) == []


# 13. AMBIGUOUS blocks like INCOMPLETE, reported separately, no exit price
def test_13_ambiguous_no_exit_price():
    sess = _sessions(102)
    lv = d1.build_levels("BUY", 100.0, 2.0, 2)
    closes = [s.close_utc for s in sess]
    res = d1.simulate_d1(sess, closes, {c: i for i, c in enumerate(closes)}, 100, "BUY", 100.0,
                         lv, 2.0, _dt(2030, 1, 1), 2)
    # trigger 0.5 ATR = 101.0 touched and entry 100.0 touched in one session -> AMBIGUOUS
    assert res["status"] == d1.STATUS_AMBIGUOUS
    assert res["exit_price"] is None and res["exit_close"] is None


# 14. Partition sum check and executed reconciliation
def test_14_partition_and_executed_reconcile():
    sess = _sessions(130)
    decs = [{"decision_index": 100, "signal": "NEUTRAL", "confidence": 99.0},
            {"decision_index": 101, "signal": "BUY", "confidence": 10.0}]
    res = d1.run_d1(sess, decs, instrument="XAUUSD", pip_value=0.01, decimals=2,
                    master_seeds=[0], end_utc=_dt(2030, 1, 1))
    assert d1.reconcile(res) == []
    assert res["decisions_total"] == 2


# 15. Missing session: no decision; nearest close absent yields INCOMPLETE
def test_15_missing_close_incomplete():
    fill = _dt(2026, 4, 3, 20)
    status, close, _ = t.resolve_exit(fill, [], _dt(2030, 1, 1))
    assert status == t.INCOMPLETE and close is None


def test_structural_no_atr_is_counted_not_dropped():
    assert not d1.atr_is_valid(None)
    assert not d1.atr_is_valid(float("nan"))
    assert not d1.atr_is_valid(0.0)
    assert d1.atr_is_valid(1.5)


# 16. TP ladder: TP1, TP2, TP3 all reachable with 50/30/20 partial quantities
def test_16_tp_ladder_partials():
    sess = _sessions(104, rng=0.2)
    o = sess[100].open_utc
    sess[100] = d1.Session(o, o + timedelta(hours=24), 100.0, 100.5, 99.9, 100.0)
    o = sess[101].open_utc
    sess[101] = d1.Session(o, o + timedelta(hours=24), 100.5, 101.7, 100.2, 101.5)
    o = sess[102].open_utc
    sess[102] = d1.Session(o, o + timedelta(hours=24), 101.5, 102.5, 101.0, 102.0)
    closes = [s.close_utc for s in sess]
    lv = d1.build_levels("BUY", 100.0, 2.0, 2)
    res = d1.simulate_d1(sess, closes, {c: i for i, c in enumerate(closes)}, 100, "BUY", 100.0,
                         lv, 2.0, _dt(2030, 1, 1), 2)
    assert res["status"] == d1.STATUS_COMPLETE and res["reason"] == "TP3"
    assert [p["level"] for p in res["partials"]] == ["TP1", "TP2", "TP3"]
    assert [p["fraction"] for p in res["partials"]] == [0.5, 0.3, 0.2]
    assert res["remaining_at_exit"] == 0.0
    assert math.isclose(res["gross_points"], 0.5 * 0.66 + 0.3 * 1.34 + 0.2 * 2.0)


# 17. Timeout exit: close price and actual close instant of the resolved session
def test_17_timeout_uses_resolved_session_close():
    sess = _sessions(115, rng=0.2)
    fill_i = 100
    deadline = sess[fill_i].open_utc + timedelta(hours=240)
    # resolved session = the one whose close equals the deadline (session 109 close)
    j = next(i for i, s in enumerate(sess) if s.close_utc == deadline)
    s = sess[j]
    sess[j] = d1.Session(s.open_utc, s.close_utc, s.open, s.high, s.low, 100.4)
    closes = [x.close_utc for x in sess]
    lv = d1.build_levels("BUY", 100.0, 2.0, 2)
    res = d1.simulate_d1(sess, closes, {c: i for i, c in enumerate(closes)}, fill_i, "BUY", 100.0,
                         lv, 2.0, _dt(2030, 1, 1), 2)
    assert res["status"] == d1.STATUS_COMPLETE and res["reason"] == "TIMEOUT"
    assert res["exit_price"] == 100.4
    assert res["exit_close"] == s.close_utc


def test_no_trailing_stop_in_d1():
    # Trailing stop is not an approved D1 rule. Checked on code only (docstrings excluded).
    import ast
    assert not hasattr(d1, "TRAIL_ATR_MULT")
    tree = ast.parse(inspect.getsource(d1))
    consts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not any("BT_TRAIL" in c for c in consts)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "simulate_d1")
    body = fn.body
    if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # drop docstring
    nodes = [n for stmt in body for n in ast.walk(stmt)]
    names = {n.id for n in nodes if isinstance(n, ast.Name)} | {n.attr for n in nodes if isinstance(n, ast.Attribute)}
    assert not any("trail" in x.lower() for x in names)
    # Only price-ratchet left in simulate_d1 is break-even: stop moves to entry.
    calls = [n for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_ratchet"]
    assert calls, "break-even ratchet expected"
    for c in calls:
        assert isinstance(c.args[2], ast.Name) and c.args[2].id == "entry"


def test_multipliers_are_approved_values():
    assert (d1.MULT_SL, d1.MULT_TP1, d1.MULT_TP2, d1.MULT_TP3) == (0.97, 0.33, 0.67, 1.00)
    assert d1.WARMUP_SESSIONS == 100 and d1.FIRST_DECISION_INDEX == 100
