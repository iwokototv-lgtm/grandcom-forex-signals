"""
Default-off D1 primary-timeframe research/backtest path.

Research only. Not imported by the H1/H4 path, not wired into live signal
generation, not enabled by default. Pure functions over caller-supplied D1
sessions and decision records (signal generation is NOT re-implemented here).

Historical approximation, not exact production replay.
MTF inputs sourced from local CSVs, not live TwelveData responses.

Design: /session/update-d1-design-v4-draft.md (sections 0-9), as corrected by
the round-2 rulings (partials, ambiguity, no_signal, Arm A/Arm B draw scope,
BT_BE_R, timeout exit price).
"""
from __future__ import annotations

import math
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

import backtest_validation as _bv
import d1_timeout as _t

# ---------------------------------------------------------------------------
# Constants (approved; not tuned)
# ---------------------------------------------------------------------------
WARMUP_SESSIONS = 100                   # approved: 100 complete D1 sessions
FIRST_DECISION_INDEX = WARMUP_SESSIONS  # zero-based index 100 (101st row)
ATR_PERIOD = 14                         # Wilder ATR(14), D1 sessions
MULT_SL = 0.97
MULT_TP1 = 0.33
MULT_TP2 = 0.67
MULT_TP3 = 1.00
TIMEFRAME_TOKEN = "1D"

# H4 partial-fill quantities (backtest_production_signal.py PARTIAL_SIZES, L145-149).
PARTIAL_TP1 = 0.50
PARTIAL_TP2 = 0.30
PARTIAL_TP3 = 0.20


def _env_float(name: str) -> Optional[float]:
    """Copy of the H4 helper (backtest_production_signal.py L159-166). Duplicated so
    the H4 module is not imported or changed."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


# Break-even trigger in ATR multiples. BT_BE_R via the existing config mechanism,
# default 0.5 (H4 BE_ACTIVATION_R, L248). Read once at import, as H4 does.
BE_ACTIVATION_R = _env_float("BT_BE_R") or 0.5

# Decision categories (partition; each decision in exactly one)
STRUCTURAL_OUTSIDE = "structural_outside_interval"
STRUCTURAL_NO_NEXT = "structural_no_next_session"
STRUCTURAL_BEYOND_END = "structural_beyond_end"
STRUCTURAL_NO_ATR = "structural_no_atr"
NO_SIGNAL = "no_signal"
GATE2_REJECTED = "gate2_rejected"
BLOCKED_OPEN = "blocked_open_trade"
BLOCKED_UNRESOLVED = "blocked_unresolved"
PIP_FAILED = "pip_failed"
EXECUTED_COMPLETED = "executed_completed"
EXECUTED_INCOMPLETE = "executed_incomplete"
EXECUTED_AMBIGUOUS = "executed_ambiguous"

STATUS_COMPLETE = _t.COMPLETE
STATUS_INCOMPLETE = _t.INCOMPLETE
STATUS_AMBIGUOUS = "AMBIGUOUS"

ARM_A = _bv.ARM_A
ARM_B = _bv.ARM_B

PERFORMANCE_PERIODS = (_bv.PERIOD_TRAIN, _bv.PERIOD_VALIDATION, _bv.PERIOD_OOS)


@dataclass(frozen=True)
class Session:
    """One complete D1 session (Sydney 07:00 open to next-day 07:00 close)."""
    open_utc: datetime
    close_utc: datetime
    open: float
    high: float
    low: float
    close: float


# ---------------------------------------------------------------------------
# ATR and levels
# ---------------------------------------------------------------------------
def wilder_atr(sessions: Sequence[Session], period: int = ATR_PERIOD) -> List[Optional[float]]:
    """Wilder ATR aligned to sessions. Same algorithm as H4 _compute_atr_series
    (backtest_production_signal.py L680), reimplemented here so H4 is untouched.
    Entries before the first full window are None."""
    n = len(sessions)
    out: List[Optional[float]] = [None] * n
    if n < period:
        return out
    tr = [0.0] * n
    tr[0] = sessions[0].high - sessions[0].low
    for i in range(1, n):
        h, l, pc = sessions[i].high, sessions[i].low, sessions[i - 1].close
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
    prev = sum(tr[:period]) / period
    out[period - 1] = prev
    for i in range(period, n):
        prev = (prev * (period - 1) + tr[i]) / period
        out[i] = prev
    return out


def atr_is_valid(atr: Optional[float]) -> bool:
    """Invalid ATR (None, NaN or <= 0) is counted as structural_no_atr."""
    return atr is not None and not math.isnan(atr) and atr > 0


def build_levels(side: str, entry: float, atr: float, decimals: int) -> Tuple[float, float, float, float]:
    """(sl, tp1, tp2, tp3). BUY: sl below entry, targets above. SELL mirrored.
    Rounded to the caller's cfg decimals, as in H4 strategy levels."""
    sign = 1.0 if side == "BUY" else -1.0
    sl = entry - sign * atr * MULT_SL
    tp1 = entry + sign * atr * MULT_TP1
    tp2 = entry + sign * atr * MULT_TP2
    tp3 = entry + sign * atr * MULT_TP3
    return (round(sl, decimals), round(tp1, decimals), round(tp2, decimals), round(tp3, decimals))


def be_trigger_price(side: str, entry: float, atr: float) -> float:
    return entry + BE_ACTIVATION_R * atr if side == "BUY" else entry - BE_ACTIVATION_R * atr


def _ratchet(side: str, stop: float, candidate: float) -> float:
    """Stop only moves in the trade's favour."""
    return max(stop, candidate) if side == "BUY" else min(stop, candidate)


# ---------------------------------------------------------------------------
# D1 simulator (separate from H1/H4)
# ---------------------------------------------------------------------------
def _result(status: str, reason: Optional[str], close: Optional[datetime], price: Optional[float],
            side: str, entry: float, partial_pts: float, remaining: float,
            partials: List[Dict[str, object]], cost_per_unit: float) -> Dict[str, object]:
    """Exit record. gross/net are None unless a final exit price exists.
    gross = partial points + remaining fraction x move to the final exit price, per unit.
    net = gross - cost_per_unit, charged once per trade (H4 pattern)."""
    if price is None:
        gross = net = None
    else:
        sign = 1.0 if side == "BUY" else -1.0
        gross = partial_pts + remaining * (price - entry) * sign
        net = gross - cost_per_unit
    return {
        "status": status,
        "reason": reason,
        "exit_close": close,
        "exit_price": price,
        "partials": list(partials),
        "remaining_at_exit": remaining,
        "gross_points": gross,
        "net_points": net,
    }


def simulate_d1(sessions: Sequence[Session], closes: Sequence[datetime],
                close_index: Dict[datetime, int], entry_idx: int,
                side: str, entry: float, levels: Tuple[float, float, float, float],
                atr: float, end_utc: datetime, decimals: int,
                cost_per_unit: float = 0.0) -> Dict[str, object]:
    """Walk D1 sessions from the entry session (its high/low may trigger exits).

    Per session, in this order:
      0. Pending break-even (set by the previous session) applies: stop ratchets to entry.
      1. Stop check at stop_fill_price (gap fills at the open). Reason BE_EXIT if break-even
         is active, else LOSS_SL. Closes the remaining position.
      2. Break-even trigger (BT_BE_R x ATR) touched, while not yet active or pending:
         if the entry price is also touched in this session -> AMBIGUOUS (no exit price,
         no exit time, nothing invented). Otherwise break-even becomes pending for the next session.
      3. Targets in order TP1 (50%), TP2 (30%), TP3 (20%), each at its target price
         (gap-through fills at the target). Each level fills only after the previous one.
         TP1 also arms break-even (pending). TP3 closes the trade (COMPLETE, reason TP3).
      4. No trailing stop. The stop moves only to break-even.
    Timeout: the horizon is resolve_exit's close for COMPLETE, or the deadline for INCOMPLETE.
    COMPLETE timeout exits the remainder at that resolved session's close, with its close
    instant recorded. INCOMPLETE leaves the trade unresolved with no exit.
    Sessions after the horizon are not walked. Beyond-END is rejected upstream.
    """
    fill_utc = sessions[entry_idx].open_utc
    status, horizon, _dev = _t.resolve_exit(fill_utc, closes, end_utc)
    if status == _t.INELIGIBLE_BEYOND_END:
        raise ValueError("beyond-END trade must be classified structural before simulation")
    horizon_close = horizon if status == _t.COMPLETE else _t.deadline_for(fill_utc)

    sign = 1.0 if side == "BUY" else -1.0
    sl, tp1, tp2, tp3 = levels
    targets = (("TP1", tp1, PARTIAL_TP1), ("TP2", tp2, PARTIAL_TP2), ("TP3", tp3, PARTIAL_TP3))
    be_price = be_trigger_price(side, entry, atr)

    stop = sl
    remaining = 1.0
    partial_pts = 0.0
    partials: List[Dict[str, object]] = []
    filled = 0                # number of TP levels already filled (0..3)
    be_active = False
    be_pending = False

    def _res(st, reason, close, price, rem=remaining):
        return _result(st, reason, close, price, side, entry, partial_pts, rem, partials, cost_per_unit)

    for i in range(entry_idx, len(sessions)):
        s = sessions[i]
        if s.close_utc > horizon_close:
            break
        # 0. pending break-even applies
        if be_pending:
            stop = _ratchet(side, stop, entry)
            be_active = True
            be_pending = False
        # 1. stop
        stop_hit = (s.low <= stop) if side == "BUY" else (s.high >= stop)
        if stop_hit:
            price = _bv.stop_fill_price(side, stop, s.open, s.low, s.high)
            return _res(STATUS_COMPLETE, "BE_EXIT" if be_active else "LOSS_SL", s.close_utc, price)
        # 2. break-even trigger
        if not be_active and not be_pending:
            trig = (s.high >= be_price) if side == "BUY" else (s.low <= be_price)
            if trig:
                entry_touched = (s.low <= entry) if side == "BUY" else (s.high >= entry)
                if entry_touched:
                    return _res(STATUS_AMBIGUOUS, None, None, None)
                be_pending = True
        # 3. targets, sequential ladder
        for k, (name, price, frac) in enumerate(targets):
            if filled != k:
                continue
            hit = (s.high >= price) if side == "BUY" else (s.low <= price)
            if not hit:
                break
            partial_pts += frac * (price - entry) * sign
            remaining -= frac
            partials.append({"level": name, "price": price, "fraction": frac, "close": s.close_utc})
            filled = k + 1
            if k == 0 and not be_active:
                be_pending = True
            if k == 2:
                return _res(STATUS_COMPLETE, "TP3", s.close_utc, price, rem=0.0)

    if status == _t.COMPLETE:
        idx = close_index[horizon_close]
        return _res(STATUS_COMPLETE, "TIMEOUT", horizon_close, sessions[idx].close)
    return _res(STATUS_INCOMPLETE, None, None, None)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def classify_outcome(decision_close: datetime, status: str, exit_close: Optional[datetime]) -> str:
    """COMPLETE trades: classify by decision and final-fill exit timestamps.
    INCOMPLETE/AMBIGUOUS: reporting category by decision period (no exit)."""
    if status == STATUS_COMPLETE:
        return _bv.classify_trade_ts(decision_close, exit_close)
    return _bv.decision_period(decision_close)


def _structural(decision_close: datetime, period: str, sessions_opens: Sequence[datetime],
                atr: Optional[float], end_utc: datetime):
    """(category, entry_session_open). Category is None when the decision is structurally eligible."""
    if period == _bv.PURGE_OUTSIDE or decision_close >= end_utc:
        return STRUCTURAL_OUTSIDE, None
    entry_open = _t.next_entry_open(decision_close, sessions_opens)
    if entry_open is None:
        return STRUCTURAL_NO_NEXT, None
    if _t.deadline_for(entry_open) > end_utc:
        return STRUCTURAL_BEYOND_END, None
    if not atr_is_valid(atr):
        return STRUCTURAL_NO_ATR, None
    return None, entry_open


# ---------------------------------------------------------------------------
# Decision loop: strategy, Arm A, Arm B
# ---------------------------------------------------------------------------
_EXEC_KEY = {STATUS_COMPLETE: "executed_completed",
             STATUS_INCOMPLETE: "executed_incomplete",
             STATUS_AMBIGUOUS: "executed_ambiguous"}


def run_d1(sessions: Sequence[Session], decisions: Sequence[Dict[str, object]], *,
           instrument: str, pip_value: float, decimals: int,
           master_seeds: Sequence[int] = range(_bv.RANDOM_MASTER_SEEDS),
           end_utc: Optional[datetime] = None,
           cost_per_unit: float = 0.0) -> Dict[str, object]:
    """Run the D1 strategy, Arm A and Arm B over caller-supplied decisions.

    decisions: list of dicts with decision_index (int, index into sessions),
               signal ("BUY"/"SELL"/"NEUTRAL"), confidence (float).
    Strategy, Arm A and Arm B states are independent. Arm A never reads strategy state.
    Arm B reads only gate2 and strat_open on each frozen record.

    Arm A draws once per seed at every structurally eligible decision, in any period
    (embargo and unscored included), and keeps drawing while its own trade is unresolved.
    Only completed trades whose decision and exit both fall in a performance period are
    counted (completed_scored); the rest of the completed trades are completed_excluded.

    Arm B: the frozen list is _bv.arm_b_frozen(records). Frozen records outside the
    performance periods (embargo) are counted as unscored: no draw, no simulation.
    Scored frozen records draw once per seed from a per-(seed, period) stream.
    """
    end = end_utc or _bv.INTERVAL_END_UTC
    seeds = list(master_seeds)
    closes = [s.close_utc for s in sessions]
    close_index = {c: i for i, c in enumerate(closes)}
    opens = [s.open_utc for s in sessions]
    open_index = {s.open_utc: i for i, s in enumerate(sessions)}
    atrs = wilder_atr(sessions)

    counts: Counter = Counter()
    strat = {"last_exit": None, "unresolved": False}
    strat_trades: List[Dict[str, object]] = []
    a_state = {seed: {"last_exit": None, "unresolved": False} for seed in seeds}
    a_counts: Dict[int, Counter] = {seed: Counter() for seed in seeds}
    a_streams: Dict[Tuple[int, str], object] = {}
    records: List[Dict[str, object]] = []

    for dec in sorted(decisions, key=lambda r: int(r["decision_index"])):
        di = int(dec["decision_index"])
        if di < FIRST_DECISION_INDEX:
            raise ValueError("decision before warm-up index 100")
        d = sessions[di].close_utc
        period = _bv.decision_period(d)
        atr = atrs[di]
        cat, entry_open = _structural(d, period, opens, atr, end)
        if cat is not None:
            counts[cat] += 1
            continue
        entry_idx = open_index[entry_open]
        entry = sessions[entry_idx].open
        sig = str(dec["signal"])
        is_trade_signal = sig in ("BUY", "SELL")
        gate2 = is_trade_signal and _bv.gate2_accepts(sig, float(dec["confidence"]))
        blocked_unres = strat["unresolved"]
        blocked_open = strat["last_exit"] is not None and d <= strat["last_exit"]
        strat_open = blocked_unres or blocked_open
        records.append({"idx": di, "dt": d, "period": period, "gate2": gate2,
                        "strat_open": strat_open, "entry_idx": entry_idx, "atr": atr})

        # Strategy: exactly one category per decision
        if not is_trade_signal:
            counts[NO_SIGNAL] += 1
        elif not gate2:
            counts[GATE2_REJECTED] += 1
        elif blocked_unres:
            counts[BLOCKED_UNRESOLVED] += 1
        elif blocked_open:
            counts[BLOCKED_OPEN] += 1
        else:
            lv = build_levels(sig, entry, atr, decimals)
            if not _bv.pip_ok(entry, lv[0], pip_value):
                counts[PIP_FAILED] += 1
            else:
                res = simulate_d1(sessions, closes, close_index, entry_idx, sig, entry, lv, atr, end,
                                  decimals, cost_per_unit)
                st = res["status"]
                if st == STATUS_COMPLETE:
                    strat["last_exit"] = res["exit_close"]
                elif st == STATUS_INCOMPLETE:
                    strat["unresolved"] = True
                else:
                    strat["unresolved"] = True
                counts[_EXEC_KEY[st]] += 1
                cls = classify_outcome(d, st, res["exit_close"])
                strat_trades.append({"decision_close": d, "fill_utc": sessions[entry_idx].open_utc,
                                     "side": sig, "status": st, "reason": res["reason"],
                                     "exit_close": res["exit_close"], "exit_price": res["exit_price"],
                                     "gross_points": res["gross_points"], "net_points": res["net_points"],
                                     "partials": res["partials"], "period": cls,
                                     "counted": st == STATUS_COMPLETE and cls in PERFORMANCE_PERIODS})

        # Arm A: draw at every structurally eligible decision (any period), every seed
        for seed in seeds:
            key = (seed, period)
            if key not in a_streams:
                a_streams[key] = _bv.make_stream(seed, ARM_A, instrument, TIMEFRAME_TOKEN, period)
            u = a_streams[key].random()
            A = a_state[seed]
            c = a_counts[seed]
            c["draws"] += 1
            if A["unresolved"]:
                c["blocked_unresolved"] += 1
            elif A["last_exit"] is not None and d <= A["last_exit"]:
                c["blocked_open"] += 1
            else:
                side = _bv.draw_direction(u)
                lv = build_levels(side, entry, atr, decimals)
                if not _bv.pip_ok(entry, lv[0], pip_value):
                    c["pip_failed"] += 1
                    continue
                res = simulate_d1(sessions, closes, close_index, entry_idx, side, entry, lv, atr, end,
                                  decimals, cost_per_unit)
                st = res["status"]
                if st == STATUS_COMPLETE:
                    A["last_exit"] = res["exit_close"]
                    cls = classify_outcome(d, st, res["exit_close"])
                    c["completed_scored" if cls in PERFORMANCE_PERIODS else "completed_excluded"] += 1
                elif st == STATUS_INCOMPLETE:
                    A["unresolved"] = True
                else:
                    A["unresolved"] = True
                c[_EXEC_KEY[st]] += 1

    # Arm B: frozen list; scored records only
    frozen = _bv.arm_b_frozen(records)
    b_counts: Dict[int, Counter] = {seed: Counter() for seed in seeds}
    b_streams: Dict[Tuple[int, str], object] = {}
    for seed in seeds:
        c = b_counts[seed]
        c["frozen"] = len(frozen)
        for r in frozen:
            if r["period"] not in PERFORMANCE_PERIODS:
                c["unscored"] += 1
                continue
            key = (seed, r["period"])
            if key not in b_streams:
                b_streams[key] = _bv.make_stream(seed, ARM_B, instrument, TIMEFRAME_TOKEN, r["period"])
            side = _bv.draw_direction(b_streams[key].random())
            sess_i = r["entry_idx"]
            entry = sessions[sess_i].open
            lv = build_levels(side, entry, r["atr"], decimals)
            if not _bv.pip_ok(entry, lv[0], pip_value):
                c["unexecutable_pip"] += 1
                continue
            res = simulate_d1(sessions, closes, close_index, sess_i, side, entry, lv, r["atr"], end,
                              decimals, cost_per_unit)
            st = res["status"]
            c[_EXEC_KEY[st]] += 1
            if st == STATUS_COMPLETE:
                cls = classify_outcome(r["dt"], st, res["exit_close"])
                c["completed_scored" if cls in PERFORMANCE_PERIODS else "completed_excluded"] += 1

    frozen_hashes: Dict[str, str] = {}
    for p in sorted({r["period"] for r in frozen}):
        recs = [{"idx": r["idx"], "dt": r["dt"]} for r in frozen if r["period"] == p]
        frozen_hashes[p] = _bv.bar_list_sha256(instrument, TIMEFRAME_TOKEN, "frozen_B", p, recs)

    return {
        "decisions_total": len(decisions),
        "strategy_counts": dict(counts),
        "strategy_trades": strat_trades,
        "arm_a_counts": {seed: dict(c) for seed, c in a_counts.items()},
        "arm_b_counts": {seed: dict(c) for seed, c in b_counts.items()},
        "frozen_records": frozen,
        "frozen_hashes": frozen_hashes,
    }


# ---------------------------------------------------------------------------
# Reconciliation checks (design section 7, plus round-2 categories)
# ---------------------------------------------------------------------------
STRUCTURAL_CATEGORIES = (STRUCTURAL_OUTSIDE, STRUCTURAL_NO_NEXT, STRUCTURAL_BEYOND_END, STRUCTURAL_NO_ATR)
PARTITION_CATEGORIES = STRUCTURAL_CATEGORIES + (
    NO_SIGNAL, GATE2_REJECTED, BLOCKED_OPEN, BLOCKED_UNRESOLVED, PIP_FAILED,
    EXECUTED_COMPLETED, EXECUTED_INCOMPLETE, EXECUTED_AMBIGUOUS,
)
_EXECUTED_KEYS = ("executed_completed", "executed_incomplete", "executed_ambiguous")


def reconcile(result: Dict[str, object]) -> List[str]:
    """Return a list of failed checks (empty list = all pass)."""
    failures: List[str] = []
    sc = result["strategy_counts"]
    total = result["decisions_total"]
    part = sum(sc.get(k, 0) for k in PARTITION_CATEGORIES)
    if part != total:
        failures.append(f"partition: {part} != decisions_total {total}")
    executed = sum(sc.get(k, 0) for k in _EXECUTED_KEYS)
    trades = result["strategy_trades"]
    if len(trades) != executed:
        failures.append(f"executed {executed} != strategy_trades {len(trades)}")
    n_counted = sum(1 for t in trades if t["counted"])
    n_completed = sc.get(EXECUTED_COMPLETED, 0)
    if n_counted > n_completed:
        failures.append(f"counted trades {n_counted} > completed {n_completed}")

    for seed, c in result["arm_a_counts"].items():
        s = (c.get("blocked_open", 0) + c.get("blocked_unresolved", 0) + c.get("pip_failed", 0)
             + sum(c.get(k, 0) for k in _EXECUTED_KEYS))
        if s != c.get("draws", 0):
            failures.append(f"arm A seed {seed}: draws {c.get('draws', 0)} != categories {s}")
        comp = c.get("completed_scored", 0) + c.get("completed_excluded", 0)
        if comp != c.get("executed_completed", 0):
            failures.append(f"arm A seed {seed}: completed split {comp} != executed_completed")

    for seed, c in result["arm_b_counts"].items():
        s = (c.get("unscored", 0) + c.get("unexecutable_pip", 0)
             + sum(c.get(k, 0) for k in _EXECUTED_KEYS))
        if s != c.get("frozen", 0):
            failures.append(f"arm B seed {seed}: frozen {c.get('frozen', 0)} != categories {s}")
        comp = c.get("completed_scored", 0) + c.get("completed_excluded", 0)
        if comp != c.get("executed_completed", 0):
            failures.append(f"arm B seed {seed}: completed split {comp} != executed_completed")
    return failures
