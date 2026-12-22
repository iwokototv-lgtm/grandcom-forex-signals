"""
backtest_validation.py — pure, testable rules for the production backtest harness.

Nothing in this module touches the network, the engine, or the filesystem.
backtest_production_signal.py imports these rules so the research harness and
its tests share one implementation.

Sections
--------
1. Production confidence gates (gate 2 decides trades; gate 1 is a label).
2. Lookahead: close-time masking and H1/H4 boundaries.
3. Execution: next-bar-open entry, costs on both sides, gap-aware stops.
4. Portfolio: concurrency cap with rejection counts.
5. Out-of-sample: purge/embargo and rolling windows with the pre-registered rule.
6. Attribution: explicit reason tags per trade.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from d1_session import d1_close_utc
from fx_conversion import EurUsdH1Series, FxError, FxInvalid, FX_INVALID, usd_to_eur

# Same string as fx_audit_writer.STATUS_FATAL_EXIT; kept local so this module has no writer import.
FX_FATAL_STATUS = "FAILED_FX_FATAL"

# ─────────────────────────────────────────────────────────────────────────────
# 1. Production confidence gates
# ─────────────────────────────────────────────────────────────────────────────

# Gate 2 — the trade decision. Mirrors gold_server_v3.py L89 and L1358:
#   MIN_CONFIDENCE = int(os.environ.get("MIN_CONFIDENCE", "60"))
#   if confidence < MIN_CONFIDENCE: reject
PROD_GATE2_DEFAULT = 60

# Hybrid engine keeps a BUY/SELL signal even below gate 1 when confidence >= 50
# (ml_engine/hybrid_portfolio_system_v3.py L1445). Below 50 the signal is NEUTRAL.
HYBRID_SIGNAL_FLOOR = 50.0


def production_min_confidence() -> float:
    """Gate 2 threshold as production reads it (env MIN_CONFIDENCE, default 60)."""
    return float(int(os.environ.get("MIN_CONFIDENCE", str(PROD_GATE2_DEFAULT))))


def gate2_accepts(signal: str, confidence_pct: float, min_conf: Optional[float] = None) -> bool:
    """
    True when production would act on this signal.

    Reproduces gold_server_v3: NEUTRAL or unknown is rejected; BUY/SELL is
    rejected when confidence < MIN_CONFIDENCE. Boundary: 60.0 is accepted,
    59.9 is rejected.
    """
    if signal not in ("BUY", "SELL"):
        return False
    threshold = production_min_confidence() if min_conf is None else float(min_conf)
    return float(confidence_pct) >= threshold


def gate1_quality_label(confidence_pct: float, gate1: float = 75.0, max_conf: float = 99.0) -> str:
    """
    Informational label only (hybrid L1434-1437). Does NOT decide trades.
    Returns "meets" when gate 1 would be met, otherwise "below".
    """
    return "meets" if gate1 <= float(confidence_pct) <= max_conf else "below"


# ─────────────────────────────────────────────────────────────────────────────
# 2. Lookahead: close-time masking
# ─────────────────────────────────────────────────────────────────────────────

_TF_MINUTES = {"1h": 60, "4h": 240, "1day": 1440, "daily": 1440}


def bar_close_time(bar_open: datetime, timeframe: str) -> datetime:
    """Close time of a bar opened at *bar_open* (UTC).

    D1 uses the Sydney session close (07:00 Sydney on label+1, see d1_session).
    Other timeframes use open + duration.
    """
    if bar_open.tzinfo is None:
        bar_open = bar_open.replace(tzinfo=timezone.utc)
    if timeframe.lower() in ("1day", "daily"):
        return d1_close_utc(bar_open)
    return bar_open + timedelta(minutes=_TF_MINUTES[timeframe.lower()])


# UTC 4H grid for correlation feeds (EUR/USD, GBP/USD, USD/JPY). Provisional: corroborated
# only by 6 bars per pair on 2026-12-14/15 and the candle_utils.py docstring.
CORR_4H_GRID_HOURS = frozenset({0, 4, 8, 12, 16, 20})


def _on_corr_4h_grid(bar_open: datetime) -> bool:
    """True only for a UTC 4H open on the grid, with no minutes or seconds."""
    return (bar_open.hour in CORR_4H_GRID_HOURS and bar_open.minute == 0
            and bar_open.second == 0 and bar_open.microsecond == 0)


def correlation_mask_report(corr_open_times: Sequence[datetime], decision_close: datetime,
                            corr_timeframe: str = "4h") -> Tuple[List[bool], int]:
    """
    Which correlation bars are FULLY CLOSED at the decision time, plus a count of
    bars rejected for being off the UTC grid.

    A correlation bar (labelled by its OPEN time, UTC) is usable iff
        open + duration(corr_timeframe) <= decision_close
    i.e. its close is at or before the decision bar's close. A bar closing exactly at
    decision_close is usable; one closing 1 second later is not.

    For corr_timeframe "4h" the open must also sit on the UTC grid 00/04/08/12/16/20
    with no minutes or seconds. Off-grid bars are rejected (never rounded or shifted)
    and counted in the second return value. 1h behaviour is unchanged.

    Fail-safe: a naive (timezone-less) timestamp raises ValueError rather than being
    assumed to be UTC, because an unlabelled timestamp is the case that can silently
    shift a forming bar into the past.
    """
    if decision_close.tzinfo is None:
        raise ValueError("decision_close is naive; refusing to guess its timezone")
    is_4h = corr_timeframe.lower() == "4h"
    mask: List[bool] = []
    rejected_off_grid = 0
    for o in corr_open_times:
        if o.tzinfo is None:
            raise ValueError(f"naive correlation timestamp {o!r}; refusing to guess its timezone")
        if is_4h and not _on_corr_4h_grid(o):
            rejected_off_grid += 1
            mask.append(False)
            continue
        mask.append(bar_close_time(o, corr_timeframe) <= decision_close)
    return mask, rejected_off_grid


def correlation_mask(corr_open_times: Sequence[datetime], decision_close: datetime,
                     corr_timeframe: str = "4h") -> List[bool]:
    """Mask only; see correlation_mask_report for the rule and the off-grid count."""
    mask, _ = correlation_mask_report(corr_open_times, decision_close, corr_timeframe)
    return mask


def closed_bar_count(bar_opens: Sequence[datetime], timeframe: str, decision_time: datetime) -> int:
    """
    Number of leading bars that were FULLY CLOSED at *decision_time*.

    A bar is usable only when its close time is <= decision_time. Using open
    time (the old mask) would admit a 4H bar that opened 3h59m before the
    decision and closes after it.
    """
    if decision_time.tzinfo is None:
        decision_time = decision_time.replace(tzinfo=timezone.utc)
    n = 0
    for o in bar_opens:
        if bar_close_time(o, timeframe) <= decision_time:
            n += 1
        else:
            break
    return n


def decision_time_for_4h(bar_open: datetime) -> datetime:
    """
    The moment a signal computed on the 4H bar opened at *bar_open* becomes
    known: that bar's close, i.e. the open of the next 4H bar. Signals may
    only use bars whose close is <= this time.
    """
    return bar_close_time(bar_open, "4h")


# ─────────────────────────────────────────────────────────────────────────────
# 3. Execution model
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CostModel:
    """Costs in price units. Spread is the full bid-ask spread; half is paid per side."""
    spread: float
    commission: float  # per side, price units
    slippage: float    # per side, adverse, price units

    # entry_price / exit_price return the FILL PRICE ONLY: half spread + slippage.
    # Commission is NOT in the fill price; it is a separate per-side cash cost.
    # The ledger charges spread + slippage + commission via per_side(), so
    # per_side() == |entry_price - raw| + commission (see tests).

    def entry_price(self, side: str, raw: float) -> float:
        """Adverse fill on entry (spread + slippage, no commission): buy pays up, sell hits down."""
        adj = self.spread / 2.0 + self.slippage
        return raw + adj if side == "BUY" else raw - adj

    def exit_price(self, side: str, raw: float) -> float:
        """Adverse fill on exit: closing a BUY sells down, closing a SELL buys up."""
        adj = self.spread / 2.0 + self.slippage
        return raw - adj if side == "BUY" else raw + adj

    def per_side(self) -> Tuple[float, float]:
        """(entry, exit) cost per unit, price units. Each side pays half spread, slippage and commission."""
        side = self.spread / 2.0 + self.slippage + self.commission
        return side, side

    def round_trip_cost(self) -> float:
        """Total cost per unit for one round trip, price units (spread + 2x slippage + 2x commission)."""
        return self.spread + 2 * self.slippage + 2 * self.commission


def stop_fill_price(side: str, stop: float, bar_open: float, bar_low: float, bar_high: float) -> float:
    """
    Fill price when a stop is hit.

    If the bar gaps through the stop at the open, the fill is the open (worse
    than the stop). Otherwise the fill is the stop. Adverse slippage is applied
    by the caller via CostModel.exit_price.
    """
    if side == "BUY":
        # Long stop triggers when low <= stop.
        return min(bar_open, stop) if bar_open <= stop else stop
    # Short stop triggers when high >= stop.
    return max(bar_open, stop) if bar_open >= stop else stop


def target_hit_first(side: str, stop: float, target: float, bar_open: float, bar_low: float, bar_high: float) -> Optional[str]:
    """
    Conservative intrabar order: if a bar touches both stop and target, the
    stop is taken first. Returns "stop", "target" or None.
    """
    if side == "BUY":
        hit_stop = bar_low <= stop
        hit_tgt = bar_high >= target
    else:
        hit_stop = bar_high >= stop
        hit_tgt = bar_low <= target
    if hit_stop:
        return "stop"
    if hit_tgt:
        return "target"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# 4. Portfolio: concurrency cap
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class OpenPosition:
    entry_index: int
    exit_index: int
    side: str
    tag: str = ""


@dataclass
class PortfolioRejections:
    capacity: int = 0          # rejected because max concurrent positions reached
    counts: Dict[str, int] = field(default_factory=dict)

    def record(self, reason: str) -> None:
        self.counts[reason] = self.counts.get(reason, 0) + 1
        if reason == "CAPACITY":
            self.capacity += 1


def admit_with_cap(
    candidates: Iterable[OpenPosition],
    max_concurrent: int,
) -> tuple[List[OpenPosition], PortfolioRejections]:
    """
    Sequentially admit candidates (ordered by entry_index) subject to a
    maximum number of concurrently open positions. A candidate whose entry
    falls while `max_concurrent` earlier admitted positions are still open
    (exit_index >= its entry_index) is rejected with reason CAPACITY.
    """
    if max_concurrent < 1:
        raise ValueError("max_concurrent must be >= 1")
    admitted: List[OpenPosition] = []
    rej = PortfolioRejections()
    for c in sorted(candidates, key=lambda p: p.entry_index):
        open_now = [a for a in admitted if a.exit_index >= c.entry_index]
        if len(open_now) >= max_concurrent:
            rej.record("CAPACITY")
            continue
        admitted.append(c)
    return admitted, rej


# ─────────────────────────────────────────────────────────────────────────────
# 5. Out-of-sample: purge/embargo and rolling windows
# ─────────────────────────────────────────────────────────────────────────────

def purge_embargo_bars(max_trade_bars: int) -> int:
    """
    Gap, in bars, between the last training decision and the first test
    decision. Equal to the maximum trade duration so no training-period
    trade can still be open when the test period starts.
    """
    return int(max_trade_bars)


PURGE_KEEP_TRAIN = "train"
PURGE_KEEP_TEST = "test"
PURGE_BOUNDARY_OPEN = "boundary_open"
PURGE_EMBARGO = "embargo"
PURGE_EXIT_BEYOND_WINDOW = "exit_beyond_window"
PURGE_REASONS = (
    PURGE_KEEP_TRAIN, PURGE_KEEP_TEST, PURGE_BOUNDARY_OPEN,
    PURGE_EMBARGO, PURGE_EXIT_BEYOND_WINDOW,
)


def classify_trade(
    decision_index: int,
    exit_index: int,
    split_index: int,
    embargo: int,
    window_end: Optional[int] = None,
) -> str:
    """
    Assign one trade to a purge reason. Uses the trade's ACTUAL exit bar.

    Convention (bar indices into the 4H array):
      * decision bar d = candle_idx, the bar whose close produced the signal.
      * the trade occupies bars d+1 (entry, at its open) .. exit_index (settle bar, inclusive).
      * split_index S = first bar of the out-of-sample decision range before embargo.
      * embargo E = purge_embargo_bars(max trade duration).

    Returns one of PURGE_REASONS:
      d <  S and exit <  S-E  -> train (kept; fully closed before the embargo starts)
      d <  S and exit >= S-E  -> boundary_open (open at or across the boundary; dropped)
      S <= d <  S+E           -> embargo (decision inside the gap; dropped)
      d >= S+E, exit >= window_end (if given) -> exit_beyond_window (dropped; settles outside the window)
      d >= S+E                -> test (kept)
    """
    if exit_index is None:
        raise ValueError("trade has no exit bar; cannot purge")
    if exit_index < decision_index + 1:
        raise ValueError(f"exit {exit_index} precedes entry bar {decision_index + 1}")
    if decision_index < split_index:
        return PURGE_KEEP_TRAIN if exit_index < split_index - embargo else PURGE_BOUNDARY_OPEN
    if decision_index < split_index + embargo:
        return PURGE_EMBARGO
    if window_end is not None and exit_index >= window_end:
        return PURGE_EXIT_BEYOND_WINDOW
    return PURGE_KEEP_TEST


def simulate_checked(candidates, closes, bar_start: int, bar_end: int, *,
                     entry_open_utc=None, scheduled_close_utc=None, **caps) -> "PortfolioResult":
    """
    simulate_portfolio over [bar_start, bar_end) plus an accounting check.

    Every candidate whose entry bar lies in the window must end up either accepted
    or rejected (with a reason). Any other count means a candidate went missing, so
    this raises instead of reporting numbers that silently skip trades.
    """
    pr = simulate_portfolio(candidates, closes, bar_start=bar_start, bar_end=bar_end,
                            entry_open_utc=entry_open_utc, scheduled_close_utc=scheduled_close_utc, **caps)
    in_window = sum(1 for c in candidates if bar_start <= c.entry_index < bar_end)
    accounted = len(pr.accepted) + sum(pr.rejections.values())
    if accounted != in_window:
        raise RuntimeError(
            f"ledger accounting mismatch on [{bar_start},{bar_end}): "
            f"{in_window} candidates in window, {accounted} accepted+rejected"
        )
    return pr


def split_keep_mask(entry_index: Sequence[int], exit_index: Sequence[int], split_index: int, embargo: int):
    """
    Return (train_mask, test_mask) over trades.

    Delegates to classify_trade (decision bar = entry - 1, actual exit bar):
    Train: decision < split_index AND exit < split_index - embargo  (entry <= split_index).
    Test : decision >= split_index + embargo                        (entry >  split_index + embargo).
    Trades that straddle the boundary or fall inside the embargo are dropped
    from both sets and counted by the caller.
    """
    train, test = [], []
    for e, x in zip(entry_index, exit_index):
        # Same convention as classify_trade: decision bar = entry bar - 1.
        reason = classify_trade(int(e) - 1, int(x), split_index, embargo)
        train.append(reason == PURGE_KEEP_TRAIN)
        test.append(reason == PURGE_KEEP_TEST)
    return train, test


# ─────────────────────────────────────────────────────────────────────────────
# 5b. Elapsed-time embargo (spec section 5). Timestamp-based, all timeframes.
# ─────────────────────────────────────────────────────────────────────────────

EMBARGO_HOURS = 240
INTERVAL_START_UTC = datetime(2024, 1, 2, 0, 0, tzinfo=timezone.utc)
B1_UTC = datetime(2025, 7, 1, 0, 0, tzinfo=timezone.utc)    # train / validation
B2_UTC = datetime(2025, 10, 1, 0, 0, tzinfo=timezone.utc)   # validation / OOS
INTERVAL_END_UTC = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)  # exclusive; last second 2026-11-30 23:59:59

PERIOD_TRAIN = "train"
PERIOD_VALIDATION = "validation"
PERIOD_OOS = "oos"
PURGE_CROSSING = "crossing_excluded"
PURGE_OUTSIDE = "outside_interval"


def _utc_instant(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def embargo_start(boundary: datetime) -> datetime:
    """First instant of the embargo before *boundary*: boundary minus 240 elapsed hours."""
    return _utc_instant(boundary) - timedelta(hours=EMBARGO_HOURS)


def _period_bounds():
    return (
        (PERIOD_TRAIN, INTERVAL_START_UTC, B1_UTC),
        (PERIOD_VALIDATION, B1_UTC, B2_UTC),
        (PERIOD_OOS, B2_UTC, INTERVAL_END_UTC),
    )


def decision_period(decision_close: datetime) -> str:
    """
    Classify a decision bar by its scheduled close instant (UTC).

    Returns PURGE_EMBARGO when the close lies in [B-240h, B) for B1 or B2,
    PERIOD_TRAIN / PERIOD_VALIDATION / PERIOD_OOS for the half-open period
    [start, end) otherwise, or PURGE_OUTSIDE when the close is outside the interval.
    Embargo is checked first, so a close in the gap is never assigned to a period.
    """
    c = _utc_instant(decision_close)
    for boundary in (B1_UTC, B2_UTC):
        if embargo_start(boundary) <= c < boundary:
            return PURGE_EMBARGO
    for name, start, end in _period_bounds():
        if start <= c < end:
            return name
    return PURGE_OUTSIDE


def classify_trade_ts(decision_close: datetime, exit_close: datetime) -> str:
    """
    Assign one trade to a reason using elapsed-time boundaries.

    decision_close: scheduled close of the decision bar (its signal time).
    exit_close: close instant of the bar on which the final exit fill occurs.

    Returns:
      PURGE_EMBARGO      decision close in [B-240h, B) for B1 or B2 (never simulated).
      PURGE_OUTSIDE      decision close outside the interval.
      PURGE_KEEP_TRAIN   decision in train and final exit strictly before B1.
      PERIOD_VALIDATION  decision in validation and final exit strictly before B2.
      PURGE_KEEP_TEST    decision in OOS and final exit strictly before the interval end.
      PURGE_CROSSING     final exit at or after the period end (not truncated, not moved).
    """
    if exit_close is None:
        raise ValueError("trade has no exit instant; cannot classify")
    d = _utc_instant(decision_close)
    x = _utc_instant(exit_close)
    if x < d:
        raise ValueError(f"exit {x.isoformat()} precedes decision close {d.isoformat()}")
    period = decision_period(d)
    if period in (PURGE_EMBARGO, PURGE_OUTSIDE):
        return period
    end = {PERIOD_TRAIN: B1_UTC, PERIOD_VALIDATION: B2_UTC, PERIOD_OOS: INTERVAL_END_UTC}[period]
    if x >= end:
        return PURGE_CROSSING
    return {PERIOD_TRAIN: PURGE_KEEP_TRAIN, PERIOD_VALIDATION: PERIOD_VALIDATION, PERIOD_OOS: PURGE_KEEP_TEST}[period]


# ---------------------------------------------------------------------------
# 5c. Period bar windows and per-period sample status (Task 60)
# ---------------------------------------------------------------------------

# Spec section 14 floors. Enforced per period by period_sample_status.
SAMPLE_MIN_OOS_TRADES = 30       # profitability statement, counted OOS trades
SAMPLE_MIN_INTERVAL_TRADES = 100 # consistency statement, counted trades across the interval
SAMPLE_STATUS_OK = "OK"
SAMPLE_STATUS_INSUFFICIENT = "INSUFFICIENT_SAMPLE"


def period_index_windows(open_times, warmup_index: int) -> Dict[str, Tuple[int, int]]:
    """
    Bar-index windows [start, end) for train, validation and OOS.

    open_times: bar OPEN labels in ascending order (UTC). A bar belongs to the period
    whose boundary its open reaches. Production entries open at the decision close
    (= open of candle_idx + 1), so an entry index is inside the same window as its
    decision period. Train starts at warmup_index (the warm-up skip).
    """
    opens = [_utc_instant(t) for t in open_times]
    n = len(opens)
    i1 = next((i for i, t in enumerate(opens) if t >= B1_UTC), n)
    i2 = next((i for i, t in enumerate(opens) if t >= B2_UTC), n)
    return {
        PERIOD_TRAIN: (min(warmup_index, i1), i1),
        PERIOD_VALIDATION: (i1, i2),
        PERIOD_OOS: (i2, n),
    }


def period_sample_status(period: str, counted_trades: int, interval_counted_total: int,
                         bars: int) -> str:
    """
    Spec section 14 floors applied to one period.

    OOS needs SAMPLE_MIN_OOS_TRADES counted trades. The interval total (all periods)
    needs SAMPLE_MIN_INTERVAL_TRADES. A period with no bars is insufficient. Train and
    validation carry no per-period trade floor here; their floors are the interval total.
    """
    if bars <= 0:
        return SAMPLE_STATUS_INSUFFICIENT
    if interval_counted_total < SAMPLE_MIN_INTERVAL_TRADES:
        return SAMPLE_STATUS_INSUFFICIENT
    if period == PERIOD_OOS and counted_trades < SAMPLE_MIN_OOS_TRADES:
        return SAMPLE_STATUS_INSUFFICIENT
    return SAMPLE_STATUS_OK


def rolling_windows(n_bars: int, n_windows: int) -> List[tuple]:
    """Split [0, n_bars) into contiguous, non-overlapping windows as (start, end) pairs."""
    if n_windows < 1 or n_bars < 1:
        return []
    step = n_bars / n_windows
    return [(int(round(i * step)), int(round((i + 1) * step))) for i in range(n_windows)]


@dataclass
class WindowResult:
    start: int
    end: int
    trades: int
    strategy_profitable: bool
    beats_random: bool


PASS_MIN_TRADES = 10
PASS_MIN_WINDOWS = 6
PASS_PROFIT_SHARE = 0.60
PASS_RANDOM_SHARE = 0.70


def evaluate_pre_registered_rule(windows: Sequence[WindowResult]) -> Dict[str, object]:
    """
    Pre-registered pass rule. Only windows with >= PASS_MIN_TRADES count.
    PASS requires at least PASS_MIN_WINDOWS counted windows, profitable in
    >= 60% of them, and beating random in >= 70% of them.
    """
    counted = [w for w in windows if w.trades >= PASS_MIN_TRADES]
    n = len(counted)
    if n < PASS_MIN_WINDOWS:
        return {"counted": n, "verdict": "NOT_EVALUABLE",
                "profit_share": None, "random_share": None}
    profit_share = sum(w.strategy_profitable for w in counted) / n
    random_share = sum(w.beats_random for w in counted) / n
    passed = profit_share >= PASS_PROFIT_SHARE and random_share >= PASS_RANDOM_SHARE
    return {
        "counted": n,
        "verdict": "PASS" if passed else "FAIL",
        "profit_share": profit_share,
        "random_share": random_share,
    }


# ────────────────────────────────────────────────────────────────────────────────────────────────────
# 5d. Random-baseline keys, seeds and nearest-rank P95 (Task 63)
# ─────────────────────────────────────────────────────────────────────────────────────

RANDOM_MASTER_SEEDS = 200          # master seeds 0..199
P95_RANK_INDEX = 189               # nearest-rank P95 of 200 sorted values: rank 190 (1-based) = index 189
ARM_A = "A"
ARM_B = "B"


def rng_key(master_seed: int, arm: str, instrument: str, timeframe: str, period: str) -> str:
    """Per-stream key: master|arm|instrument|timeframe|period (methodology §6)."""
    return f"{master_seed}|{arm}|{instrument}|{timeframe}|{period}"


def stream_seed(key: str) -> int:
    """Full 256-bit SHA256 digest of the key as an integer (methodology §6)."""
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16)


def make_stream(master_seed: int, arm: str, instrument: str, timeframe: str, period: str) -> random.Random:
    """One independent generator per (master seed, arm, instrument, timeframe, period)."""
    return random.Random(stream_seed(rng_key(master_seed, arm, instrument, timeframe, period)))


def stream_digest(key: str) -> str:
    """Hex SHA256 digest of a stream key, recorded for reproducibility audit."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def draw_direction(u: float) -> str:
    """BUY if u < 0.5 else SELL (methodology §6 draw rule)."""
    return "BUY" if u < 0.5 else "SELL"


def arm_a_blocked(decision_idx: int, open_exit_idx: Optional[int]) -> bool:
    """Arm A's own open trade blocks a decision whose entry (decision_idx + 1) is not
    strictly after the open trade's inclusive exit bar (methodology §2b step 5)."""
    return open_exit_idx is not None and decision_idx + 1 <= open_exit_idx


def pip_ok(entry: float, sl_price: float, pip_value: float) -> bool:
    """Pip-distance execution constraint (Task 63): not an eligibility rule."""
    return abs(entry - sl_price) >= pip_value


def arm_a_eligible(period: str) -> bool:
    """Arm A draws only on decision bars in a scored period (train/validation/oos).

    Embargo, warm-up and outside-period bars are excluded upstream and never reach this.
    """
    return period in (PERIOD_TRAIN, PERIOD_VALIDATION, PERIOD_OOS)


def p95_nearest_rank(values: Sequence[float]) -> Optional[float]:
    """Nearest-rank P95 of exactly RANDOM_MASTER_SEEDS finite values; None if not evaluable."""
    if len(values) != RANDOM_MASTER_SEEDS:
        return None
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values):
        return None
    return sorted(float(v) for v in values)[P95_RANK_INDEX]


def seed_distribution_status(values: Sequence[float]) -> str:
    """INSUFFICIENT_SAMPLE if any of the 200 seed values is missing or non-finite (methodology §6)."""
    if len(values) != RANDOM_MASTER_SEEDS:
        return SAMPLE_STATUS_INSUFFICIENT
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values):
        return SAMPLE_STATUS_INSUFFICIENT
    return SAMPLE_STATUS_OK


def compare_to_seeds(strategy_value: float, values: Sequence[float]) -> Dict[str, object]:
    """PASS only if strategy beats P95 strictly; ties are counted separately."""
    status = seed_distribution_status(values)
    if status != SAMPLE_STATUS_OK:
        return {"status": status, "p95": None, "verdict": None,
                "n_seeds_beaten": None, "n_seeds_tied": None}
    p95 = p95_nearest_rank(values)
    beaten = sum(1 for v in values if strategy_value > v)
    tied = sum(1 for v in values if strategy_value == v)
    return {
        "status": status,
        "p95": p95,
        "verdict": "PASS" if strategy_value > p95 else "FAIL",
        "n_seeds_beaten": beaten,
        "n_seeds_tied": tied,
    }


def arm_b_frozen(records: Sequence[Dict[str, object]]) -> List[Dict[str, object]]:
    """Arm B frozen list: gate-passing strategy opportunities that did not occupy the
    strategy's open-trade state. Pip-failing entries stay in the list (Task 63)."""
    return [r for r in records if r.get("gate2") and not r.get("strat_open")]


BAR_LIST_FORMAT = "bar-list-v1"


def utc_bar_stamp(ts: datetime) -> str:
    """Canonical UTC bar stamp YYYY-MM-DDTHH:MM:SSZ. Naive datetimes are rejected."""
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("bar timestamp must be timezone-aware")
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bar_list_sha256(instrument: str, timeframe: str, list_name: str, period: str,
                    records: Sequence[Dict[str, object]]) -> str:
    """SHA-256 of an ordered bar list (methodology §6 reproduction).

    Serialization (UTF-8, LF line endings, one trailing LF):
      line 1: bar-list-v1
      line 2: list=<list_name>
      line 3: instrument=<instrument>
      line 4: timeframe=<timeframe>
      line 5: period=<period>
      line 6: rows=<count>
      then one line per record, in the order given: <idx>|<UTC stamp>
    The caller passes records in chronological order. Membership, order, count,
    instrument, timeframe and period all change the digest. No Python repr is used."""
    lines = [BAR_LIST_FORMAT, f"list={list_name}", f"instrument={instrument}",
             f"timeframe={timeframe}", f"period={period}", f"rows={len(records)}"]
    for r in records:
        lines.append(f"{int(r['idx'])}|{utc_bar_stamp(r['dt'])}")
    text = "\n".join(lines) + "\n"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def arm_a_decision(decision_idx: int, open_exit_idx: Optional[int], u: float) -> Optional[str]:
    """Arm A decision for one eligible bar. The draw u is always consumed by the caller;
    a blocked bar returns None and the draw is discarded (methodology §2b step 3)."""
    if arm_a_blocked(decision_idx, open_exit_idx):
        return None
    return draw_direction(u)


def cell_summary(strategy_value: Optional[float], seed_values: Sequence[Optional[float]],
                 unexecutable_total: int = 0, frozen_list: bool = False) -> Dict[str, object]:
    """One cell: strategy value against the 200-seed P95.

    unexecutable_total: pip-unexecutable attempts summed over all seeds.
    frozen_list: True for Arm B, whose frozen list must be fully simulated; any
    unexecutable entry there makes the cell INSUFFICIENT_SAMPLE. Arm A never does.

    INSUFFICIENT_SAMPLE if the strategy value is missing or non-finite, if a frozen
    list has an unexecutable entry, or if any seed value is invalid. Invalid seeds
    are counted and never dropped or replaced."""
    invalid = sum(1 for v in seed_values if not (isinstance(v, (int, float)) and math.isfinite(v)))
    base = {"strategy_value": strategy_value, "seed_values": list(seed_values),
            "invalid_seeds": invalid, "unexecutable_total": unexecutable_total}
    if (strategy_value is None or not math.isfinite(strategy_value)
            or (frozen_list and unexecutable_total > 0)):
        base.update({"status": SAMPLE_STATUS_INSUFFICIENT, "p95": None, "verdict": None,
                     "n_seeds_beaten": None, "n_seeds_tied": None})
        return base
    base.update(compare_to_seeds(strategy_value, seed_values))
    return base


# ─────────────────────────────────────────────────────────────────────────────
# 6. Attribution
# ─────────────────────────────────────────────────────────────────────────────

TAG_NEUTRAL_A_ADMIT = "NEUTRAL_A_ADMIT"   # A voted NEUTRAL; B and C carried the signal
TAG_ENGINE_A_CONFIRMED = "ENGINE_A_CONFIRMED"
TAG_OTHER = "OTHER"


def reason_tags(vote_a: str, vote_b: str, vote_c: str, direction: str) -> List[str]:
    """
    Explicit reason tags for one trade from the component votes.

    NEUTRAL_A_ADMIT is set only when Engine A voted NEUTRAL and both B and C
    voted the trade direction. That is exactly the case the balanced flag
    admits (hybrid L672-678). Votes are read from the engine's component_votes,
    not inferred from differences between two trade sets.
    """
    tags: List[str] = []
    if vote_a == direction:
        tags.append(TAG_ENGINE_A_CONFIRMED)
    if vote_a == "NEUTRAL" and vote_b == direction and vote_c == direction:
        tags.append(TAG_NEUTRAL_A_ADMIT)
    if not tags:
        tags.append(TAG_OTHER)
    return tags


# ─────────────────────────────────────────────────────────────────────────────
# 8. Portfolio ledger: one account, caps, priority, mark-to-market equity
# ─────────────────────────────────────────────────────────────────────────────
#
# Account model (applies identically to the strategy arm and the random arm,
# each run on its own ledger with the same caps):
#   * One starting balance. Cash changes only by: entry costs at entry, and
#     realised net P&L (gross - exit cost) at exit.
#   * Sizing (lot-based; lot_spec REQUIRED): intended money risk = equity_ref *
#     risk_pct / 100, equity_ref = equity at the previous bar close, in the
#     instrument's quote currency (ASSUMED: equity is denominated in quote currency;
#     no account currency, no FX conversion).
#     lots = floor(risk / (|entry_raw - stop| * contract_size) / lot_step) * lot_step,
#     rounded DOWN, never up. BELOW_MIN_LOT if lots < min_lot (including rounding to
#     zero); ABOVE_MAX_LOT if lots > max_lot. units = lots * contract_size.
#     contract_size 100 is PROVISIONAL (user-reported MT5 value; unit UNCONFIRMED).
#   * Legacy continuous sizing (units = risk / distance, no lots) runs ONLY when the
#     caller passes legacy_continuous=True. Omitting lot_spec otherwise raises.
#   * Rejected trades consume no capacity, exposure or cash.
#   * Costs: gross is computed from raw prices. Entry and exit cost per unit are each
#     charged once, as cash, so costs are not double-counted.
#   * Gaps: a stop gapped through fills at the bar open, so the actual loss can exceed
#     the stop-distance risk. The excess is not reported separately.
#   * Capacity cap: at most `max_concurrent` open positions. An exit on the
#     same bar as a new entry still occupies its slot (conservative).
#   * Exposure cap: sum of open notional (units * entry_raw) plus the new
#     notional must not exceed max_exposure_pct / 100 * equity_ref.
#   * Priority: candidates are processed in entry_index order; ties are broken
#     by higher confidence, then by candidate id. Earlier signals win capacity.
#   * Equity per bar = cash + unrealised P&L of open positions marked at that
#     bar's close. Max drawdown is measured on this curve.

# PROVISIONAL: contract_size 100 is a USER-REPORTED MT5 value. The unit is UNCONFIRMED
# (not verified as troy ounces). Research only; not broker-executable until Vantage confirms.
@dataclass(frozen=True)
class LotSpec:
    """Broker lot specification for one instrument. Quote currency is the P&L currency."""
    symbol: str
    quote_ccy: str          # P&L currency of this instrument (USD for XAU/USD, EUR for XAU/EUR)
    contract_size: float    # units per 1.0 lot (PROVISIONAL, unit unconfirmed)
    min_lot: float
    lot_step: float
    max_lot: float
    provisional: bool = True


LOT_EPS = 1e-9


def size_lots(intended_risk: float, dist: float, spec: LotSpec) -> Tuple[float, Optional[str]]:
    """
    Convert an intended money risk into broker lots, rounded DOWN to the lot step.

    Returns (lots, reject_reason). reject_reason is None when accepted.
      raw lots     = intended_risk / (dist * contract_size)
      lots         = floor(raw / lot_step) * lot_step     (never rounds up)
    Rejects: BELOW_MIN_LOT when lots < min_lot (including rounding to zero),
             ABOVE_MAX_LOT when rounded lots > max_lot.
    A raw size above max_lot that rounds down to exactly max_lot is accepted.
    """
    if intended_risk <= 0 or dist <= 0:
        return 0.0, "SIZE"
    raw = intended_risk / (dist * spec.contract_size)
    steps = math.floor(raw / spec.lot_step + LOT_EPS)
    lots = round(steps * spec.lot_step, 10)
    if lots < spec.min_lot - LOT_EPS:
        return 0.0, "BELOW_MIN_LOT"
    if lots > spec.max_lot + LOT_EPS:
        return 0.0, "ABOVE_MAX_LOT"
    return lots, None


@dataclass
class Candidate:
    cid: int
    entry_index: int
    exit_index: int
    side: str
    entry_raw: float        # raw open of the entry bar (executable reference, before costs)
    stop: float             # initial stop (raw price)
    gross_per_unit: float   # gross P&L per unit over the full trade lifecycle (raw prices)
    entry_cost: float       # per unit, price units
    exit_cost: float        # per unit, price units
    confidence: float = 0.0
    source: str = "strategy"
    # Reporting only. Adverse distance past the stop, per unit, for a stop fill that
    # gapped through the stop. 0.0 when the stop filled at the stop level.
    gap_overrun_per_unit: float = 0.0
    # Stage 2 timestamps (UTC, tz-aware). Optional; None for legacy callers. entry_open_utc is
    # the actual open of the entry candle; exit_close_utc is the scheduled close of the exit bar.
    entry_open_utc: Optional[datetime] = None
    exit_close_utc: Optional[datetime] = None
    # Stage 4B fill records (execution order), used only when partial_exit_accounting='per_fill'.
    # Each: {fill_type, candle_index, scheduled_close_utc, price, closed_fraction, remaining_fraction,
    # gross_per_unit}. None for legacy callers.
    fills: Optional[List[Dict[str, Any]]] = None


@dataclass
class Booked:
    cid: int
    entry_index: int
    exit_index: int
    units: float
    gross_usd: float
    entry_cost_usd: float
    exit_cost_usd: float
    lots: float = 0.0              # broker lots (0.0 when legacy continuous sizing)
    intended_risk: float = 0.0     # money risk intended at entry, quote currency
    price_risk: float = 0.0        # actual stop-distance risk after lot rounding, quote currency
    cost_risk: float = 0.0         # entry + exit cost on the executed size, quote currency
    gap_loss_usd: float = 0.0      # ADDITIONAL loss beyond stop-distance from a gap, quote currency (reporting only)
    gap_stop_exit: bool = False    # True when this trade exited on a stop fill that gapped through the stop
    # quote_ccy is the instrument P&L currency. account_currency is the currency of every amount on this
    # record. Converted accounting (EUR quote, USD account): *_usd and intended/price/cost risk are USD.
    # Native EUR accounting (legacy, no fx): the same fields hold EUR values despite their *_usd names.
    # r_multiple = net / price_risk, price_risk = units * abs(entry_raw - initial stop) * entry FX
    # (stop-distance methodology; costs excluded).
    quote_ccy: str = "USD"
    account_currency: str = "USD"
    entry_fx_rate: Optional[float] = None   # USD per EUR at entry (None for USD quotes)
    exit_fx_rate: Optional[float] = None    # USD per EUR at exit (None for USD quotes)
    entry_fx_stale: bool = False
    exit_fx_stale: bool = False
    r_multiple: Optional[float] = None

    @property
    def net_usd(self) -> float:
        return self.gross_usd - self.entry_cost_usd - self.exit_cost_usd


@dataclass
class PortfolioResult:
    accepted: List[Booked] = field(default_factory=list)
    rejections: Dict[str, int] = field(default_factory=dict)
    equity_curve: List[float] = field(default_factory=list)   # [start] + one value per bar
    start_balance: float = 0.0
    final_balance: float = 0.0
    net_return_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    max_drawdown_usd: float = 0.0
    gross_usd: float = 0.0
    entry_cost_usd: float = 0.0
    exit_cost_usd: float = 0.0
    quote_ccy: str = "USD"
    account_currency: str = "USD"
    # Stage 3 FX audit: one dict per conversion (stage entry/exit/mark, cid, FxRate audit fields).
    fx_audit: List[Dict[str, Any]] = field(default_factory=list)
    fx_stale_conversions: int = 0
    # Stage 4B: accounting mode used for this run. Default 'legacy' keeps older result semantics.
    partial_exit_accounting: str = "legacy"

    @property
    def net_usd(self) -> float:
        return self.gross_usd - self.entry_cost_usd - self.exit_cost_usd

    def risk_summary(self) -> Dict[str, Any]:
        """
        Intended vs actual money risk over ACCEPTED trades, in the ledger's account currency
        (USD for converted accounting; EUR for native legacy XAUEUR, where quote and account
        are both EUR). intended = equity * risk_pct before lot rounding; price = lots *
        contract_size * |entry - stop| after rounding; cost = estimated spread,
        slippage and commission (entry + exit) on those units.
        """
        acc = self.accepted
        intended = sum(b.intended_risk for b in acc)
        price = sum(b.price_risk for b in acc)
        cost = sum(b.cost_risk for b in acc)
        return {
            "accepted": len(acc),
            "intended_risk": intended,
            "price_risk": price,
            "cost_risk": cost,
            "intended_minus_price": intended - price,
            "below_min_lot": self.rejections.get("BELOW_MIN_LOT", 0),
            "above_max_lot": self.rejections.get("ABOVE_MAX_LOT", 0),
            # Gap overrun: ADDITIONAL loss beyond stop-distance risk when a stop filled
            # through the stop. Not part of price_risk or cost_risk. Account currency.
            "gap_stop_exits": sum(1 for b in acc if b.gap_stop_exit),
            "gap_loss": sum(b.gap_loss_usd for b in acc),
        }


def _max_drawdown(curve: List[float]) -> Tuple[float, float]:
    peak = curve[0] if curve else 0.0
    max_pct = 0.0
    max_usd = 0.0
    for v in curve:
        if v > peak:
            peak = v
        dd_usd = peak - v
        dd_pct = (dd_usd / peak * 100.0) if peak > 0 else 0.0
        if dd_pct > max_pct:
            max_pct = dd_pct
            max_usd = dd_usd
    return max_pct, max_usd


def _check_utc_timestamp(ts: Any, label: str) -> None:
    """Reject None, non-datetime, NaT, naive and non-UTC timestamps."""
    if ts is None:
        raise ValueError(f"{label} is missing")
    if not isinstance(ts, datetime):
        raise ValueError(f"{label} is not a datetime: {ts!r}")
    if ts != ts:  # NaT compares unequal to itself
        raise ValueError(f"{label} is NaT")
    if ts.tzinfo is None or ts.utcoffset() != timedelta(0):
        raise ValueError(f"{label} must be timezone-aware UTC: {ts!r}")


def _to_usd(amount_quote: float, rate: Optional[float]) -> float:
    """Quote-currency amount to USD. rate None means USD quote: identity, no arithmetic."""
    return amount_quote if rate is None else amount_quote * rate


PARTIAL_EXIT_MODES = ("legacy", "per_fill")
FILL_TYPES = ("TP1", "TP2", "TP3", "SL", "BE", "TIMEOUT")
FILL_TOL = 1e-6


def _validate_fill_records(c: "Candidate", n_bars: int, scheduled_close_utc: Optional[Sequence[datetime]]) -> None:
    """
    Stage 4B: fail explicitly unless the candidate's fill records are complete and consistent.
    Checks fill types, UTC timestamps (equal to the bar's scheduled close when timestamp arrays
    are supplied), candle indices inside (entry_index, exit_index] and non-decreasing, the last
    fill on exit_index, closed fractions positive and summing to 1, remaining fractions consistent,
    and sum(closed * gross_per_unit) equal to the candidate's gross_per_unit.
    """
    fills = c.fills
    if not fills:
        raise ValueError(f"candidate {c.cid} has no fill records; per_fill accounting requires them")
    required = ("fill_type", "candle_index", "scheduled_close_utc", "price",
                "closed_fraction", "remaining_fraction", "gross_per_unit")
    cum = 0.0
    gross = 0.0
    prev_idx = c.entry_index
    for k, f in enumerate(fills):
        label = f"candidate {c.cid} fill {k}"
        for key in required:
            if key not in f:
                raise ValueError(f"{label} missing {key}")
        if f["fill_type"] not in FILL_TYPES:
            raise ValueError(f"{label} unknown fill_type {f['fill_type']!r}")
        idx = f["candle_index"]
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise ValueError(f"{label} candle_index must be an int")
        if not (c.entry_index < idx <= c.exit_index):
            raise ValueError(f"{label} candle_index {idx} outside ({c.entry_index}, {c.exit_index}]")
        if idx < prev_idx:
            raise ValueError(f"{label} candle_index {idx} precedes the previous fill")
        prev_idx = idx
        closed = f["closed_fraction"]
        if not (closed > 0):
            raise ValueError(f"{label} closed_fraction must be > 0")
        if not (math.isfinite(f["price"]) and math.isfinite(f["gross_per_unit"])):
            raise ValueError(f"{label} price or gross_per_unit is not finite")
        cum += closed
        if cum > 1.0 + FILL_TOL:
            raise ValueError(f"candidate {c.cid} closed fractions exceed 1 at fill {k}")
        if abs(f["remaining_fraction"] - (1.0 - cum)) > FILL_TOL:
            raise ValueError(f"{label} remaining_fraction {f['remaining_fraction']} is inconsistent")
        _check_utc_timestamp(f["scheduled_close_utc"], f"{label} scheduled_close_utc")
        if scheduled_close_utc is not None:
            if idx >= n_bars:
                raise ValueError(f"{label} candle_index {idx} outside timestamp arrays")
            if f["scheduled_close_utc"] != scheduled_close_utc[idx]:
                raise ValueError(f"{label} scheduled_close_utc does not match bar {idx}")
        gross += closed * f["gross_per_unit"]
    if abs(cum - 1.0) > FILL_TOL:
        raise ValueError(f"candidate {c.cid} closed fractions sum to {cum}, not 1")
    if fills[-1]["candle_index"] != c.exit_index:
        raise ValueError(f"candidate {c.cid} last fill candle_index does not equal exit_index {c.exit_index}")
    if abs(gross - c.gross_per_unit) > FILL_TOL:
        raise ValueError(f"candidate {c.cid} fill gross {gross} does not reconcile to gross_per_unit {c.gross_per_unit}")
    if c.exit_close_utc is not None and fills[-1]["scheduled_close_utc"] != c.exit_close_utc:
        raise ValueError(f"candidate {c.cid} last fill timestamp does not match exit_close_utc")


def simulate_portfolio(
    candidates: Iterable[Candidate],
    closes: Sequence[float],
    start_balance: float,
    risk_pct: float,
    max_concurrent: int,
    max_exposure_pct: float,
    bar_start: int = 0,
    bar_end: Optional[int] = None,
    lot_spec: Optional[LotSpec] = None,
    legacy_continuous: bool = False,
    *,
    entry_open_utc: Optional[Sequence[datetime]] = None,
    scheduled_close_utc: Optional[Sequence[datetime]] = None,
    fx: Optional[EurUsdH1Series] = None,
    account_currency: Optional[str] = None,
    partial_exit_accounting: str = "legacy",
    fx_audit_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> PortfolioResult:
    """
    Run one account over bars [bar_start, bar_end) of `closes`.

    Candidates whose entry_index lies outside the window are ignored (they
    belong to another split). Every candidate must exit inside the window;
    exits at or beyond bar_end are a caller error.
    max_concurrent / max_exposure_pct set to None skip that cap only (BT_CAPS_ENABLED=false).

    account_currency (keyword-only): None infers the account currency. USD quote -> USD account.
    EUR quote -> USD account if fx is given (converted), otherwise EUR account (native legacy).
    Explicit "USD" needs fx and timestamp arrays for EUR quotes; explicit "EUR" rejects fx.
    Native EUR accounting (account EUR, no fx) is the original arithmetic: amounts stay in EUR.

    Currency handling for converted accounting (account USD, EUR quote):
      * fx must be a valid EurUsdH1Series, and complete timestamp arrays are required.
      * USD quote (lot_spec.quote_ccy == "USD", or legacy continuous sizing): fx must be None.
        No conversion, no provider access; arithmetic is the legacy arithmetic.
      * Conversions (USD per EUR):
          entry FX  at entry_open_utc[entry_index]: entry cost, entry notional, sizing risk.
          exit FX   at scheduled_close_utc[exit_index]: realised gross P&L and exit cost.
          mark FX   at scheduled_close_utc[i] for each open position: unrealised P&L.
        Missing/invalid entry FX rejects the candidate with the FxError code. Missing/invalid exit
        or mark FX raises. Stale FX is retained and recorded (fx_stale_conversions, *_fx_stale).
    """
    if max_concurrent is not None and max_concurrent < 1:
        raise ValueError("max_concurrent must be >= 1")
    if max_exposure_pct is not None and max_exposure_pct <= 0:
        raise ValueError("max_exposure_pct must be > 0")
    if lot_spec is None and not legacy_continuous:
        raise ValueError("lot_spec is required; continuous sizing needs legacy_continuous=True")
    if lot_spec is not None and legacy_continuous:
        raise ValueError("pass lot_spec or legacy_continuous=True, not both")
    quote_ccy = lot_spec.quote_ccy if lot_spec is not None else "USD"
    if quote_ccy not in ("USD", "EUR"):
        raise ValueError(f"unsupported quote currency {quote_ccy!r}")
    if account_currency is not None and account_currency not in ("USD", "EUR"):
        raise ValueError(f"unsupported account currency {account_currency!r}; use 'USD' or 'EUR'")
    if account_currency is None:
        account_ccy = "USD" if (quote_ccy == "USD" or fx is not None) else "EUR"
    else:
        account_ccy = account_currency
    if quote_ccy == "USD" and account_ccy == "EUR":
        raise ValueError("unsupported combination: USD-quote instrument with EUR account currency")
    if quote_ccy == "USD" and fx is not None:
        raise ValueError("fx provider given for a USD-quote instrument; pass fx only for EUR quotes")
    if account_ccy == "EUR" and fx is not None:
        raise ValueError("conflicting configuration: account_currency 'EUR' with an fx provider; "
                         "pass account_currency 'USD' for converted accounting or drop fx for native EUR")
    # fx_on: converted accounting (EUR quote, USD account). Name kept for the Stage 3 code paths below.
    fx_on = account_ccy == "USD" and quote_ccy == "EUR"
    if fx_on and fx is None:
        raise ValueError("USD accounting for an EUR quote requires an fx provider (EurUsdH1Series)")
    n_end = len(closes) if bar_end is None else bar_end

    # Stage 2: optional per-bar UTC timestamp arrays, aligned with closes. Validated before
    # any financial simulation.
    cands = list(candidates)
    ts_on = entry_open_utc is not None or scheduled_close_utc is not None
    if fx_on and not ts_on:
        raise ValueError("EUR-quote accounting requires entry_open_utc and scheduled_close_utc")
    n_bars = len(closes)
    if ts_on:
        if entry_open_utc is None or scheduled_close_utc is None:
            raise ValueError("entry_open_utc and scheduled_close_utc must be supplied together")
        if len(entry_open_utc) != n_bars or len(scheduled_close_utc) != n_bars:
            raise ValueError(f"timestamp arrays must match closes length {n_bars}")
        prev_open: Any = None
        prev_close: Any = None
        for i in range(n_bars):
            _check_utc_timestamp(entry_open_utc[i], f"entry_open_utc[{i}]")
            _check_utc_timestamp(scheduled_close_utc[i], f"scheduled_close_utc[{i}]")
            if not scheduled_close_utc[i] > entry_open_utc[i]:
                raise ValueError(f"scheduled_close_utc[{i}] does not follow its candle open")
            if prev_open is not None and not (
                entry_open_utc[i] > prev_open and scheduled_close_utc[i] > prev_close
            ):
                raise ValueError(f"timestamps not strictly increasing at bar {i}")
            prev_open, prev_close = entry_open_utc[i], scheduled_close_utc[i]
    if partial_exit_accounting not in PARTIAL_EXIT_MODES:
        raise ValueError(f"unsupported partial_exit_accounting {partial_exit_accounting!r}")
    per_fill = partial_exit_accounting == "per_fill"
    if per_fill:
        for c in cands:
            if bar_start <= c.entry_index < n_end:
                _validate_fill_records(c, n_bars, scheduled_close_utc)
    for c in cands:
        if c.entry_open_utc is not None:
            _check_utc_timestamp(c.entry_open_utc, f"candidate {c.cid} entry_open_utc")
        if c.exit_close_utc is not None:
            _check_utc_timestamp(c.exit_close_utc, f"candidate {c.cid} exit_close_utc")
        if c.entry_open_utc is not None and c.exit_close_utc is not None \
                and not c.exit_close_utc > c.entry_open_utc:
            raise ValueError(f"candidate {c.cid} exit_close_utc does not follow entry_open_utc")
        if not ts_on or not (bar_start <= c.entry_index < n_end):
            continue
        if c.entry_open_utc is None or c.exit_close_utc is None:
            raise ValueError(f"candidate {c.cid} lacks timestamps while timestamp arrays are supplied")
        if not (0 <= c.entry_index < n_bars) or not (0 <= c.exit_index < n_bars):
            raise ValueError(f"candidate {c.cid} index outside timestamp arrays")
        if c.entry_open_utc != entry_open_utc[c.entry_index]:
            raise ValueError(f"candidate {c.cid} entry_open_utc does not match bar {c.entry_index}")
        if c.exit_close_utc != scheduled_close_utc[c.exit_index]:
            raise ValueError(f"candidate {c.cid} exit_close_utc does not match exit bar {c.exit_index}")

    ordered = sorted(
        (c for c in cands if bar_start <= c.entry_index < n_end),
        key=lambda c: (c.entry_index, -c.confidence, c.cid),
    )
    for c in ordered:
        if c.exit_index >= n_end:
            raise ValueError(f"candidate {c.cid} exits at {c.exit_index} beyond window end {n_end}")

    by_entry: Dict[int, List[Candidate]] = {}
    for c in ordered:
        by_entry.setdefault(c.entry_index, []).append(c)

    res = PortfolioResult(start_balance=start_balance, quote_ccy=quote_ccy, account_currency=account_ccy,
                          partial_exit_accounting=partial_exit_accounting)
    def _emit_fx(rec: Dict[str, Any]) -> None:
        # Streamed to the caller's sink when given (bounded memory); otherwise kept in res.fx_audit.
        if fx_audit_sink is not None:
            fx_audit_sink(rec)
        else:
            res.fx_audit.append(rec)

    def _emit_identity(stage: str, cid: int, ts_arr, idx: int, fill_type: Optional[str] = None) -> None:
        # USD-quoted instrument: identity event, no FX lookup and no rate. Streamed only to a sink so the
        # legacy res.fx_audit list keeps its semantics. Without a timestamp array there is no event time,
        # so no identity record is emitted.
        if fx_audit_sink is None or ts_arr is None:
            return
        rec: Dict[str, Any] = {"stage": stage, "cid": cid, "fx_rate_convention": "identity",
                               "fx_rate": None, "fx_stale": False, "fx_event_utc": ts_arr[idx].isoformat()}
        if fill_type is not None:
            rec["fill_type"] = fill_type
        fx_audit_sink(rec)

    def _lookup_fx_or_record(stage: str, cids: List[int], i: int, fill_type: Optional[str] = None):
        # Fatal FX at a PORTFOLIO conversion event: record one failed event per affected position so the
        # failure is persisted, then re-raise. The caller aborts the audit streams; nothing is published.
        try:
            return fx.lookup(scheduled_close_utc[i])
        except FxError as exc:
            for cid in cids:
                rec: Dict[str, Any] = {"stage": stage, "cid": cid, "conversion_status": FX_FATAL_STATUS,
                                       "fx_rate": None, "fx_stale": False,
                                       "fx_event_utc": scheduled_close_utc[i].isoformat(),
                                       "fx_error_code": getattr(exc, "code", None)}
                if fill_type is not None:
                    rec["fill_type"] = fill_type
                _emit_fx(rec)
            raise

    cash = float(start_balance)
    equity = float(start_balance)
    curve: List[float] = [equity]
    open_pos: List[Dict[str, Any]] = []

    for i in range(bar_start, n_end):
        # 1. Entries at this bar's open (sized from last bar-close equity).
        for c in by_entry.get(i, []):
            reject = None
            entry_fx = None
            if max_concurrent is not None and len(open_pos) >= max_concurrent:
                reject = "CAPACITY"
            else:
                if fx_on:
                    try:
                        entry_fx = fx.lookup(entry_open_utc[i])
                    except FxError as exc:
                        # Approved reasons: FX_MISSING for no eligible rate; FX_INVALID for any invalid
                        # timestamp or rate. The specific FxInvalid code is not used as the reject reason.
                        reject = FX_INVALID if isinstance(exc, FxInvalid) else exc.code
                if reject is None:
                    rate_e = None if entry_fx is None else entry_fx.rate
                    dist = abs(c.entry_raw - c.stop)
                    intended_risk = equity * risk_pct / 100.0 if equity > 0 else 0.0
                    intended_quote = intended_risk if rate_e is None else usd_to_eur(intended_risk, rate_e)
                    if lot_spec is not None:
                        lots, reject = size_lots(intended_quote, dist, lot_spec)
                        units = lots * lot_spec.contract_size
                    else:
                        lots = 0.0
                        units = intended_quote / dist if dist > 0 and equity > 0 else 0.0
                        if units <= 0:
                            reject = "SIZE"
                    if reject is None and units <= 0:
                        reject = "SIZE"
                    if reject is None:
                        entry_notional_usd = _to_usd(units * c.entry_raw, rate_e)
                        open_notional = sum(p["entry_notional_usd"] for p in open_pos)
                        if max_exposure_pct is not None and open_notional + entry_notional_usd > equity * max_exposure_pct / 100.0:
                            reject = "EXPOSURE"
            if reject:
                res.rejections[reject] = res.rejections.get(reject, 0) + 1
                continue
            if fx_on:
                _emit_fx({"stage": "entry", "cid": c.cid, **entry_fx.to_audit_dict()})
                if entry_fx.stale:
                    res.fx_stale_conversions += 1
            else:
                _emit_identity("entry", c.cid, entry_open_utc, c.entry_index)
            entry_cost_usd = _to_usd(units * c.entry_cost, rate_e)
            cash -= entry_cost_usd
            open_pos.append({
                "cid": c.cid, "side": c.side, "entry_raw": c.entry_raw, "units": units,
                "exit_index": c.exit_index, "gross_per_unit": c.gross_per_unit,
                "gap_overrun_per_unit": c.gap_overrun_per_unit,
                "exit_cost": c.exit_cost, "entry_index": c.entry_index,
                "entry_cost_usd": entry_cost_usd,
                "lots": lots, "intended_risk": intended_risk,
                "price_risk": _to_usd(units * dist, rate_e),
                "cost_risk": _to_usd(units * (c.entry_cost + c.exit_cost), rate_e),
                "entry_notional_usd": entry_notional_usd,
                "entry_rate": rate_e,
                "entry_stale": False if entry_fx is None else entry_fx.stale,
                "remaining_units": units,
                "fill_queue": list(c.fills or []) if per_fill else [],
                "fill_gross_usd": 0.0,
                "fill_exit_cost_usd": 0.0,
                "fill_exit_rate": None,
                "fill_exit_stale": False,
            })

        # 2. Exits realised at this bar's close (exit FX at the scheduled close of this bar).
        still_open = []
        for p in open_pos:
            if per_fill:
                # Stage 4B: realise each fill on its own candle, in recorded order, at its own FX.
                while p["fill_queue"] and p["fill_queue"][0]["candle_index"] == i:
                    f = p["fill_queue"].pop(0)
                    if fx_on:
                        f_fx = _lookup_fx_or_record("fill", [p["cid"]], i, fill_type=f["fill_type"])   # FxError propagates
                        f_rate = f_fx.rate
                        _emit_fx({"stage": "fill", "cid": p["cid"], "fill_type": f["fill_type"],
                                  "units_original": p["units"],
                                  "units_closed": p["units"] - (p["remaining_units"] - p["units"] * f["closed_fraction"]),
                                  "units_remaining": p["remaining_units"] - p["units"] * f["closed_fraction"],
                                  **f_fx.to_audit_dict()})
                        if f_fx.stale:
                            res.fx_stale_conversions += 1
                        p["fill_exit_stale"] = p["fill_exit_stale"] or f_fx.stale
                    else:
                        f_rate = None
                        _emit_identity("fill", p["cid"], scheduled_close_utc, i, fill_type=f["fill_type"])
                    p["fill_exit_rate"] = f_rate
                    closed_units = p["units"] * f["closed_fraction"]
                    f_gross = _to_usd(closed_units * f["gross_per_unit"], f_rate)
                    f_cost = _to_usd(closed_units * p["exit_cost"], f_rate)
                    cash += f_gross - f_cost
                    p["fill_gross_usd"] += f_gross
                    p["fill_exit_cost_usd"] += f_cost
                    p["remaining_units"] -= closed_units
                if p["fill_queue"]:
                    still_open.append(p)
                    continue
                rate_x = p["fill_exit_rate"]
                booked_net = p["fill_gross_usd"] - p["entry_cost_usd"] - p["fill_exit_cost_usd"]
                res.accepted.append(Booked(
                    cid=p["cid"], entry_index=p["entry_index"], exit_index=i,
                    units=p["units"], gross_usd=p["fill_gross_usd"],
                    entry_cost_usd=p["entry_cost_usd"], exit_cost_usd=p["fill_exit_cost_usd"],
                    lots=p["lots"], intended_risk=p["intended_risk"],
                    price_risk=p["price_risk"], cost_risk=p["cost_risk"],
                    gap_loss_usd=_to_usd(p["units"] * p["gap_overrun_per_unit"], rate_x),
                    gap_stop_exit=p["gap_overrun_per_unit"] > 0.0,
                    quote_ccy=quote_ccy,
                    account_currency=account_ccy,
                    entry_fx_rate=p["entry_rate"], exit_fx_rate=rate_x,
                    entry_fx_stale=p["entry_stale"],
                    exit_fx_stale=p["fill_exit_stale"],
                    r_multiple=(booked_net / p["price_risk"]) if p["price_risk"] > 0 else None,
                ))
                continue
            if p["exit_index"] == i:
                if fx_on:
                    exit_fx = _lookup_fx_or_record("exit", [p["cid"]], i)   # FxError propagates
                    rate_x = exit_fx.rate
                    _emit_fx({"stage": "exit", "cid": p["cid"], "units_original": p["units"],
                              "units_closed": p["units"], "units_remaining": 0.0, **exit_fx.to_audit_dict()})
                    if exit_fx.stale:
                        res.fx_stale_conversions += 1
                else:
                    exit_fx = None
                    rate_x = None
                    _emit_identity("exit", p["cid"], scheduled_close_utc, i)
                gross_usd = _to_usd(p["units"] * p["gross_per_unit"], rate_x)
                exit_cost_usd = _to_usd(p["units"] * p["exit_cost"], rate_x)
                cash += gross_usd - exit_cost_usd
                booked_net = gross_usd - p["entry_cost_usd"] - exit_cost_usd
                res.accepted.append(Booked(
                    cid=p["cid"], entry_index=p["entry_index"], exit_index=i,
                    units=p["units"], gross_usd=gross_usd,
                    entry_cost_usd=p["entry_cost_usd"], exit_cost_usd=exit_cost_usd,
                    lots=p["lots"], intended_risk=p["intended_risk"],
                    price_risk=p["price_risk"], cost_risk=p["cost_risk"],
                    gap_loss_usd=_to_usd(p["units"] * p["gap_overrun_per_unit"], rate_x),
                    gap_stop_exit=p["gap_overrun_per_unit"] > 0.0,
                    quote_ccy=quote_ccy,
                    account_currency=account_ccy,
                    entry_fx_rate=p["entry_rate"], exit_fx_rate=rate_x,
                    entry_fx_stale=p["entry_stale"],
                    exit_fx_stale=False if exit_fx is None else exit_fx.stale,
                    r_multiple=(booked_net / p["price_risk"]) if p["price_risk"] > 0 else None,
                ))
            else:
                still_open.append(p)
        open_pos = still_open

        # 3. Mark remaining positions to this bar's close (mark FX at the scheduled close).
        close_i = float(closes[i])
        mark_fx = _lookup_fx_or_record("mark", [p["cid"] for p in open_pos], i) if (fx_on and open_pos) else None   # FxError propagates
        unrealised = 0.0
        for p in open_pos:
            sign = 1.0 if p["side"] == "BUY" else -1.0
            if fx_on:
                _emit_fx({"stage": "mark", "cid": p["cid"], "units_original": p["units"],
                          "units_closed": p["units"] - p["remaining_units"], "units_remaining": p["remaining_units"],
                          **mark_fx.to_audit_dict()})
                if mark_fx.stale:
                    res.fx_stale_conversions += 1
                unrealised += _to_usd(p["remaining_units"] * sign * (close_i - p["entry_raw"]), mark_fx.rate)
            else:
                _emit_identity("mark", p["cid"], scheduled_close_utc, i)
                unrealised += p["remaining_units"] * sign * (close_i - p["entry_raw"])
        equity = cash + unrealised
        curve.append(equity)

    if open_pos:
        raise ValueError("positions still open at end of window")

    res.equity_curve = curve
    res.final_balance = equity
    res.net_return_pct = (equity - start_balance) / start_balance * 100.0 if start_balance else 0.0
    res.max_drawdown_pct, res.max_drawdown_usd = _max_drawdown(curve)
    res.gross_usd = sum(b.gross_usd for b in res.accepted)
    res.entry_cost_usd = sum(b.entry_cost_usd for b in res.accepted)
    res.exit_cost_usd = sum(b.exit_cost_usd for b in res.accepted)
    return res


# ─────────────────────────────────────────────────────────────────────────────
# 7. H4 scheduled end (Australia/Sydney wall clock; spec 15.1)
# ─────────────────────────────────────────────────────────────────────────────

# Sydney local open hours of standard 4H bars (end wall times 03, 07, 11, 15, 19, 23).
H4_STANDARD_OPEN_LOCAL_HOURS = frozenset({23, 3, 7, 11, 15, 19})
H4_REJECTED_STATUSES = frozenset({
    "rejected_naive_input", "rejected_naive_as_of", "rejected_nat",
    "rejected_off_grid", "rejected_nonexistent_local", "rejected_ambiguous_local",
})


def _rejected(status: str, reason: str) -> Dict[str, Any]:
    return {
        "eligible": False,
        "scheduled_end": None,
        "elapsed_hours": None,
        "flags": ["h4_rejected"],
        "status": status,
        "reason": reason,
    }


def resolve_sydney_wall_time(wall: datetime) -> Tuple[str, Optional[datetime]]:
    """
    Convert a naive Sydney wall-clock time to UTC with explicit validation.

    Both fold candidates are round-tripped through UTC back to the same wall time.
      - nonexistent: no candidate round-trips (wall time skipped by a DST change)
      - ambiguous:   both candidates round-trip but map to different UTC instants
      - unambiguous: exactly one distinct UTC instant
    Nothing is shifted or silently assigned to a fold.
    Returns (status, utc_datetime_or_None) with status in
    {"unambiguous", "nonexistent", "ambiguous"}.
    """
    from zoneinfo import ZoneInfo

    if wall.tzinfo is not None:
        raise ValueError("resolve_sydney_wall_time expects a naive wall-clock datetime")
    tz = ZoneInfo("Australia/Sydney")
    candidates = set()
    for fold in (0, 1):
        local = wall.replace(tzinfo=tz, fold=fold)
        utc_value = local.astimezone(timezone.utc)
        back = utc_value.astimezone(tz).replace(tzinfo=None, fold=0)
        if back == wall.replace(fold=0):
            candidates.add(utc_value)
    if not candidates:
        return "nonexistent", None
    if len(candidates) > 1:
        return "ambiguous", None
    return "unambiguous", candidates.pop()


def h4_scheduled_end(bar_open: datetime) -> Dict[str, Any]:
    """
    Scheduled end of the H4 bar that opens at *bar_open* (aware datetime).

    End = Sydney local open + 4 wall-clock hours, validated and converted to UTC.
    Returns the same dict shape as h4_eligibility, minus the eligibility decision:
    eligible is None on acceptance. Rejections use eligible=False and null fields.
    """
    from zoneinfo import ZoneInfo

    if not isinstance(bar_open, datetime):
        raise TypeError("bar_open must be a datetime")
    if bar_open != bar_open:  # NaT
        return _rejected("rejected_nat", "bar_open is NaT")
    if bar_open.tzinfo is None or bar_open.utcoffset() is None:
        return _rejected("rejected_naive_input", "bar_open is naive; timezone must be explicit")

    tz = ZoneInfo("Australia/Sydney")
    open_utc = bar_open.astimezone(timezone.utc)
    open_local = open_utc.astimezone(tz)
    on_grid = (
        open_local.hour in H4_STANDARD_OPEN_LOCAL_HOURS
        and open_local.minute == 0 and open_local.second == 0 and open_local.microsecond == 0
    )
    if not on_grid:
        return _rejected("rejected_off_grid", f"open {open_local.isoformat()} is not a standard H4 open")

    end_wall = open_local.replace(tzinfo=None) + timedelta(hours=4)
    status, end_utc = resolve_sydney_wall_time(end_wall)
    if status == "nonexistent":
        return _rejected("rejected_nonexistent_local", f"end wall time {end_wall} does not exist")
    if status == "ambiguous":
        return _rejected("rejected_ambiguous_local", f"end wall time {end_wall} is ambiguous")

    elapsed = (end_utc - open_utc).total_seconds() / 3600.0
    flags: List[str] = []
    result_status = "ok"
    if abs(elapsed - 4.0) > 1e-9:
        flags.append("h4_nonstandard_duration")
        result_status = "nonstandard"
    return {
        "eligible": None,
        "scheduled_end": end_utc,
        "elapsed_hours": elapsed,
        "flags": flags,
        "status": result_status,
        "reason": None,
    }


def h4_eligibility(bar_open: datetime, as_of: datetime) -> Dict[str, Any]:
    """
    Whether the H4 bar opening at *bar_open* is complete at *as_of*.

    eligible = scheduled_end <= as_of (both compared in UTC). Both inputs must be
    timezone-aware; naive values are rejected, never assumed to be UTC.
    Rejected inputs return eligible=False, null scheduled_end/elapsed_hours,
    flags ["h4_rejected"] and a specific status.
    """
    if not isinstance(as_of, datetime):
        raise TypeError("as_of must be a datetime")
    if as_of != as_of:  # NaT
        return _rejected("rejected_nat", "as_of is NaT")

    result = h4_scheduled_end(bar_open)
    if result["status"] in H4_REJECTED_STATUSES:
        return result
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        return _rejected("rejected_naive_as_of", "as_of is naive; timezone must be explicit")
    result["eligible"] = result["scheduled_end"] <= as_of.astimezone(timezone.utc)
    return result
