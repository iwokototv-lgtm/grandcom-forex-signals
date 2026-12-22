"""
Research-only configuration selector for the mean-reversion backtest (Task 5).

STATUS: research only. Default is "baseline", which changes nothing. The backtest reads
BT_RESEARCH_CONFIG once at import (see backtest_production_signal.py) and validates it here.

CONFIGS
  baseline   existing entries, existing exits                    trend_gate=False exit=baseline
  trend_only directional daily EMA20/EMA50 gate, existing exits   trend_gate=True  exit=baseline
  exit_only  existing entries, tp3_2r final target                trend_gate=False exit=tp3_2r
  combined   trend gate and tp3_2r exits, applied independently   trend_gate=True  exit=tp3_2r

WHAT EACH SWITCH CHANGES
  trend_gate: removes BUY/SELL signals that disagree with the closed daily EMA trend
              (ml_engine/mean_reversion_trend_gated.trend_gate). Confidence and entry are unchanged.
  exit:       replaces only cfg["atr_tp3"] (the final target distance) with the profile value.
              Stop, TP1, TP2, partial sizes, break-even, trail and timeout are unchanged.

TIMEFRAME
  The trend gate and the exit profile were designed for H4 primary bars. Timeout counts primary
  bars (TIMEOUT_CANDLES=60), so under BT_PRIMARY_TF=1h a timeout is 60 h, not 240 h.
  check_timeframe() returns that label so the run can state it. It never silently remaps H1 to H4.
"""
from dataclasses import dataclass, asdict
from typing import Dict, Optional

from ml_engine.mean_reversion_exit_profile import PROFILES as EXIT_PROFILES

DEFAULT_CONFIG = "baseline"
VALID_TIMEFRAMES = ("4h", "1h")


@dataclass(frozen=True)
class ResearchConfig:
    name: str
    trend_gate: bool
    exit_profile: str  # key into ml_engine.mean_reversion_exit_profile.PROFILES


CONFIGS: Dict[str, ResearchConfig] = {
    "baseline": ResearchConfig("baseline", trend_gate=False, exit_profile="baseline"),
    "trend_only": ResearchConfig("trend_only", trend_gate=True, exit_profile="baseline"),
    "exit_only": ResearchConfig("exit_only", trend_gate=False, exit_profile="tp3_2r"),
    "combined": ResearchConfig("combined", trend_gate=True, exit_profile="tp3_2r"),
}


def resolve(name: Optional[str] = None) -> ResearchConfig:
    """Return the named config. None or empty means the default. Unknown names raise ValueError."""
    if name is None or str(name).strip() == "":
        name = DEFAULT_CONFIG
    key = str(name).strip().lower()
    if key not in CONFIGS:
        raise ValueError(
            f"BT_RESEARCH_CONFIG={name!r} is not valid; choose one of {sorted(CONFIGS)}"
        )
    cfg = CONFIGS[key]
    if cfg.exit_profile not in EXIT_PROFILES:
        raise ValueError(f"exit profile {cfg.exit_profile!r} missing from PROFILES")
    return cfg


def exit_atr_tp3(cfg: ResearchConfig) -> Optional[float]:
    """Final-target ATR multiple for this config, or None when the baseline value must be kept."""
    if cfg.exit_profile == "baseline":
        return None
    return float(EXIT_PROFILES[cfg.exit_profile].atr_tp3)


def check_timeframe(cfg: ResearchConfig, primary_tf: str) -> str:
    """Return a label for the primary timeframe. Raises ValueError for unknown timeframes."""
    tf = str(primary_tf).strip().lower()
    if tf not in VALID_TIMEFRAMES:
        raise ValueError(f"primary timeframe {primary_tf!r} not supported; use one of {VALID_TIMEFRAMES}")
    if tf == "1h":
        return "1h (timeout = 60 primary bars = 60 h; not comparable to 4h)"
    return "4h (timeout = 60 primary bars = 240 h)"


def effective_dict(cfg: ResearchConfig) -> dict:
    """Effective configuration for reporting. Stable keys; no secrets."""
    d = asdict(cfg)
    d["atr_tp3_override"] = exit_atr_tp3(cfg)
    return d
