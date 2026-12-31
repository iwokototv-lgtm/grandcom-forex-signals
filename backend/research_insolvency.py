"""Research-only insolvency reporting (Stage 8 B).

Reporting only. Nothing here changes accounting or sizing.

Legacy entry blocking already exists in backtest_validation.py (sizing sets intended risk to
0 when equity <= 0, and size_lots then rejects with SIZE). This module does not add a second
gate. It reports:

  * insolvency events: bars where the equity curve is <= 0, and the first such bar;
  * mathematical drawdown: the existing peak-to-trough formula on the raw curve, which
    can exceed 100% once equity goes negative;
  * floored drawdown: the same formula after clamping equity at 0. This is a
    modelling convenience, not a broker rule. No margin call or stop-out is modelled.
"""
from typing import Dict, List, Optional

from backtest_validation import _max_drawdown


def insolvency_events(curve: List[float]) -> Dict[str, object]:
    first: Optional[int] = None
    nonpositive = 0
    for i, v in enumerate(curve):
        if v <= 0:
            nonpositive += 1
            if first is None:
                first = i
    return {
        "first_nonpositive_index": first,
        "nonpositive_bars": nonpositive,
        "min_equity": min(curve) if curve else None,
        "insolvent": first is not None,
    }


def mathematical_drawdown(curve: List[float]) -> Dict[str, float]:
    pct, usd = _max_drawdown(list(curve))
    return {"max_drawdown_pct": pct, "max_drawdown_usd": usd}


def floored_drawdown(curve: List[float]) -> Dict[str, float]:
    pct, usd = _max_drawdown([max(0.0, v) for v in curve])
    return {"max_drawdown_pct": pct, "max_drawdown_usd": usd}
