"""
Research-only alternative exit profile for the mean-reversion strategy.

STATUS: research only. Not called by the production or historical backtest loop. Nothing in the
existing code path imports this module, so the default behaviour is unchanged by construction.
Selecting a profile is an explicit argument to tp_prices(); there is no environment switch and
no default other than "baseline".

WHAT A PROFILE CHANGES
  Only the four ATR distances (stop, TP1, TP2, TP3). The partial sizes (50/30/20), the break-even
  trigger (BT_BE_R, 0.5 ATR), the trailing distance (BT_TRAIL_ATR, 1.0 ATR), the timeout, the entry
  conditions, the trend gate, confidence scoring and the accounting arithmetic are NOT changed here.
  Those stay in backtest_production_signal.py and are reused by _simulate_trade.

WHAT A PROFILE IS NOT
  It is not a simulator and it is not optimised. Each profile is a fixed parameter set chosen by
  reasoning (see RATIONALE). No historical result was used to choose any value.

ROUNDING
  Level prices are rounded to the same number of decimals as the production code
  (backtest_production_signal.py L2683-2690): round(entry +/- atr * multiplier, decimals).
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ExitProfile:
    name: str
    atr_sl: float     # initial stop distance, ATR multiples
    atr_tp1: float    # TP1 distance, ATR multiples (partial close, 50 %)
    atr_tp2: float    # TP2 distance, ATR multiples (partial close, 30 %)
    atr_tp3: float    # TP3 distance, ATR multiples (final close, 20 %)
    rationale: str


BASELINE = ExitProfile(
    name="baseline",
    atr_sl=1.5, atr_tp1=0.5, atr_tp2=1.0, atr_tp3=1.5,
    rationale="Production values from backtest_production_signal.py PAIRS (L122-147). Unchanged.",
)

# Experimental: same stop, TP1 and TP2. Only the final target moves from 1.5 ATR (1.0R on the stop
# distance) to 3.0 ATR (2.0R). Reason: the 20 % runner is the only leg whose reward is set by the
# target rather than by the partials, and with a 1.5 ATR target its reward is capped at 1.0R.
# The value 3.0 is a conventional 2R target, not a fitted value.
TP3_2R = ExitProfile(
    name="tp3_2r",
    atr_sl=1.5, atr_tp1=0.5, atr_tp2=1.0, atr_tp3=3.0,
    rationale="Baseline with the final target at 3.0 ATR (2R on the 1.5 ATR stop). Only atr_tp3 differs.",
)

PROFILES: Dict[str, ExitProfile] = {p.name: p for p in (BASELINE, TP3_2R)}
DEFAULT_PROFILE = "baseline"

# Partial sizes are shared with the production code and are not profile parameters.
PARTIAL_SIZES: Tuple[float, float, float] = (0.50, 0.30, 0.20)   # TP1, TP2, TP3


def resolve(name: Optional[str] = None) -> ExitProfile:
    """Return the named profile. None selects the default (baseline). Unknown names raise."""
    key = DEFAULT_PROFILE if name is None else name
    if key not in PROFILES:
        raise ValueError(f"unknown exit profile {key!r}; known: {sorted(PROFILES)}")
    return PROFILES[key]


def tp_prices(direction: str, entry: float, atr: float, profile: ExitProfile,
              decimals: int = 2) -> Tuple[float, float, float, float]:
    """(sl, tp1, tp2, tp3) for a BUY or SELL entry, rounded as production does."""
    if direction not in ("BUY", "SELL"):
        raise ValueError(f"direction must be BUY or SELL, got {direction!r}")
    s = 1.0 if direction == "BUY" else -1.0
    return (
        round(entry - s * atr * profile.atr_sl, decimals),
        round(entry + s * atr * profile.atr_tp1, decimals),
        round(entry + s * atr * profile.atr_tp2, decimals),
        round(entry + s * atr * profile.atr_tp3, decimals),
    )


def ladder(profile: ExitProfile) -> List[Dict]:
    """
    Gross payoff of the main exit sequences, per unit of position, in ATR and in R.
    R is the initial risk, atr_sl ATR. Costs, gaps and trailing are NOT included here; the
    trailing stop can move a later stop above entry and is path dependent, so it is not tabulated.
    """
    r = profile.atr_sl
    p1, p2, p3 = PARTIAL_SIZES
    seqs = [
        ("SL (stop before TP1)",          -r),
        ("TP1 then stop at entry (BE)",   p1 * profile.atr_tp1),
        ("TP1, TP2 then stop at entry",   p1 * profile.atr_tp1 + p2 * profile.atr_tp2),
        ("TP1, TP2, TP3 (all targets)",   p1 * profile.atr_tp1 + p2 * profile.atr_tp2 + p3 * profile.atr_tp3),
    ]
    return [{"sequence": name, "gross_atr": g, "gross_r": g / r} for name, g in seqs]


def expectancy_r(distribution: Dict[str, float], profile: ExitProfile,
                 cost_r: float = 0.0) -> float:
    """
    Expected net R per trade for a given distribution over the sequences in ladder(). Keys are the
    sequence names from ladder(); values are probabilities that must sum to 1. cost_r is the
    round-trip cost per trade in R (cost in price units divided by the initial risk in price units).
    """
    table = {row["sequence"]: row["gross_r"] for row in ladder(profile)}
    unknown = set(distribution) - set(table)
    if unknown:
        raise ValueError(f"unknown sequence(s): {sorted(unknown)}")
    total = sum(distribution.values())
    if abs(total - 1.0) > 1e-9:
        raise ValueError(f"probabilities must sum to 1, got {total}")
    return sum(p * (table[s] - cost_r) for s, p in distribution.items())
