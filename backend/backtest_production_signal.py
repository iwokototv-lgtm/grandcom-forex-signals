#!/usr/bin/env python3
"""
backtest_production_signal.py — Production Signal Backtest
===========================================================
Tests the REAL HybridPortfolioSystemV3 signal on historical TwelveData
candles.  Unlike backtest_twelvedata.py (which re-codes a 4-indicator
proxy), this script imports the production engine directly and calls
generate_signal() at every decision point — exactly as the live server
does — but with pre-fetched data so no live API calls occur during the
walk-forward loop.

Walk-forward design
-------------------
  • Fetch 1 000+ 4H candles for XAUUSD and XAUEUR from TwelveData.
  • Also fetch 1H, Daily, and Weekly candles for MTF confirmation.
  • Walk forward one 4H candle at a time (warmup = first 100 candles).
  • At each step, call HybridPortfolioSystemV3.generate_signal() with:
      - df_4h   : rolling 100-candle window ending at current candle
      - df_daily: rolling 100-candle window of daily data
      - MTF     : analyze_sync() with pre-fetched 1H / Daily / Weekly slices
  • Filter signals by confidence >= 62 %.
  • Simulate the full V4 trade lifecycle (BE, partial closes, trailing stop).

Splits
------
  • First 60 % of candles → in-sample
  • Last  40 % of candles → out-of-sample

Baseline
--------
  • Random strategy: 50/50 BUY/SELL at the same decision points, same
    TP/SL/costs/lifecycle.  Answers: "is there any edge over coin-flip?"

Output
------
  • Comprehensive report printed to stdout.
  • Full results (strategy + random + trade list) saved to MongoDB.

Usage
-----
    python backtest_production_signal.py

Environment variables
---------------------
    TWELVEDATA_API_KEY   — TwelveData API key (required for real data)
    MONGO_URL            — MongoDB connection string (optional)
    DB_NAME              — MongoDB database name (default: gold_signals_v4)
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import json
import logging
import math
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePath
from typing import Callable, Dict, List, Optional, Tuple, Any

import numpy as np
import pandas as pd

import backtest_validation as _bv
from d1_session import d1_close_utc
from fx_conversion import EurUsdH1Series
import fx_conversion as _fxc
import fx_audit_writer as _fxaw
from ml_engine import mean_reversion_research_config as _mrrc
from ml_engine import research_weekend_policy as _rwp
from ml_engine.mean_reversion_trend_gated import trend_gate as _trend_gate

# ---------------------------------------------------------------------------
# Path setup — allow running from repo root or backend/
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# ---------------------------------------------------------------------------
# Production engine imports
# ---------------------------------------------------------------------------
try:
    from ml_engine.hybrid_portfolio_system_v3 import HybridPortfolioSystemV3
    from ml_engine.multi_timeframe_confirmation import MultiTimeframeConfirmation
    _PRODUCTION_AVAILABLE = True
except ImportError as _imp_err:
    print(f"⚠  Could not import production engine: {_imp_err}", flush=True)
    print("   Ensure you are running from the backend/ directory or that", flush=True)
    print("   ml_engine/ is on PYTHONPATH.", flush=True)
    _PRODUCTION_AVAILABLE = False

# ---------------------------------------------------------------------------
# MongoDB
# ---------------------------------------------------------------------------
try:
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError
    _PYMONGO_AVAILABLE = True
except ImportError:
    _PYMONGO_AVAILABLE = False

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.WARNING,          # Suppress verbose engine logs during backtest
    format="%(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("backtest_production")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PAIRS: Dict[str, Dict] = {
    "XAUUSD": {
        "symbol":     "XAU/USD",
        "decimals":   2,
        "pip_value":  0.1,
        "atr_sl":     1.5,   # SL = 1.5 × ATR (matches position_calculator)
        "atr_tp1":    0.5,   # TP1 = 0.5 × ATR (quick profit)
        "atr_tp2":    1.0,   # TP2 = 1.0 × ATR (medium target)
        "atr_tp3":    1.5,   # TP3 = 1.5 × ATR (1:1 R:R)
        "spread":     0.30,
        "commission": 0.10,
        "slippage":   0.10,
    },
    "XAUEUR": {
        "symbol":     "XAU/EUR",
        "decimals":   2,
        "pip_value":  0.1,
        "atr_sl":     1.5,
        "atr_tp1":    0.5,
        "atr_tp2":    1.0,
        "atr_tp3":    1.5,
        "spread":     0.35,
        "commission": 0.10,
        "slippage":   0.12,
    },
}

# Partial-profit schedule (mirrors trade_manager.py)
PARTIAL_SIZES: Dict[str, float] = {
    "TP1": 0.50,
    "TP2": 0.30,
    "TP3": 0.20,
}

# ---------------------------------------------------------------------------
# Experiment overrides (all optional; defaults reproduce the production setup)
#   BT_ATR_SL / BT_ATR_TP1 / BT_ATR_TP2 / BT_ATR_TP3 : exit distances in ATR
#   BT_BE_R            : breakeven trigger in ATR (default 0.5)
#   BT_ONE_AT_A_TIME   : "1" = skip a new entry while the previous trade of
#                        that pair is still open (default: enter on every signal)
#   MIN_CONFIDENCE    : gate 2 minimum confidence in percent (default 60, as production)
# ---------------------------------------------------------------------------
def _env_float(name: str) -> Optional[float]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


for _cfg in PAIRS.values():
    for _key, _env in (("atr_sl", "BT_ATR_SL"), ("atr_tp1", "BT_ATR_TP1"),
                       ("atr_tp2", "BT_ATR_TP2"), ("atr_tp3", "BT_ATR_TP3")):
        _v = _env_float(_env)
        if _v is not None and _v > 0:
            _cfg[_key] = _v

# ── Research config (Task 5). Default "baseline" changes nothing. ────────────
# BT_RESEARCH_CONFIG: baseline | trend_only | exit_only | combined. Invalid -> ValueError.
RESEARCH_CONFIG = _mrrc.resolve(os.environ.get("BT_RESEARCH_CONFIG"))
_RESEARCH_TREND_GATE: bool = RESEARCH_CONFIG.trend_gate
_RESEARCH_TREND_REJECTS: Dict[str, int] = {}
_RESEARCH_ATR_TP3 = _mrrc.exit_atr_tp3(RESEARCH_CONFIG)
if _RESEARCH_ATR_TP3 is not None:
    if os.environ.get("BT_ATR_TP3", "").strip():
        raise ValueError("BT_ATR_TP3 and a tp3_2r BT_RESEARCH_CONFIG both set the final target; unset one")
    for _cfg in PAIRS.values():
        _cfg["atr_tp3"] = _RESEARCH_ATR_TP3

# ── Instrument selection (Task 6). Unset = all PAIRS (production default, unchanged). ──
# BT_INSTRUMENT: comma list of XAUUSD / XAUEUR. Empty, unknown or duplicate -> ValueError.
_INSTRUMENT_CHOICES = ("XAUUSD", "XAUEUR")


def select_instruments(raw: Optional[str]) -> Tuple[str, ...]:
    if raw is None:
        return tuple(PAIRS)
    items = [s.strip().upper() for s in raw.split(",")]
    if not raw.strip() or any(s == "" for s in items):
        raise ValueError("BT_INSTRUMENT is empty; choose XAUUSD, XAUEUR or XAUUSD,XAUEUR")
    unknown = [s for s in items if s not in _INSTRUMENT_CHOICES]
    if unknown:
        raise ValueError(f"BT_INSTRUMENT={unknown} is not valid; choose from {list(_INSTRUMENT_CHOICES)}")
    if len(set(items)) != len(items):
        raise ValueError("BT_INSTRUMENT contains duplicates")
    return tuple(s for s in _INSTRUMENT_CHOICES if s in items)


INSTRUMENTS: Tuple[str, ...] = select_instruments(os.environ.get("BT_INSTRUMENT"))
for _p in list(PAIRS):
    if _p not in INSTRUMENTS:
        del PAIRS[_p]

ONE_AT_A_TIME = os.environ.get("BT_ONE_AT_A_TIME", "").strip().lower() in ("1", "true", "yes", "on")

# ---------------------------------------------------------------------------
# Strategy mode selection
# ---------------------------------------------------------------------------
# Set STRATEGY_MODE env var to choose which approach to backtest.
# Valid values: "mean_reversion", "price_action", "macro_filtered",
#               "consensus", "original", "all"
# "all" runs mean_reversion, price_action, and macro_filtered sequentially
# and prints a comparison table.  Default: "mean_reversion".

# Capture the raw env value before any normalisation so we can log it.
_STRATEGY_MODE_RAW: str = os.environ.get("STRATEGY_MODE", "")
STRATEGY_MODE: str = _STRATEGY_MODE_RAW.strip().lower() if _STRATEGY_MODE_RAW.strip() else "mean_reversion"

# All recognised mode values (used for validation).
_VALID_STRATEGY_MODES: frozenset = frozenset({
    "original",
    "mean_reversion",
    "price_action",
    "macro_filtered",
    "consensus",
    "trend_breakout",
    "ma_adx",
    "pullback",
    "tb_union",
    "tb_confirmed",
    "all",
})

# Emit a startup diagnostic immediately so the log always shows which mode
# was selected, regardless of whether the env var was set correctly.
print(
    f"[STRATEGY_MODE] raw env value: {_STRATEGY_MODE_RAW!r}  →  resolved: {STRATEGY_MODE!r}",
    flush=True,
)
if STRATEGY_MODE not in _VALID_STRATEGY_MODES:
    print(
        f"[STRATEGY_MODE] ⚠  WARNING: {STRATEGY_MODE!r} is not a recognised mode.\n"
        f"  Valid modes: {sorted(_VALID_STRATEGY_MODES)}\n"
        f"  Defaulting to 'mean_reversion'.",
        flush=True,
    )
    STRATEGY_MODE = "mean_reversion"

# Per-mode confidence thresholds (lower than the original 70% because these
# engines have lower base confidence by design)
_MODE_CONFIDENCE_THRESHOLDS: Dict[str, float] = {
    "original":       70.0,
    "mean_reversion": 60.0,
    "price_action":   65.0,
    "macro_filtered": 60.0,
    "consensus":      62.0,
    "trend_breakout": 50.0,
    "ma_adx":         50.0,
    "pullback":       50.0,
    "tb_union":       50.0,
    "tb_confirmed":   70.0,   # the old logic keeps its own 70% gate
}


def _confidence_threshold_for_mode(mode: str) -> float:
    """Return the minimum confidence threshold for a given strategy mode."""
    override = os.environ.get("BT_CONF_THRESHOLD", "").strip()
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    return _MODE_CONFIDENCE_THRESHOLDS.get(mode, 60.0)


# Backtest parameters
# NOTE: CONFIDENCE_THRESHOLD is set here for the initial/single-mode case.
# When STRATEGY_MODE="all", each mode uses its own per-mode threshold via
# _confidence_threshold_for_mode(mode) inside _run_single_mode().
CONFIDENCE_THRESHOLD  = _confidence_threshold_for_mode(STRATEGY_MODE)
ATR_PERIOD            = 14      # Wilder ATR period
class CorrelationFeedError(RuntimeError):
    """Raised when a correlation feed has off-grid 4H bars. Zero tolerance: the run stops."""


WARMUP_CANDLES        = 100     # Candles skipped at start for indicator warmup
ROLLING_WINDOW_4H     = 100     # Rolling 4H window fed to generate_signal()
ROLLING_WINDOW_DAILY  = 100     # Rolling daily window fed to generate_signal()
TIMEOUT_CANDLES       = 60      # Max candles before trade timeout
TRAIL_ATR_MULT        = _env_float("BT_TRAIL_ATR") or 1.0   # Trailing-stop distance (multiples of ATR)
BE_ACTIVATION_R       = _env_float("BT_BE_R") or 0.5   # Breakeven trigger (multiples of ATR)
ACCOUNT_BALANCE       = 10_000.0
RISK_PER_TRADE_PCT    = 1.0     # % of account risked per trade

# Strategy-ledger accounting (Stage 4D). Legacy is the default and reproduces the
# historical arithmetic exactly. Corrected USD accounting is opt-in only: it must be
# passed explicitly (see _run_walkforward(accounting=...)); nothing activates it automatically.
ACCOUNTING_LEGACY = "legacy"
ACCOUNTING_USD_CORRECTED = "usd_corrected"
_ACCOUNTING_MODES = (ACCOUNTING_LEGACY, ACCOUNTING_USD_CORRECTED)


@dataclass(frozen=True)
class StrategyAccounting:
    """Explicit strategy-ledger accounting configuration.

    mode "legacy": original arithmetic; EUR-quoted instruments stay native EUR; no FX used.
    mode "usd_corrected": USD account for every instrument. The quote currency alone does not
    decide the account; the mode does. USD-quoted instruments use identity conversion with no
    provider access. EUR-quoted instruments require the injected EurUsdH1Series `fx` and
    complete timestamps, and fail before simulation otherwise. partial_exit_accounting is
    "per_fill" in this mode.
    """
    mode: str = ACCOUNTING_LEGACY
    fx: Optional[EurUsdH1Series] = None

    def __post_init__(self) -> None:
        if self.mode not in _ACCOUNTING_MODES:
            raise ValueError(f"unknown strategy accounting mode {self.mode!r}; use one of {_ACCOUNTING_MODES}")
        if self.fx is not None and not isinstance(self.fx, EurUsdH1Series):
            raise TypeError("StrategyAccounting.fx must be an EurUsdH1Series or None")


STRATEGY_ACCOUNTING = StrategyAccounting()  # legacy default

# Research-only selection (Stage 4E). Environment variable BT_ACCOUNTING_MODE, read only by the
# backtest entry point. Empty or unset means legacy. Production live code never reads it.
ACCOUNTING_MODE_ENV = "BT_ACCOUNTING_MODE"


# Explicit historical EURUSD input for corrected accounting of EUR-quoted pairs (Stage 7B).
FX_HISTORY_PATH_ENV = "BT_FX_HISTORY_PATH"
FX_HISTORY_SHA256_ENV = "BT_FX_HISTORY_SHA256"
FX_COVERAGE_END_ENV = "BT_FX_COVERAGE_END_UTC"


def _historical_fx_from_env(env: Any, pair: str) -> EurUsdH1Series:
    """Load and validate the explicit historical EURUSD input for a corrected EUR-quoted run.

    All three variables are required. Absence raises ValueError; a checksum mismatch, invalid file
    or coverage shortfall raises the loader's FxError. Every failure is before simulation, and there
    is no fallback to legacy EUR accounting. Legacy mode never reaches this function.
    """
    from datetime import datetime, timezone
    from fx_history_loader import (
        CONVERSION_EARLIEST_H1_ENTRY_UTC,
        CONVERSION_LATEST_VALUATION_UTC,
        check_conversion_coverage,
        load_canonical_fx_h1,
    )
    path = (env.get(FX_HISTORY_PATH_ENV) or "").strip()
    sha = (env.get(FX_HISTORY_SHA256_ENV) or "").strip()
    cov_raw = (env.get(FX_COVERAGE_END_ENV) or "").strip()
    if not (path and sha and cov_raw):
        raise ValueError(f"usd_corrected accounting for {pair} requires {FX_HISTORY_PATH_ENV}, "
                         f"{FX_HISTORY_SHA256_ENV} and {FX_COVERAGE_END_ENV}; no legacy EUR fallback")
    try:
        cov = datetime.strptime(cov_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"{FX_COVERAGE_END_ENV}={cov_raw!r} must be 'YYYY-MM-DD HH:MM:SS' UTC") from exc
    loaded = load_canonical_fx_h1(path, sha, cov)
    check_conversion_coverage(loaded, CONVERSION_EARLIEST_H1_ENTRY_UTC, CONVERSION_LATEST_VALUATION_UTC)
    return loaded.series


def accounting_from_env(env: Any, pair: Optional[str] = None,
                        fx: Optional[EurUsdH1Series] = None) -> StrategyAccounting:
    """Resolve StrategyAccounting from BT_ACCOUNTING_MODE with no silent fallback.

    legacy (default): returns the legacy configuration; no audit directory or provider needed.
    usd_corrected: requires BT_FX_AUDIT_DIR (non-empty). For a EUR-quoted pair (XAUEUR) an injected
    EurUsdH1Series `fx` is required. For a USD-quoted pair (XAUUSD) `fx` is discarded and never
    accessed. Any other value raises ValueError immediately.
    """
    raw = (env.get(ACCOUNTING_MODE_ENV) or "").strip().lower()
    if raw == "":
        raw = ACCOUNTING_LEGACY
    if raw not in _ACCOUNTING_MODES:
        raise ValueError(f"{ACCOUNTING_MODE_ENV}={raw!r} is not a known mode; use one of {_ACCOUNTING_MODES}")
    if raw == ACCOUNTING_LEGACY:
        return StrategyAccounting(mode=ACCOUNTING_LEGACY)
    if not (env.get("BT_FX_AUDIT_DIR") or "").strip():
        raise ValueError("usd_corrected accounting requires BT_FX_AUDIT_DIR (a valid audit destination)")
    if pair is not None:
        quote = LOT_SPECS[pair].quote_ccy
        if quote == "EUR" and fx is None:
            fx = _historical_fx_from_env(env, pair)
        if quote == "USD":
            fx = None  # identity conversion: no provider access
    return StrategyAccounting(mode=ACCOUNTING_USD_CORRECTED, fx=fx)


def _strategy_ledger_kwargs(pair: str, acct: StrategyAccounting, entry_open_utc, scheduled_close_utc,
                            n_bars: int) -> Dict[str, Any]:
    """Extra keyword arguments for one strategy ledger (merged over the common caps).

    Legacy returns {} so the historical call is unchanged. Corrected USD accounting:
      * USD quote: account USD, fx None (provider never touched), per_fill partial accounting.
      * EUR quote: requires acct.fx (EurUsdH1Series) and both timestamp arrays of length n_bars.
        Raises ValueError before any simulation. Never falls back to native EUR.
      * any other quote: ValueError.
    """
    if acct.mode == ACCOUNTING_LEGACY:
        return {}
    quote = LOT_SPECS[pair].quote_ccy
    if quote == "USD":
        return {"account_currency": "USD", "fx": None, "partial_exit_accounting": "per_fill"}
    if quote == "EUR":
        if acct.fx is None:
            raise ValueError(f"{pair}: corrected USD accounting needs an EurUsdH1Series provider; none given")
        if entry_open_utc is None or scheduled_close_utc is None:
            raise ValueError(f"{pair}: corrected USD accounting needs entry-open and scheduled-close timestamps")
        if len(entry_open_utc) != n_bars or len(scheduled_close_utc) != n_bars:
            raise ValueError(f"{pair}: timestamp arrays must cover all {n_bars} bars")
        return {"account_currency": "USD", "fx": acct.fx, "partial_exit_accounting": "per_fill"}
    raise ValueError(f"{pair}: unsupported quote currency {quote!r} for strategy accounting")
IN_SAMPLE_RATIO       = 0.60    # First 60 % = in-sample


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


# BACKTEST_CANDLES: number of 4H candles to test (default 1000 = about 8 months).
#   Above 1000 the other timeframes are fetched in proportion, in pages.
# BACKTEST_FOLDS: when >= 2, the trades are also split into that many equal
#   time windows and reported per window (robustness check). Default 0 = off.
FETCH_OUTPUTSIZE      = _env_int("BACKTEST_CANDLES", 1000, 300, 15000)
ROLLING_FOLDS         = _env_int("BACKTEST_FOLDS", 0, 0, 12)  # legacy; retired from primary (Task 60)
# Task 60: trade classes returned by _bv.classify_trade_ts (train/validation/OOS, plus exclusions).
_CLASS_KEYS = (_bv.PURGE_KEEP_TRAIN, _bv.PERIOD_VALIDATION, _bv.PURGE_KEEP_TEST,
               _bv.PURGE_CROSSING, _bv.PURGE_EMBARGO, _bv.PURGE_OUTSIDE)
# Portfolio caps: applied to the STRATEGY arm's ledger only. The random baseline is
# never passed through the ledger and is uncapped (unchanged by this switch).
#   BT_MAX_CONCURRENT    : max simultaneously open positions (default 3, assumption to review)
#   BT_MAX_EXPOSURE_PCT  : max open notional as % of equity (default 200, assumption to review)
#   BT_CAPS_ENABLED      : unset or any value other than 0/false/no/off -> caps on (default).
#                          0/false/no/off -> CAPACITY and EXPOSURE checks bypassed for research
#                          comparisons. Other rejections (SIZE, BELOW_MIN_LOT, ABOVE_MAX_LOT) stay active.
MAX_CONCURRENT_POSITIONS = _env_int("BT_MAX_CONCURRENT", 3, 1, 50)
MAX_EXPOSURE_PCT         = _env_float("BT_MAX_EXPOSURE_PCT") or 200.0
CAPS_ENABLED = os.environ.get("BT_CAPS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
# BT_SPLIT_POLICY: date (default, unchanged) or index (baseline 283287c split by decision index).
#   index: split_idx = int(n_primary * IN_SAMPLE_RATIO); no embargo/outside skip; IS = decision_idx < split,
#   OOS = decision_idx >= split; separate ledgers; random baseline not computed (see report).
SPLIT_POLICY = (os.environ.get("BT_SPLIT_POLICY", "date") or "date").strip().lower()
if SPLIT_POLICY not in ("date", "index"):
    raise ValueError(f"BT_SPLIT_POLICY must be 'date' or 'index', got {SPLIT_POLICY!r}")

# Calendar filter for backtests. Only "disabled" is implemented: no validated historical
# calendar dataset exists, and the live feed is current-week only, so it must not be used.
CALENDAR_MODE = (os.environ.get("BT_CALENDAR_MODE", "disabled") or "disabled").strip().lower()
if CALENDAR_MODE != "disabled":
    raise ValueError("BT_CALENDAR_MODE must be 'disabled': no historical calendar dataset is implemented")

# PROVISIONAL broker lot specs (research only). contract_size 100 is a USER-REPORTED
# MT5 value (live account, Vantage Markets (Pty) Ltd). UNIT UNCONFIRMED: not verified as
# troy ounces. min/step/max lot likewise user-reported. Do not treat as broker-executable.
# PROVISIONAL — USER-REPORTED MT5 VALUE; UNIT UNCONFIRMED
LOT_SPECS = {
    "XAUUSD": _bv.LotSpec(symbol="XAU/USD", quote_ccy="USD", contract_size=100.0,
                          min_lot=0.01, lot_step=0.01, max_lot=100.0, provisional=True),
    "XAUEUR": _bv.LotSpec(symbol="XAU/EUR", quote_ccy="EUR", contract_size=100.0,
                          min_lot=0.01, lot_step=0.01, max_lot=100.0, provisional=True),
}
_TD_PAGE_SIZE         = 5000    # TwelveData maximum outputsize per request
TWELVEDATA_BASE_URL   = "https://api.twelvedata.com/time_series"


# TwelveData interval strings
TF_4H     = "4h"
TF_1H     = "1h"
TF_DAILY  = "1day"
TF_WEEKLY = "1week"

# Correlation assets fetched alongside primary symbols for USD-regime filtering.
# XAUUSD is highly correlated with DXY; without these the correlation engine
# receives price_data=None and is completely disabled.
CORRELATION_ASSETS = ["DXY", "EURUSD", "GBPUSD", "USDJPY"]

# TwelveData symbol strings for correlation assets (as accepted by the API)
_CORR_SYMBOL_MAP: Dict[str, str] = {
    "DXY":    "DXY",
    "EURUSD": "EUR/USD",
    "GBPUSD": "GBP/USD",
    "USDJPY": "USD/JPY",
}

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class Trade:
    """One simulated trade through the full V4 lifecycle."""
    pair:           str
    direction:      str           # "BUY" or "SELL"
    entry_price:    float
    entry_time:     datetime
    sl_price:       float
    tp1_price:      float
    tp2_price:      float
    tp3_price:      float
    atr_at_entry:   float
    cost_per_unit:  float
    candle_idx:     int           # Index in the 4H candle array
    confidence:     float         # Signal confidence (%)
    signal_source:  str           # "strategy" or "random"
    tags:           List[str] = field(default_factory=list)  # reason tags (see backtest_validation.reason_tags)
    entry_cost_per_unit: float = 0.0   # spread/2 + slippage + commission, entry side (price units)
    exit_cost_per_unit:  float = 0.0   # same, exit side
    exit_index:     Optional[int] = None  # 4H bar index of the final exit

    # Lifecycle state
    current_sl:     float = 0.0
    be_activated:   bool  = False
    tp1_hit:        bool  = False
    tp2_hit:        bool  = False
    tp3_hit:        bool  = False
    ts_active:      bool  = False

    # Outcome
    exit_price:     Optional[float]    = None
    exit_time:      Optional[datetime] = None
    # Reporting only: Sydney scheduled close of the exit H4 bar (not the exact intrabar fill instant).
    exit_bar_close_utc: Optional[datetime] = None
    # Timeframe of the bars the exit was walked on ("4h" or "1h"); reporting only.
    exit_bar_tf:    Optional[str] = None
    result:         str = "ACTIVE"
    # Gap reporting only (does not affect execution). Set when the SL branch fills.
    exit_is_stop:   bool  = False

    # Timestamps (UTC). entry_time stays the signal-bar OPEN label. decision_time is
    # the scheduled end of the signal bar (the snapshot the signal was made at).
    # fill_time is the open of the next executable bar; it can differ from
    # decision_time across a market closure.
    decision_time:  Optional[datetime] = None
    fill_time:      Optional[datetime] = None
    stop_level:     Optional[float] = None   # stop price in force at the fill (current_sl)

    # P&L (price units, before position sizing)
    gross_pnl:      float = 0.0
    net_pnl:        float = 0.0
    partial_pnl:    float = 0.0
    remaining_pos:  float = 1.0
    max_adverse:    float = 0.0
    max_favourable: float = 0.0

    # Accounting record (reporting only; does not affect execution).
    # partial_fills: one entry per realised partial exit, in order:
    #   {"level": "TP1"|"TP2", "fraction": float, "price": float, "pnl_per_unit": float}
    partial_fills:  List[Dict] = field(default_factory=list)
    # Stage 4B fill records, appended at the point of simulated execution (reporting and
    # accounting input only). One entry per execution, in execution order:
    #   {"fill_type": "TP1"|"TP2"|"TP3"|"SL"|"BE"|"TIMEOUT", "candle_index": int,
    #    "scheduled_close_utc": datetime, "price": float, "closed_fraction": float,
    #    "remaining_fraction": float, "gross_per_unit": float}
    # gross_per_unit is the UNWEIGHTED price-unit move per ORIGINAL unit (pre-cost), i.e. pnl_pts.
    # The closed fraction is NOT included; consumers multiply by closed_fraction (or closed units)
    # exactly once. Sum over fills of closed_fraction * gross_per_unit equals trade.gross_pnl.
    fills:          List[Dict] = field(default_factory=list)
    sl_price_initial: float = 0.0     # stop distance reference for R (set in __post_init__)
    initial_risk_per_unit: float = 0.0
    r_net:          Optional[float] = None   # net R_trade, see compute_r_net()
    profitable:     Optional[bool]  = None   # True when net_pnl > 0 (final net only)
    # Structured final leg: {"reason", "price", "fraction", "pnl_per_unit"} (set in every terminal branch)
    final_exit:     Optional[Dict] = None
    accounting_check: Optional[Dict] = None  # reconciliation results, see _finalise_accounting()
    exit_verification: Optional[Dict] = None # configured-vs-actual exit multipliers, see verify_exit_multipliers()

    def __post_init__(self) -> None:
        self.current_sl = self.sl_price
        self.sl_price_initial = self.sl_price
        self.initial_risk_per_unit = abs(self.entry_price - self.sl_price)


@dataclass
class SplitStats:
    """Statistics for one data split (in-sample or out-of-sample)."""
    label:            str
    total_trades:     int   = 0
    wins:             int   = 0
    losses:           int   = 0
    timeouts:         int   = 0
    be_exits:         int   = 0
    win_rate:         float = 0.0
    gross_pnl:        float = 0.0
    net_pnl:          float = 0.0
    total_costs:      float = 0.0
    entry_costs:      float = 0.0   # ledger entry costs in ledger currency (reporting only)
    exit_costs:       float = 0.0   # ledger exit costs in ledger currency (reporting only)
    profit_factor:    float = 0.0
    sharpe_ratio:     float = 0.0
    max_drawdown_pct: float = 0.0
    max_drawdown_usd: float = 0.0
    final_balance:    float = 0.0
    return_pct:       float = 0.0
    be_activations:   int   = 0
    partial_closes:   int   = 0
    equity_curve:     List[float] = field(default_factory=list)
    monthly_pnl:      Dict[str, float] = field(default_factory=dict)
    trades:           List[Trade] = field(default_factory=list)
    start_balance:    float = 0.0
    accepted_trades:  int   = 0
    rejected_trades:  int   = 0
    # Additive R / accounting summary (reporting only; wins/losses/net/PF unchanged)
    profitable_trades:           int   = 0
    r_net_total:                 float = 0.0
    r_net_avg:                   float = 0.0
    # Sum of ledger booked R (Booked.r_multiple = booked_net / price_risk) over accepted trades.
    booked_r_total:              Optional[float] = None
    accounting_failures:         int   = 0
    exit_verification_failures:  int   = 0
    rejections:       Dict[str, int] = field(default_factory=dict)
    caps_enabled:     bool = True   # False: CAPACITY/EXPOSURE checks were bypassed (BT_CAPS_ENABLED=false)
    # Cumulative ledger risk (NOT max drawdown, NOT realised loss). Keys from
    # PortfolioResult.risk_summary(); plus 'ccy' = ledger monetary (account) currency, NOT the
    # instrument quote currency (that is quote_currency in the reporting block). '' = not established.
    risk:             Dict[str, Any] = field(default_factory=dict)


MACRO_BUCKETS = ("valid", "neutral_dxy_unavailable", "neutral_timing_unverified", "other")
_MACRO_REASON_BUCKET = {
    "valid": "valid",
    "dxy_unavailable": "neutral_dxy_unavailable",
    "timing_unverified": "neutral_timing_unverified",
}

@dataclass
class PairResult:
    """Full backtest result for one pair."""
    pair:                 str
    data_source:          str
    candles_4h:           int
    split_idx:            int           # Index where validation begins (training ends here)
    oos_start_idx:        int = 0       # Index where out-of-sample begins (B2)
    validation:           SplitStats = field(default_factory=lambda: SplitStats("validation"))
    embargo_excluded:     int = 0       # decision bars in an embargo window (never simulated)
    outside_excluded:     int = 0       # decision bars outside the interval (never simulated)
    sample_status:        Dict[str, str] = field(default_factory=dict)  # per period, spec 14
    in_sample:            SplitStats = field(default_factory=lambda: SplitStats("in-sample"))
    out_sample:           SplitStats = field(default_factory=lambda: SplitStats("out-of-sample"))
    random_cells:         Dict = field(default_factory=dict)   # Task 63 per-cell seed baselines
    atr_mean:             float = 0.0
    atr_min:              float = 0.0
    atr_max:              float = 0.0
    signals_raw:          int   = 0     # Signals before confidence filter
    signals_used:         int   = 0     # Signals after confidence filter
    strategy_mode:        str   = ""    # Mode used for this result (e.g. "mean_reversion")
    confidence_threshold: float = 0.0  # Confidence threshold applied for this mode
    folds:                List[Dict[str, Any]] = field(default_factory=list)  # rolling windows
    purge_dropped:        int = 0                                              # strategy decisions not kept (any reason)
    purge_breakdown:      Dict[str, Dict[str, int]] = field(default_factory=dict)  # per arm, per purge reason
    split_policy:         str = "date"                 # BT_SPLIT_POLICY in effect for this run
    index_split_idx:      Optional[int] = None         # index policy: int(n_primary * IN_SAMPLE_RATIO)
    # Primary H4 bars in the full frame with no valid scheduled close (excluded from every window
    # and decision). None when the primary timeframe is not 4h (H4 validation does not run).
    h4_rejected_bar_count: Optional[int] = None
    effective_config:     Dict = field(default_factory=dict)  # effective switches, CSV SHA-256, frame summary
    portfolio:            Dict[str, Any] = field(default_factory=dict)         # ledger results per arm and split
    calendar_mode:        str = ""
    macro_counts:         Dict[str, int] = field(default_factory=lambda: {k: 0 for k in MACRO_BUCKETS})  # reporting only, one bucket per decision
    calendar_status:      str = ""
    calendar_checks_skipped: int = 0
    # Stage 4E: corrected-mode accounting and the compact reference to its verified audit run.
    # audit_ref is set only from a verified COMPLETE manifest (see _audit_reference).
    accounting_mode:      str = ACCOUNTING_LEGACY
    audit_ref:            Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# TwelveData fetch helpers
# ---------------------------------------------------------------------------

def _fetch_raw(
    symbol: str,
    interval: str,
    outputsize: int,
    api_key: str,
    end_date: Optional[str] = None,
    _retry: int = 0,
) -> Optional[List[Dict]]:
    """Fetch raw OHLCV values from TwelveData REST API (stdlib only)."""
    if not api_key:
        return None
    query = {
        "symbol":     symbol,
        "interval":   interval,
        "outputsize": outputsize,
        "apikey":     api_key,
        "format":     "JSON",
    }
    if end_date:
        query["end_date"] = end_date
    params = urllib.parse.urlencode(query)
    url = f"{TWELVEDATA_BASE_URL}?{params}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "GoldBacktest/2.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if "values" not in data:
            msg = data.get("message", data.get("status", "unknown"))
            print(f"    ✗ TwelveData [{symbol}/{interval}]: {msg}", flush=True)
            if _retry < 2 and "credits" in str(msg).lower():
                print("      (per-minute credit limit — waiting 62s and retrying)", flush=True)
                time.sleep(62)
                return _fetch_raw(symbol, interval, outputsize, api_key, end_date, _retry + 1)
            return None
        return data["values"]
    except urllib.error.HTTPError as exc:
        print(f"    ✗ HTTP {exc.code} [{symbol}/{interval}]: {exc.reason}", flush=True)
        return None
    except urllib.error.URLError as exc:
        print(f"    ✗ Network error [{symbol}/{interval}]: {exc.reason}", flush=True)
        return None
    except Exception as exc:
        print(f"    ✗ Fetch error [{symbol}/{interval}]: {exc}", flush=True)
        return None


def _raw_to_df(raw_values: List[Dict]) -> pd.DataFrame:
    """
    Convert TwelveData raw value list to a chronological DataFrame.

    Columns: datetime (UTC), open, high, low, close, volume
    """
    rows = []
    bad = 0
    for v in reversed(raw_values):          # API returns newest-first
        try:
            dt = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            rows.append({
                "datetime": dt,
                "open":     float(v["open"]),
                "high":     float(v["high"]),
                "low":      float(v["low"]),
                "close":    float(v["close"]),
                "volume":   float(v.get("volume", 0) or 0),
            })
        except (KeyError, ValueError, TypeError):
            bad += 1
    # Fail safe: an unreadable row is not silently skipped. Skipping would shift the bar
    # grid and could make a later bar look like the one that closed earlier.
    if bad:
        raise ValueError(f"{bad} candle row(s) with unparseable datetime/OHLC; refusing partial series")
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df = df.sort_values("datetime").reset_index(drop=True)
    if df["datetime"].duplicated().any():
        raise ValueError("duplicate candle timestamps in feed; refusing ambiguous series")
    return df


def _fetch_paged(
    symbol: str,
    interval: str,
    total: int,
    api_key: str,
    sleep_s: float = 1.2,
) -> Optional[List[Dict]]:
    """Fetch up to *total* candles, newest first, paging backwards with end_date."""
    out: List[Dict] = []
    seen = set()
    end_date: Optional[str] = None
    while len(out) < total:
        size = min(_TD_PAGE_SIZE, total - len(out))
        raw = _fetch_raw(symbol, interval, size, api_key, end_date=end_date)
        if not raw:
            break
        new = [v for v in raw if v.get("datetime") not in seen]
        if not new:
            break
        for v in new:
            seen.add(v.get("datetime"))
        out.extend(new)
        if len(raw) < size:
            break                      # reached the start of the history
        end_date = raw[-1]["datetime"]  # oldest candle of this page
        time.sleep(sleep_s)
    return out or None


def _tf_size(tf: str, n_4h: int) -> int:
    """Candles to request for one timeframe so it covers the 4H span."""
    if n_4h <= 1000:                   # default run: unchanged behaviour
        return min(n_4h, 200) if tf == TF_WEEKLY else n_4h
    if tf == TF_4H:
        return n_4h
    if tf == TF_1H:
        return n_4h * 4
    if tf == TF_DAILY:
        return max(1000, n_4h // 5 + 100)
    return 200


def fetch_all_timeframes(
    symbol_td: str,
    api_key: str,
    outputsize: int = FETCH_OUTPUTSIZE,
    rate_limit_sleep: float = 1.2,
) -> Dict[str, Optional[pd.DataFrame]]:
    """
    Fetch 1H, 4H, Daily, and Weekly candles for one symbol.

    Returns a dict keyed by timeframe string.
    """
    result: Dict[str, Optional[pd.DataFrame]] = {}
    for tf in [TF_4H, TF_1H, TF_DAILY, TF_WEEKLY]:
        size = _tf_size(tf, outputsize)
        print(f"    → Fetching {size} {tf} candles for {symbol_td} …", flush=True)
        raw = _fetch_paged(symbol_td, tf, size, api_key, rate_limit_sleep)
        if raw:
            try:
                df = _raw_to_df(raw)
            except ValueError as exc:
                print(f"      ✗ {symbol_td}/{tf}: {exc}", flush=True)
                df = pd.DataFrame()
            if len(df) > 0:
                result[tf] = df
                print(f"      ✓ {len(df)} candles  "
                      f"({df['datetime'].iloc[0].date()} → {df['datetime'].iloc[-1].date()})",
                      flush=True)
            else:
                result[tf] = None
                print(f"      ✗ No valid candles for {symbol_td}/{tf}", flush=True)
        else:
            result[tf] = None
            print(f"      ✗ No data for {symbol_td}/{tf}", flush=True)
        time.sleep(rate_limit_sleep)
    return result


def fetch_correlation_assets(
    api_key: str,
    outputsize: int = FETCH_OUTPUTSIZE,
    rate_limit_sleep: float = 1.2,
) -> Dict[str, Optional[pd.DataFrame]]:
    """
    Fetch 4H candles for DXY, EURUSD, GBPUSD, USDJPY.

    These are used to build the price_data dict passed to generate_signal()
    so the correlation engine can filter signals based on USD-regime changes.
    Only 4H is fetched (matching the primary signal timeframe) to keep the
    backtest fast.

    Returns a dict keyed by short symbol name (e.g. "DXY", "EURUSD").
    """
    result: Dict[str, Optional[pd.DataFrame]] = {}
    print(f"\n  Fetching correlation assets ({', '.join(CORRELATION_ASSETS)}) …", flush=True)
    for short_name in CORRELATION_ASSETS:
        td_symbol = _CORR_SYMBOL_MAP[short_name]
        print(f"    → Fetching {outputsize} {TF_4H} candles for {td_symbol} …", flush=True)
        raw = _fetch_paged(td_symbol, TF_4H, outputsize, api_key, rate_limit_sleep)
        if raw:
            try:
                df = _raw_to_df(raw)
            except ValueError as exc:
                print(f"      ✗ {td_symbol}/{TF_4H}: {exc}", flush=True)
                df = pd.DataFrame()
            if len(df) > 0:
                result[short_name] = df
                print(
                    f"      ✓ {len(df)} candles  "
                    f"({df['datetime'].iloc[0].date()} → {df['datetime'].iloc[-1].date()})",
                    flush=True,
                )
            else:
                result[short_name] = None
                print(f"      ✗ No valid candles for {td_symbol}/{TF_4H}", flush=True)
        else:
            result[short_name] = None
            print(f"      ✗ No data for {td_symbol}/{TF_4H}", flush=True)
        time.sleep(rate_limit_sleep)

    fetched = [k for k, v in result.items() if v is not None]
    print(
        f"  Correlation assets fetched: {len(fetched)}/{len(CORRELATION_ASSETS)}"
        + (f"  ({', '.join(fetched)})" if fetched else "  (none — correlation engine will be disabled)"),
        flush=True,
    )
    return result


# ---------------------------------------------------------------------------
# ATR calculation (Wilder smoothing)
# ---------------------------------------------------------------------------

def _compute_atr_series(df: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    """Return a Series of Wilder ATR values aligned to df's index."""
    high  = df["high"].values
    low   = df["low"].values
    close = df["close"].values
    n     = len(df)
    atr   = np.full(n, np.nan)

    trs = np.empty(n)
    trs[0] = high[0] - low[0]
    for i in range(1, n):
        trs[i] = max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i]  - close[i - 1]),
        )

    if n < period:
        return pd.Series(atr, index=df.index)

    atr[period - 1] = trs[:period].mean()
    for i in range(period, n):
        atr[i] = (atr[i - 1] * (period - 1) + trs[i]) / period

    return pd.Series(atr, index=df.index)


def _atr_series_executable(df: pd.DataFrame, exec_arr: np.ndarray, period: int = ATR_PERIOD) -> pd.Series:
    """Research weekend policy: Wilder ATR over executable (non-filler) rows only.

    Filler rows never enter the recursion. Values are returned on the original row positions;
    filler rows are NaN. Original index labels and row count are preserved.
    """
    mask = np.asarray(exec_arr, dtype=bool)
    if len(mask) != len(df):
        raise ValueError("exec_arr length must match df rows")
    pos = np.flatnonzero(mask)
    out = pd.Series(np.nan, index=df.index, dtype=float)
    if len(pos):
        out.iloc[pos] = _compute_atr_series(df.iloc[pos].reset_index(drop=True), period).values
    return out


# ---------------------------------------------------------------------------
# Trade lifecycle simulation (identical to backtest_twelvedata.py)
# ---------------------------------------------------------------------------

# Accounting tolerance for reconciliation. Fractions are exact binary values
# (0.5, 0.3, 0.2); price-unit sums are compared at 1e-9 price units.
ACCOUNTING_TOL = 1e-9
R_ACCOUNTING_VERSION = "v1"


def _finalise_accounting(trade: Trade) -> None:
    """
    Reporting only. Sets r_net, profitable and accounting_check from the recorded
    partial fills and final exit. Does not change any P&L or outcome field.

    R_trade = (sum of partial contributions + final contribution - costs) / initial risk per unit.
    Profitable = final net P&L > 0 (never the exit label).
    """
    fe = trade.final_exit
    if fe is None:
        raise ValueError("final_exit must be recorded before accounting is finalised")
    partial_frac    = sum(f["fraction"] for f in trade.partial_fills)
    partial_contrib = sum(f["pnl_per_unit"] * f["fraction"] for f in trade.partial_fills)
    final_contrib   = fe["pnl_per_unit"] * fe["fraction"]
    gross_rec = partial_contrib + final_contrib
    net_rec   = gross_rec - trade.cost_per_unit
    risk      = trade.initial_risk_per_unit
    trade.r_net      = net_rec / risk if risk > 0 else None
    trade.profitable = net_rec > 0
    checks = {
        "fraction_total":  partial_frac + fe["fraction"],
        "fractions_ok":    abs(partial_frac + fe["fraction"] - 1.0) <= ACCOUNTING_TOL,
        "partial_pnl_ok":  abs(partial_contrib - trade.partial_pnl) <= ACCOUNTING_TOL,
        "gross_ok":        abs(gross_rec - trade.gross_pnl) <= ACCOUNTING_TOL,
        "net_ok":          abs(net_rec - trade.net_pnl) <= ACCOUNTING_TOL,
    }
    checks["ok"] = all(checks[k] for k in ("fractions_ok", "partial_pnl_ok", "gross_ok", "net_ok"))
    trade.accounting_check = checks


def verify_exit_multipliers(trade: Trade, cfg: Dict) -> Dict:
    """
    Report-only check that the recorded exit prices match the configured ATR multipliers.
    Tolerance is one price tick (10**-decimals), expressed in ATR units. A zero or
    missing configured multiplier fails. Nothing is changed by this check.
    """
    atr  = trade.atr_at_entry
    tick = 10.0 ** -cfg["decimals"]
    expected = {"sl": cfg["atr_sl"], "tp1": cfg["atr_tp1"],
                "tp2": cfg["atr_tp2"], "tp3": cfg["atr_tp3"]}
    if atr <= 0:
        return {"ok": False, "reason": "atr_at_entry <= 0", "expected": expected}
    actual = {
        "sl":  abs(trade.entry_price - trade.sl_price_initial) / atr,
        "tp1": abs(trade.tp1_price - trade.entry_price) / atr,
        "tp2": abs(trade.tp2_price - trade.entry_price) / atr,
        "tp3": abs(trade.tp3_price - trade.entry_price) / atr,
    }
    tol = tick / atr
    per_level = {k: bool(expected[k] > 0 and abs(actual[k] - expected[k]) <= tol) for k in expected}
    return {"ok": all(per_level.values()), "expected": expected, "actual": actual,
            "tolerance_atr": tol, "per_level_ok": per_level}


def _record_fill(trade: Trade, fill_type: str, candle_index: int, bar_open: datetime,
                 exec_price: float, closed_fraction: float, remaining_fraction: float,
                 pnl_per_unit: float, exit_tf: str) -> None:
    """Append one fill record at the point of simulated execution. Reporting/accounting only.

    pnl_per_unit is the unweighted price move per original unit (not multiplied by the closed
    fraction). Fill gross contribution = closed_fraction * pnl_per_unit.
    """
    trade.fills.append({
        "fill_type": fill_type,
        "candle_index": int(candle_index),
        "scheduled_close_utc": _exit_close_utc(bar_open, exit_tf),
        "price": float(exec_price),
        "closed_fraction": float(closed_fraction),
        "remaining_fraction": float(remaining_fraction),
        "gross_per_unit": float(pnl_per_unit),
    })


def _simulate_trade(
    trade: Trade,
    df_4h: pd.DataFrame,
    entry_idx: int,
    atr_series: pd.Series,
    exit_tf: str = TF_4H,   # timeframe of df_4h (the primary frame); callers pass primary_tf
    executable: Optional[np.ndarray] = None,  # research policy: False = confirmed filler (None = legacy)
) -> Trade:
    """
    Simulate the full V4 trade lifecycle on subsequent 4H candles.

    Lifecycle:
      1. SL hit → LOSS_SL (or BE_EXIT if BE was active)
      2. BE activation at +0.5R
      3. TP1 partial close (50 %), activate BE + trailing stop
      4. Trailing stop update (1 ATR trail after TP1)
      5. TP2 partial close (30 %)
      6. TP3 full close (remaining 20 %)
      7. Timeout after TIMEOUT_CANDLES candles
    """
    atr  = trade.atr_at_entry
    cost = trade.cost_per_unit
    be_trigger = (
        trade.entry_price + BE_ACTIVATION_R * atr
        if trade.direction == "BUY"
        else trade.entry_price - BE_ACTIVATION_R * atr
    )

    n = len(df_4h)
    # Timeout bar: legacy row horizon, or (policy) first executable row at/after the horizon.
    if executable is None:
        _to_i = min(entry_idx + TIMEOUT_CANDLES, n - 1)
    else:
        _to_i = _rwp.timeout_index(executable, entry_idx, TIMEOUT_CANDLES)
    for i in range(entry_idx + 1, _to_i + 1):
        if executable is not None and not executable[i]:
            continue  # filler: never checked for SL/TP/BE/MAE
        high  = float(df_4h["high"].iloc[i])
        low   = float(df_4h["low"].iloc[i])
        close = float(df_4h["close"].iloc[i])
        dt    = df_4h["datetime"].iloc[i]

        # MAE / MFE tracking
        if trade.direction == "BUY":
            adverse    = trade.entry_price - low
            favourable = high - trade.entry_price
        else:
            adverse    = high - trade.entry_price
            favourable = trade.entry_price - low
        trade.max_adverse    = max(trade.max_adverse,    adverse)
        trade.max_favourable = max(trade.max_favourable, favourable)

        # 1. SL hit
        sl_hit = (
            (trade.direction == "BUY"  and low  <= trade.current_sl) or
            (trade.direction == "SELL" and high >= trade.current_sl)
        )
        if sl_hit:
            # Gap-aware fill: if the bar opened through the stop, fill at the open.
            exit_p = _bv.stop_fill_price(
                trade.direction, trade.current_sl,
                float(df_4h["open"].iloc[i]), low, high,
            )
            pnl_pts = (
                (exit_p - trade.entry_price) if trade.direction == "BUY"
                else (trade.entry_price - exit_p)
            )
            trade.gross_pnl  = trade.partial_pnl + pnl_pts * trade.remaining_pos
            trade.net_pnl    = trade.gross_pnl - cost
            trade.exit_price = exit_p
            trade.exit_time  = dt
            _set_exit_close(trade, dt, exit_tf)
            trade.exit_is_stop = True
            trade.stop_level   = trade.current_sl
            trade.result     = "BE_EXIT" if trade.be_activated else "LOSS_SL"
            _record_fill(trade, "BE" if trade.result == "BE_EXIT" else "SL", i, dt, exit_p,
                         trade.remaining_pos, 0.0, pnl_pts, exit_tf)
            trade.final_exit = {"reason": trade.result, "price": exit_p,
                                "fraction": trade.remaining_pos, "pnl_per_unit": pnl_pts}
            _finalise_accounting(trade)
            return trade

        # 2. BE activation
        if not trade.be_activated:
            be_reached = (
                (trade.direction == "BUY"  and high >= be_trigger) or
                (trade.direction == "SELL" and low  <= be_trigger)
            )
            if be_reached:
                trade.be_activated = True
                trade.current_sl   = trade.entry_price
                trade.ts_active    = True

        # 3. TP1 partial close (50 %)
        if not trade.tp1_hit:
            tp1_reached = (
                (trade.direction == "BUY"  and high >= trade.tp1_price) or
                (trade.direction == "SELL" and low  <= trade.tp1_price)
            )
            if tp1_reached:
                trade.tp1_hit = True
                pct = PARTIAL_SIZES["TP1"]
                pnl_pts = (
                    (trade.tp1_price - trade.entry_price) if trade.direction == "BUY"
                    else (trade.entry_price - trade.tp1_price)
                )
                trade.partial_pnl  += pnl_pts * pct
                trade.remaining_pos = round(trade.remaining_pos - pct, 4)
                trade.partial_fills.append({"level": "TP1", "fraction": pct,
                                            "price": trade.tp1_price, "pnl_per_unit": pnl_pts})
                _record_fill(trade, "TP1", i, dt, trade.tp1_price, pct, trade.remaining_pos, pnl_pts, exit_tf)
                if not trade.be_activated:
                    trade.be_activated = True
                    trade.current_sl   = trade.entry_price
                    trade.ts_active    = True

        # 4. Trailing stop update (BT_TRAIL_ATR x ATR trail, default 1)
        if trade.ts_active and atr > 0:
            if trade.direction == "BUY":
                new_sl = round(close - atr * TRAIL_ATR_MULT, 2)
                if new_sl > trade.current_sl:
                    trade.current_sl = new_sl
            else:
                new_sl = round(close + atr * TRAIL_ATR_MULT, 2)
                if new_sl < trade.current_sl:
                    trade.current_sl = new_sl

        # 5. TP2 partial close (30 %)
        if trade.tp1_hit and not trade.tp2_hit:
            tp2_reached = (
                (trade.direction == "BUY"  and high >= trade.tp2_price) or
                (trade.direction == "SELL" and low  <= trade.tp2_price)
            )
            if tp2_reached:
                trade.tp2_hit = True
                pct = PARTIAL_SIZES["TP2"]
                pnl_pts = (
                    (trade.tp2_price - trade.entry_price) if trade.direction == "BUY"
                    else (trade.entry_price - trade.tp2_price)
                )
                trade.partial_pnl  += pnl_pts * pct
                trade.remaining_pos = round(trade.remaining_pos - pct, 4)
                trade.partial_fills.append({"level": "TP2", "fraction": pct,
                                            "price": trade.tp2_price, "pnl_per_unit": pnl_pts})
                _record_fill(trade, "TP2", i, dt, trade.tp2_price, pct, trade.remaining_pos, pnl_pts, exit_tf)

        # 6. TP3 full close (remaining 20 %)
        if trade.tp2_hit and not trade.tp3_hit:
            tp3_reached = (
                (trade.direction == "BUY"  and high >= trade.tp3_price) or
                (trade.direction == "SELL" and low  <= trade.tp3_price)
            )
            if tp3_reached:
                trade.tp3_hit = True
                pnl_pts = (
                    (trade.tp3_price - trade.entry_price) if trade.direction == "BUY"
                    else (trade.entry_price - trade.tp3_price)
                )
                trade.gross_pnl  = trade.partial_pnl + pnl_pts * trade.remaining_pos
                trade.net_pnl    = trade.gross_pnl - cost
                trade.exit_price = trade.tp3_price
                trade.exit_time  = dt
                _set_exit_close(trade, dt, exit_tf)
                trade.result     = "WIN_TP3"
                _record_fill(trade, "TP3", i, dt, trade.tp3_price, trade.remaining_pos, 0.0, pnl_pts, exit_tf)
                trade.final_exit = {"reason": trade.result, "price": trade.tp3_price,
                                    "fraction": trade.remaining_pos, "pnl_per_unit": pnl_pts}
                _finalise_accounting(trade)
                return trade

    # 7. Timeout
    last_i   = _to_i
    exit_p   = float(df_4h["close"].iloc[last_i])
    exit_dt  = df_4h["datetime"].iloc[last_i]
    pnl_pts  = (
        (exit_p - trade.entry_price) if trade.direction == "BUY"
        else (trade.entry_price - exit_p)
    )
    trade.gross_pnl  = trade.partial_pnl + pnl_pts * trade.remaining_pos
    trade.net_pnl    = trade.gross_pnl - cost
    trade.exit_price = exit_p
    trade.exit_time  = exit_dt
    _set_exit_close(trade, exit_dt, exit_tf)
    trade.result     = "TIMEOUT"
    _record_fill(trade, "TIMEOUT", last_i, exit_dt, exit_p, trade.remaining_pos, 0.0, pnl_pts, exit_tf)
    trade.final_exit = {"reason": trade.result, "price": exit_p,
                        "fraction": trade.remaining_pos, "pnl_per_unit": pnl_pts}
    _finalise_accounting(trade)
    return trade


# ---------------------------------------------------------------------------
# Statistics aggregation
# ---------------------------------------------------------------------------

def _exit_bar_index(trade: Trade, dt_index: pd.Index) -> int:
    """4H bar index of the trade's settle bar (its exit_time). No estimate: raises if it cannot be located."""
    try:
        return int(dt_index.get_loc(trade.exit_time))
    except (KeyError, TypeError) as exc:
        raise ValueError(f"exit_time {trade.exit_time} not found in 4H index") from exc


def _gap_overrun_per_unit(t: Trade) -> float:
    """Adverse distance past the stop, per unit, for a stop fill that gapped through it.

    Reporting only. Measured on raw prices (no costs), so it does not double count
    spread, slippage or commission. Zero when the fill is at the stop, when the
    trade did not exit on its stop, or when the stop level is unknown.
    """
    if not t.exit_is_stop or t.exit_price is None or t.stop_level is None:
        return 0.0
    if t.direction == "BUY":
        return max(0.0, t.stop_level - t.exit_price)
    return max(0.0, t.exit_price - t.stop_level)


def _to_candidates(trades: List[Trade]) -> List[_bv.Candidate]:
    """Convert completed trades to ledger candidates. Entry is the open of candle_idx + 1."""
    return [
        _bv.Candidate(
            cid=t.candle_idx, entry_index=t.candle_idx + 1,
            exit_index=int(t.exit_index), side=t.direction,
            entry_raw=t.entry_price, stop=t.sl_price,
            gross_per_unit=t.gross_pnl,
            entry_cost=t.entry_cost_per_unit, exit_cost=t.exit_cost_per_unit,
            confidence=t.confidence, source=t.signal_source,
            gap_overrun_per_unit=_gap_overrun_per_unit(t),
            entry_open_utc=t.fill_time, exit_close_utc=t.exit_bar_close_utc,
            fills=list(t.fills),
        )
        for t in trades
    ]


def _stats_from_ledger(
    trades: List[Trade],
    pr: "_bv.PortfolioResult",
    label: str,
    pair: str = "",
) -> SplitStats:
    """
    SplitStats for one split and one arm, taken ONLY from the portfolio ledger.

    Every headline number (balance, return, drawdown, equity curve, P&L, trade
    counts) comes from `pr` (one account, caps enforced). `trades` is used only
    to look up result labels and tags for trades the ledger accepted; trades
    the ledger rejected never count toward any metric.
    """
    stats = SplitStats(label=label)
    by_cid = {t.candle_idx: t for t in trades}
    accepted_trades = [by_cid[b.cid] for b in pr.accepted if b.cid in by_cid]
    stats.trades = accepted_trades

    stats.start_balance    = pr.start_balance
    stats.final_balance    = pr.final_balance
    stats.return_pct       = pr.net_return_pct
    stats.max_drawdown_pct = pr.max_drawdown_pct
    stats.max_drawdown_usd = pr.max_drawdown_usd
    stats.equity_curve     = list(pr.equity_curve)
    stats.accepted_trades  = len(pr.accepted)
    stats.rejected_trades  = sum(pr.rejections.values())
    stats.rejections       = dict(pr.rejections)
    stats.caps_enabled     = CAPS_ENABLED
    stats.total_trades     = len(pr.accepted)
    stats.risk             = dict(pr.risk_summary())
    # Unsupported instrument: no LOT_SPECS entry, so the ledger's monetary denomination is not
    # established for it. Leave ccy empty rather than report an assumed currency.
    stats.risk["ccy"]     = pr.account_currency if (not pair or pair in LOT_SPECS) else ""

    # Gross = trade P&L before costs; costs = entry + exit; net = gross - costs.
    stats.gross_pnl   = pr.gross_usd
    stats.entry_costs = pr.entry_cost_usd
    stats.exit_costs  = pr.exit_cost_usd
    stats.total_costs = pr.entry_cost_usd + pr.exit_cost_usd
    stats.net_pnl     = pr.gross_usd - stats.total_costs
    _booked_r = [b.r_multiple for b in pr.accepted if b.r_multiple is not None]
    stats.booked_r_total = sum(_booked_r) if len(_booked_r) == len(pr.accepted) else None

    net_by_cid = {b.cid: b.net_usd for b in pr.accepted}
    net_vals = list(net_by_cid.values())
    gross_profit = sum(v for v in net_vals if v > 0)
    gross_loss   = abs(sum(v for v in net_vals if v < 0))
    stats.profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")

    t_labels = [t.result for t in accepted_trades]
    stats.wins     = sum(1 for r in t_labels if r.startswith("WIN"))
    stats.losses   = sum(1 for r in t_labels if r == "LOSS_SL")
    stats.timeouts = sum(1 for r in t_labels if r == "TIMEOUT")
    stats.be_exits = sum(1 for r in t_labels if r == "BE_EXIT")
    stats.win_rate = stats.wins / stats.total_trades * 100.0 if stats.total_trades else 0.0

    for t in accepted_trades:
        if t.be_activated:
            stats.be_activations += 1
        stats.partial_closes += int(t.tp1_hit) + int(t.tp2_hit) + int(t.tp3_hit)
    # Additive accounting summary over the same accepted trades (no effect on P&L or labels)
    _r_vals = [t.r_net for t in accepted_trades if t.r_net is not None]
    stats.profitable_trades = sum(1 for t in accepted_trades if t.profitable)
    stats.r_net_total = sum(_r_vals)
    stats.r_net_avg = (stats.r_net_total / len(_r_vals)) if _r_vals else 0.0
    stats.accounting_failures = sum(
        1 for t in accepted_trades if t.accounting_check is None or not t.accounting_check.get("ok", False))
    stats.exit_verification_failures = sum(
        1 for t in accepted_trades if t.exit_verification is None or not t.exit_verification.get("ok", False))
    for b in pr.accepted:
        month = by_cid[b.cid].entry_time.strftime("%Y-%m") if b.cid in by_cid else "?"
        stats.monthly_pnl[month] = stats.monthly_pnl.get(month, 0.0) + b.net_usd

    curve = stats.equity_curve
    if len(curve) > 2:
        returns = [
            (curve[i] - curve[i - 1]) / curve[i - 1]
            for i in range(1, len(curve)) if curve[i - 1] > 0
        ]
        if returns:
            mean_r = sum(returns) / len(returns)
            var_r  = sum((r - mean_r) ** 2 for r in returns) / len(returns)
            std_r  = math.sqrt(var_r) if var_r > 0 else 0.0
            # ~6 4H candles/day x 252 trading days = 1512 periods/year
            stats.sharpe_ratio = (mean_r / std_r * math.sqrt(1512)) if std_r > 0 else 0.0
    return stats


# ---------------------------------------------------------------------------
# MTF close-time helpers  (no-lookahead guarantee)
# ---------------------------------------------------------------------------

# Timeframe durations used in the backtest
_TF_DURATION_MINUTES: Dict[str, int] = {
    TF_1H:     60,
    TF_4H:     240,
    TF_DAILY:  1440,
    TF_WEEKLY: 10080,
}


class ResearchHybridPortfolioSystem(HybridPortfolioSystemV3 if _PRODUCTION_AVAILABLE else object):
    """
    Research-only subclass. The reversal guard judges the newest 4H row against its
    validated scheduled end (backtest_validation.h4_scheduled_end) instead of open + 4h.
    The production class and its default guard behaviour are unchanged.
    """

    def _forming_row_is_open(self, df, now_ref: datetime, close_fn=None) -> bool:
        # Same signature as the production guard call (hybrid _reversal_guard_check passes close_fn=).
        last_open = pd.to_datetime(df["datetime"].iloc[-1], utc=True).to_pydatetime()
        if close_fn is not None:
            return close_fn(last_open) > now_ref
        # Timeframe follows the same switch the backtest loop uses for primary_tf (BT_PRIMARY_TF).
        if os.environ.get("BT_PRIMARY_TF", "").strip().lower() == "1h":
            return last_open + timedelta(hours=1) > now_ref  # H1 bar: close = open + 1h
        res = _bv.h4_eligibility(last_open, now_ref)
        if res["status"] in _bv.H4_REJECTED_STATUSES:
            return True  # cannot validate the newest row: treat as forming (conservative)
        return not res["eligible"]


def _get_bar_close_time(bar_open: datetime, timeframe: str) -> datetime:
    """
    Return the UTC close time of the bar that opened at *bar_open*.

    Uses production candle_utils.get_candle_close_time() when available;
    falls back to a simple open + duration calculation so the backtest
    remains self-contained even without the full server stack.

    Parameters
    ----------
    bar_open  : Bar open timestamp (UTC-aware or naive UTC).
    timeframe : One of TF_1H, TF_4H, TF_DAILY, TF_WEEKLY.

    Returns
    -------
    datetime — Bar close time (UTC-aware).
    """
    # Ensure UTC-aware
    if bar_open.tzinfo is None:
        bar_open = bar_open.replace(tzinfo=timezone.utc)

    # D1: Sydney session close (07:00 Sydney on label+1). Must run before the
    # candle_utils call, which would give 00:00 UTC + 24h for D1.
    if timeframe.lower() in ("1day", "daily"):
        return d1_close_utc(bar_open)

    # Prefer the production utility (boundary-snapped, handles DST, etc.)
    try:
        from candle_utils import get_candle_close_time as _prod_close
        return _prod_close(bar_open, timeframe)
    except Exception:
        pass

    # Fallback: open + duration
    duration_min = _TF_DURATION_MINUTES.get(timeframe.lower(), 240)
    return bar_open + timedelta(minutes=duration_min)


class H4ScheduledCloseError(RuntimeError):
    """An H4 bar open has no valid Sydney scheduled close. Never caught or replaced by a UTC-grid value."""


def _exit_close_utc(bar_open: datetime, timeframe: str) -> datetime:
    """
    Scheduled close used for exit classification, exit valuation and mark-to-market.

    H4: Sydney scheduled close via backtest_validation.h4_scheduled_end. Invalid input
    raises H4ScheduledCloseError (no fallback). The H4 branch runs before the candle_utils
    try block in _get_bar_close_time, whose bare except would otherwise swallow the error.
    Other timeframes delegate unchanged to _get_bar_close_time.
    """
    if timeframe.lower() != TF_4H:
        return _get_bar_close_time(bar_open, timeframe)
    if bar_open is None or pd.isna(bar_open):
        raise H4ScheduledCloseError(f"H4 bar open is missing (NaT/None): {bar_open!r}")
    if not isinstance(bar_open, datetime):
        raise H4ScheduledCloseError(f"H4 bar open is not a datetime: {bar_open!r}")
    if isinstance(bar_open, pd.Timestamp):
        bar_open = bar_open.to_pydatetime()
    if bar_open.tzinfo is None or bar_open.utcoffset() is None:
        raise H4ScheduledCloseError(
            f"H4 bar open is naive (no timezone): {bar_open!r}; refusing to assume UTC"
        )
    bar_open = bar_open.astimezone(timezone.utc)
    end = _bv.h4_scheduled_end(bar_open)
    if end.get("scheduled_end") is None or end.get("status") not in ("ok", "nonstandard"):
        raise H4ScheduledCloseError(
            f"invalid H4 scheduled close for bar open {bar_open!r}: "
            f"status={end.get('status')!r} reason={end.get('reason')!r}"
        )
    return end["scheduled_end"]


def _set_exit_close(trade: "Trade", bar_open: datetime, timeframe: str) -> None:
    """Record the exit bar's scheduled close and the timeframe it was computed for (reporting only)."""
    trade.exit_bar_close_utc = _exit_close_utc(bar_open, timeframe)
    trade.exit_bar_tf = timeframe.lower()


_CLOSE_TIME_CACHE: Dict[Tuple[int, str], Tuple[Any, List[datetime]]] = {}


def _slice_mtf_df(
    df: Optional[pd.DataFrame],
    timeframe: str,
    current_4h_close: datetime,
    window: int = 100,
) -> Optional[pd.DataFrame]:
    """
    Return the last *window* rows of *df* that are **fully closed** relative
    to *current_4h_close*.

    A bar is considered fully closed when its close time is <= current_4h_close,
    i.e. the bar finished forming before (or exactly at) the moment the current
    4H bar closed.  This eliminates lookahead bias from forming bars.

    Parameters
    ----------
    df               : Full MTF DataFrame with a 'datetime' column (bar open times).
    timeframe        : Timeframe string for the DataFrame (e.g. TF_1H, TF_DAILY).
    current_4h_close : Close time of the current 4H bar being evaluated.
    window           : Maximum number of rows to return.

    Returns
    -------
    DataFrame slice, or None if fewer than 30 rows are available.
    """
    if df is None or df.empty:
        return None
    # Close times are computed once per DataFrame (bars are sorted by open time,
    # so close times are ascending) and located with a binary search. This is
    # the same selection as filtering on close_time <= current_4h_close, but
    # fast enough for multi-year runs.
    cached = _CLOSE_TIME_CACHE.get((id(df), timeframe))
    if cached is None or cached[0] is not df:
        closes = [_get_bar_close_time(dt, timeframe) for dt in df["datetime"]]
        cached = (df, closes)
        _CLOSE_TIME_CACHE[(id(df), timeframe)] = cached
    n = bisect.bisect_right(cached[1], current_4h_close)
    sub = df.iloc[max(0, n - window):n]
    return sub if len(sub) >= 30 else None


# ---------------------------------------------------------------------------
# Core walk-forward engine
# ---------------------------------------------------------------------------

def _baseline_levels(direction: str, entry: float, atr: float, cfg: Dict) -> Tuple[float, float, float, float]:
    """SL, TP1, TP2, TP3 for a random-baseline direction; same rounding as the strategy."""
    s = 1.0 if direction == "BUY" else -1.0
    d = cfg["decimals"]
    return (round(entry - s * atr * cfg["atr_sl"],  d),
            round(entry + s * atr * cfg["atr_tp1"], d),
            round(entry + s * atr * cfg["atr_tp2"], d),
            round(entry + s * atr * cfg["atr_tp3"], d))


def _period_mean_r(trades: List["Trade"]) -> Optional[float]:
    """Mean net R of a period's trades; None if empty or any r_net is missing or non-finite.
    Never 0.0 for an empty set (Task 63: such a seed or strategy value is invalid)."""
    vals = [t.r_net for t in trades]
    if not vals or any(v is None or not math.isfinite(v) for v in vals):
        return None
    return sum(vals) / len(vals)


# ---------------------------------------------------------------------------
# Stage 4E: shared converted per-unit R (corrected USD accounting)
# ---------------------------------------------------------------------------

CONVERTED_R_OK = "OK"
CONVERTED_R_FX_MISSING = "FX_MISSING"
CONVERTED_R_FX_INVALID = "FX_INVALID"


@dataclass
class ConvertedTradeR:
    """Per-unit USD accounting for one trade. Used identically by strategy and random trades.

    status is CONVERTED_R_OK, or CONVERTED_R_FX_MISSING / CONVERTED_R_FX_INVALID when the
    ENTRY rate is unavailable (the trade is rejected and counted, never dropped). Partial and
    final exit FX failures are fatal and raise instead of producing this object.
    """
    status: str
    r: Optional[float] = None
    entry_rate: Optional[float] = None
    risk_usd_per_unit: Optional[float] = None
    gross_usd_per_unit: Optional[float] = None
    entry_cost_usd_per_unit: Optional[float] = None
    exit_cost_usd_per_unit: Optional[float] = None
    fill_audit: List[Dict[str, Any]] = field(default_factory=list)
    # Entry FX event: the actual entry candle OPEN (trade.fill_time), not the decision open.
    entry_event_utc: Optional[datetime] = None
    # Set only when status is not CONVERTED_R_OK. No rate is fabricated for a failed lookup.
    failure_code: Optional[str] = None
    failure_message: Optional[str] = None


_FX_AUDIT_KEYS = ("fx_symbol", "fx_timeframe", "fx_price_field", "fx_rate_convention",
                  "fx_base_currency", "fx_quote_currency", "fx_rate", "fx_event_utc",
                  "fx_bar_open_utc", "fx_bar_close_utc", "fx_age_minutes",
                  "fx_in_trading_window", "fx_stale", "fx_source_name", "fx_source_sha256")


def _identity_fx_audit() -> Dict[str, Any]:
    """XAUUSD identity conversion: USD to USD, rate 1.0, no EURUSD source fields."""
    out: Dict[str, Any] = {k: None for k in _FX_AUDIT_KEYS}
    out.update(fx_rate=1.0, fx_base_currency="USD", fx_quote_currency="USD",
               fx_rate_convention="identity", conversion_status="IDENTITY")
    return out


def _fatal_exit_audit(f: Dict[str, Any], seq: int, event_utc: str, exc: Exception) -> Dict[str, Any]:
    """Audit record for a fatal exit FX failure. Source fields are null: nothing was retrieved."""
    out: Dict[str, Any] = {k: None for k in _FX_AUDIT_KEYS}
    out.update(leg=f.get("fill_type"), event_type="exit", fill_sequence=seq,
               fill_type=f.get("fill_type"), event_utc=event_utc,
               candle_index=f.get("candle_index"), execution_price=f.get("price"),
               closed_fraction=f.get("closed_fraction"), gross_per_unit=f.get("gross_per_unit"),
               conversion_status="FAILED_FX_FATAL", failure_code=type(exc).__name__,
               failure_message=str(exc))
    return out


def converted_trade_r(trade: "Trade", pair: str, acct: StrategyAccounting) -> ConvertedTradeR:
    """Converted per-original-unit R in the account currency (USD).

    initial risk  = initial_risk_per_unit (original stop distance, Trade L485) x entry FX
    gross USD     = sum over fills of closed_fraction x gross_per_unit x fill FX (fill timestamp)
    entry cost    = entry_cost_per_unit x entry FX
    exit cost     = sum over fills of closed_fraction x exit_cost_per_unit x fill FX
    net R         = (gross - entry cost - exit cost) / initial risk USD
    The closed fraction is applied exactly once. No adjusted stop, sizing, rounding or caps.

    USD quote (LOT_SPECS quote_ccy == 'USD'): identity rate 1.0, the provider is never accessed.
    EUR quote: acct.fx must be an EurUsdH1Series; it is looked up at the entry open and at each
    fill's scheduled close. Entry FxMissing/FxInvalid -> status returned. Any other FxError on a
    fill or the entry is fatal and propagates.
    """
    if acct.mode != ACCOUNTING_USD_CORRECTED:
        raise ValueError("converted_trade_r requires corrected USD accounting")
    quote = LOT_SPECS[pair].quote_ccy
    if quote not in ("USD", "EUR"):
        raise ValueError(f"{pair}: unsupported quote currency {quote!r}")

    def _rate(ts: Any) -> Tuple[float, Dict[str, Any]]:
        if quote == "USD":
            # XAUUSD identity: no provider access, rate 1.0, all EURUSD source fields null.
            return 1.0, _identity_fx_audit()
        if acct.fx is None:
            raise ValueError(f"{pair}: corrected EUR accounting needs an EurUsdH1Series provider")
        fr = acct.fx.lookup(ts)          # FxError propagates to the caller
        return fr.rate, dict(fr.to_audit_dict(), conversion_status="OK")

    if trade.fill_time is None:
        # Never fall back to the decision open: that is the defect this path must not reproduce.
        raise ValueError(f"{pair}: converted_trade_r needs the actual entry open (fill_time)")
    entry_event = trade.fill_time
    try:
        entry_rate, entry_audit = _rate(entry_event)
    except _fxc.FxError as exc:
        status = CONVERTED_R_FX_INVALID if isinstance(exc, _fxc.FxInvalid) else CONVERTED_R_FX_MISSING
        return ConvertedTradeR(status=status, entry_event_utc=entry_event,
                               failure_code=status, failure_message=str(exc))

    if not (math.isfinite(entry_rate) and entry_rate > 0):
        return ConvertedTradeR(status=CONVERTED_R_FX_INVALID, entry_event_utc=entry_event,
                               failure_code=CONVERTED_R_FX_INVALID,
                               failure_message=f"entry rate {entry_rate!r} is not finite and positive")

    risk_usd = trade.initial_risk_per_unit * entry_rate
    gross = 0.0
    exit_cost = 0.0
    audit: List[Dict[str, Any]] = [dict(
        entry_audit, leg="entry", event_type="entry", fill_sequence=0, fill_type="entry",
        event_utc=entry_event.isoformat(), candle_index=None,
        execution_price=float(trade.entry_price), closed_fraction=None, gross_per_unit=None,
        entry_cost_per_unit=float(trade.entry_cost_per_unit), exit_cost_per_unit=None,
        initial_risk_per_unit=float(trade.initial_risk_per_unit),
        entry_rate=float(entry_rate), converted_entry_cost_usd=float(trade.entry_cost_per_unit) * entry_rate,
        converted_risk_usd_per_unit=float(trade.initial_risk_per_unit) * entry_rate,
        failure_code=None, failure_message=None)]
    for seq, f in enumerate(trade.fills, start=1):
        ts = f["scheduled_close_utc"]
        event_utc = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        try:
            rate, a = _rate(ts)
        except _fxc.FxError as exc:
            # Fatal exit: record the evidence written so far plus the failed event, then re-raise.
            # FX source fields stay null: the lookup failed, so no source value is available.
            audit.append(_fatal_exit_audit(f, seq, event_utc, exc))
            exc.audit_evidence = audit
            raise
        frac = float(f["closed_fraction"])
        gross += frac * float(f["gross_per_unit"]) * rate
        exit_cost += frac * trade.exit_cost_per_unit * rate
        audit.append(dict(
            a, leg=f.get("fill_type"), event_type="exit", fill_sequence=seq,
            fill_type=f.get("fill_type"), event_utc=event_utc,
            candle_index=f.get("candle_index"), execution_price=float(f["price"]),
            closed_fraction=frac, gross_per_unit=float(f["gross_per_unit"]),
            entry_cost_per_unit=None, exit_cost_per_unit=float(trade.exit_cost_per_unit),
            initial_risk_per_unit=None, entry_rate=None,
            converted_gross_usd=frac * float(f["gross_per_unit"]) * rate,
            converted_exit_cost_usd=frac * float(trade.exit_cost_per_unit) * rate,
            failure_code=None, failure_message=None))
    entry_cost = trade.entry_cost_per_unit * entry_rate
    if not (math.isfinite(risk_usd) and risk_usd > 0):
        return ConvertedTradeR(status=CONVERTED_R_FX_INVALID, entry_event_utc=entry_event,
                               failure_code=CONVERTED_R_FX_INVALID,
                               failure_message="non-finite or non-positive USD risk")
    r = (gross - entry_cost - exit_cost) / risk_usd
    return ConvertedTradeR(status=CONVERTED_R_OK, r=r, entry_rate=entry_rate,
                           risk_usd_per_unit=risk_usd, gross_usd_per_unit=gross,
                           entry_cost_usd_per_unit=entry_cost, exit_cost_usd_per_unit=exit_cost,
                           fill_audit=audit, entry_event_utc=entry_event)


def _random_baseline_cells(records: List[Dict[str, Any]], *, pair: str, tf_token: str,
                           primary_tf: str, cfg: Dict, df_4h_full: pd.DataFrame,
                           atr_series: pd.Series, dt_index: pd.Index,
                           cost_entry: float, cost_exit: float,
                           strategy_trades: Dict[str, List["Trade"]],
                           executable: Optional[np.ndarray] = None) -> Dict[str, Dict]:
    """Task 63: 200 seeds per (arm, period) cell.

    Arm A draws on every eligible record in chronological order with its own
    one-at-a-time state; a blocked draw is discarded; pip failures are recorded as
    unexecutable and never redraw. Arm B (primary) walks the frozen gate-passing list
    with no blocking; a pip failure there makes the cell INSUFFICIENT_SAMPLE.

    Every stream (master seed, arm, instrument, timeframe, period) keeps its own
    SHA256 key digest, actual draw count, unexecutable count and excluded-trade counts
    (embargo, outside, crossing). Cell totals are sums over all 200 streams.
    """
    cost = cost_entry + cost_exit
    periods = (_bv.PERIOD_TRAIN, _bv.PERIOD_VALIDATION, _bv.PERIOD_OOS)
    keep_to_period = {_bv.PURGE_KEEP_TRAIN: _bv.PERIOD_TRAIN,
                      _bv.PERIOD_VALIDATION: _bv.PERIOD_VALIDATION,
                      _bv.PURGE_KEEP_TEST: _bv.PERIOD_OOS}
    excluded_reasons = (_bv.PURGE_EMBARGO, _bv.PURGE_OUTSIDE, _bv.PURGE_CROSSING)
    frozen_b = _bv.arm_b_frozen(records)
    arms = (_bv.ARM_A, _bv.ARM_B)
    cell_keys = [(a, p) for a in arms for p in periods]
    seed_vals: Dict[Tuple[str, str], List[Optional[float]]] = {k: [] for k in cell_keys}
    streams: Dict[Tuple[str, str], List[Dict[str, Any]]] = {k: [] for k in cell_keys}

    def _simulate(rec: Dict[str, Any], direction: str, arm: str, period: str,
                  buckets: Dict, a_exit_holder: Optional[List[int]]) -> Optional[str]:
        """Build, pip-check and simulate one baseline trade.

        Returns None if the pip check fails (unexecutable, nothing simulated); otherwise
        the classification reason: a kept period token or an excluded reason."""
        idx = rec["idx"]
        entry = float(df_4h_full["open"].iloc[idx + 1])
        sl, tp1, tp2, tp3 = _baseline_levels(direction, entry, rec["atr"], cfg)
        if not _bv.pip_ok(entry, sl, cfg["pip_value"]):
            return None
        t = Trade(
            pair=pair, direction=direction,
            entry_price=entry, entry_time=rec["dt"],
            sl_price=sl, tp1_price=tp1, tp2_price=tp2, tp3_price=tp3,
            atr_at_entry=rec["atr"], cost_per_unit=cost,
            candle_idx=idx, confidence=50.0,
            signal_source="random",
            entry_cost_per_unit=cost_entry, exit_cost_per_unit=cost_exit,
            decision_time=rec["close4h"],
            fill_time=df_4h_full["datetime"].iloc[idx + 1].to_pydatetime(),
        )
        t = (_simulate_trade(t, df_4h_full, idx, atr_series, exit_tf=primary_tf, executable=executable)
             if executable is not None else
             _simulate_trade(t, df_4h_full, idx, atr_series, exit_tf=primary_tf))
        t.exit_index = _exit_bar_index(t, dt_index)
        if a_exit_holder is not None:
            a_exit_holder[0] = t.exit_index
        keep = _bv.classify_trade_ts(rec["close4h"], _exit_close_utc(t.exit_time, primary_tf))
        bucket = keep_to_period.get(keep)
        if bucket is not None:
            buckets[(arm, bucket)].append(t)
        return keep

    def _note(k: Tuple[str, str], outcome: Optional[str],
              unexec_s: Dict, excl_s: Dict) -> None:
        """Count one attempt for stream k: unexecutable, excluded by reason, or kept."""
        if outcome is None:
            unexec_s[k] += 1
        elif outcome in excluded_reasons:
            excl_s[k][outcome] += 1

    for seed in range(_bv.RANDOM_MASTER_SEEDS):
        buckets: Dict[Tuple[str, str], List["Trade"]] = {k: [] for k in cell_keys}
        draws_s = {k: 0 for k in cell_keys}
        unexec_s = {k: 0 for k in cell_keys}
        excl_s = {k: {r: 0 for r in excluded_reasons} for k in cell_keys}

        # Arm A: every eligible bar, its own open-trade state (inclusive exit bar).
        streams_a = {p: _bv.make_stream(seed, _bv.ARM_A, pair, tf_token, p) for p in periods}
        a_exit: List[Optional[int]] = [None]
        for rec in records:
            p = rec["period"]
            k = (_bv.ARM_A, p)
            u = streams_a[p].random()          # drawn before any gate or blocking
            draws_s[k] += 1
            d = _bv.arm_a_decision(rec["idx"], a_exit[0], u)
            if d is None:
                continue                       # blocked: draw discarded
            _note(k, _simulate(rec, d, _bv.ARM_A, p, buckets, a_exit), unexec_s, excl_s)

        # Arm B: frozen gate-passing list, no blocking, pip failures kept in the list.
        streams_b = {p: _bv.make_stream(seed, _bv.ARM_B, pair, tf_token, p) for p in periods}
        for rec in frozen_b:
            p = rec["period"]
            k = (_bv.ARM_B, p)
            u = streams_b[p].random()
            draws_s[k] += 1
            _note(k, _simulate(rec, _bv.draw_direction(u), _bv.ARM_B, p, buckets, None),
                  unexec_s, excl_s)

        for k in cell_keys:
            arm, p = k
            val = _period_mean_r(buckets[k])
            seed_vals[k].append(val)
            key = _bv.rng_key(seed, arm, pair, tf_token, p)
            streams[k].append({
                "master_seed": seed, "arm": arm, "instrument": pair, "timeframe": tf_token,
                "period": p, "key": key, "sha256": _bv.stream_digest(key),
                "draws": draws_s[k], "unexecutable": unexec_s[k],
                "excluded": dict(excl_s[k]), "value": val,
            })

    cells: Dict[str, Dict] = {}
    eligible_p = {p: [r for r in records if r["period"] == p] for p in periods}
    entry_p = {p: [r for r in frozen_b if r["period"] == p] for p in periods}
    eligible_sha = {p: _bv.bar_list_sha256(pair, tf_token, "eligible", p, eligible_p[p])
                    for p in periods}
    entry_sha = {p: _bv.bar_list_sha256(pair, tf_token, "entry_frozen", p, entry_p[p])
                 for p in periods}
    for arm, p in cell_keys:
        k = (arm, p)
        strat_val = _period_mean_r(strategy_trades.get(p, []))
        recs = streams[k]
        excl_by_reason = {r: sum(s["excluded"][r] for s in recs) for r in excluded_reasons}
        cell = _bv.cell_summary(strat_val, seed_vals[k],
                                unexecutable_total=sum(s["unexecutable"] for s in recs),
                                frozen_list=(arm == _bv.ARM_B))
        cell.update({"arm": arm, "period": p,
                     "draws_total": sum(s["draws"] for s in recs),
                     "excluded_by_reason": excl_by_reason,
                     "excluded_total": sum(excl_by_reason.values()),
                     "eligible_bar_count": len(eligible_p[p]),
                     "eligible_bar_sha256": eligible_sha[p],
                     "entry_bar_count": len(entry_p[p]),
                     "entry_bar_sha256": entry_sha[p],
                     "streams": recs})
        cells[f"{arm}|{p}"] = cell
    return cells


def _opportunity_id(t: "Trade", pair: str, primary_tf: str) -> str:
    """Stage 4E R10: opportunity identity. Independent of arm, master seed and direction, so
    Arm A, Arm B and the strategy observation of one eligible decision share it."""
    dt = t.decision_time.isoformat() if t.decision_time is not None else "none"
    return f"{pair}|{primary_tf}|dec={dt}|cidx={t.candle_idx}"


def _observation_id(t: "Trade", pair: str, primary_tf: str, arm: str, seed: Optional[int]) -> str:
    """Stage 4E R10: one trade generated from an opportunity (arm, master seed and direction)."""
    return (f"{_opportunity_id(t, pair, primary_tf)}|arm={arm}|"
            f"seed={seed if seed is not None else 'none'}|dir={t.direction}")


def _event_id(observation_id: str, fill_sequence: int) -> str:
    """Stage 4E R10: one conversion event inside an observation (entry = 0, exits = 1..n)."""
    return f"{observation_id}|fs={fill_sequence}"


def _audit_stream_name(pair: str, primary_tf: str, arm: str, period: str) -> str:
    """One audit stream per (instrument, timeframe, arm, period). Strategy uses arm STRATEGY."""
    return f"{pair}__{primary_tf}__{arm}__{period}"


def _emit_trade_audit(audit: Any, t: "Trade", c: Optional["ConvertedTradeR"], *, pair: str,
                      primary_tf: str, arm: str, period: str, seed: Optional[int],
                      entries: Optional[List[Dict[str, Any]]] = None) -> None:
    """Write one trade's conversion evidence through the audit sink (Stage 4E R10/R11).

    entries: explicit evidence list (fatal path, from FxError.audit_evidence) or None to use c.
    Invalid entries get one record with null FX source fields and the failure code. Strategy
    passes seed None, which is keyed as -1 so it stays separate from the random seeds."""
    seed_key = -1 if seed is None else seed
    obs = _observation_id(t, pair, primary_tf, arm, seed)
    opp = _opportunity_id(t, pair, primary_tf)
    if entries is None:
        if c.status == CONVERTED_R_OK:
            entries = c.fill_audit
        else:
            entries = [dict({k: None for k in _FX_AUDIT_KEYS}, leg="entry", event_type="entry",
                            fill_sequence=0, fill_type="entry",
                            event_utc=c.entry_event_utc.isoformat() if c.entry_event_utc is not None else None,
                            candle_index=None, conversion_status=c.status,
                            failure_code=c.failure_code, failure_message=c.failure_message)]
    dir_rank = 0 if t.direction == "BUY" else 1
    for a in entries:
        rec = dict(a)
        rec.update(schema_version=1, instrument=pair, timeframe=primary_tf, arm=arm, period=period,
                   master_seed=seed_key, direction=t.direction, dir_rank=dir_rank,
                   candle_index=t.candle_idx, fill_candle_index=a.get("candle_index"),
                   decision_time=t.decision_time.isoformat() if t.decision_time is not None else None,
                   entry_open_utc=t.fill_time.isoformat() if t.fill_time is not None else None,
                   signal_source=t.signal_source, opportunity_id=opp, observation_id=obs,
                   event_id=_event_id(obs, a["fill_sequence"]),
                   status=a.get("conversion_status"))
        audit.emit(_audit_stream_name(pair, primary_tf, arm, period), rec)


def _corrected_bucket_r(trades: List["Trade"], *, pair: str, accounting: StrategyAccounting,
                        arm: str, period: str, seed: Optional[int], primary_tf: str,
                        invalid_obs: List[Dict[str, Any]], audit: Any = None) -> Tuple[Optional[float], bool, int]:
    """Stage 4E: mean converted R of one bucket.

    Returns (value, fx_invalid, stale_fill_count). A trade whose entry FX is missing or invalid
    is appended to invalid_obs (identity kept, never dropped) and makes the bucket fx_invalid;
    the value is then None. An empty bucket gives None without fx_invalid (insufficient sample,
    as in the legacy path)."""
    rs: List[float] = []
    fx_bad = False
    stale = 0
    for t in trades:
        try:
            c = converted_trade_r(t, pair, accounting)
        except _fxc.FxError as exc:
            if audit is not None:
                _emit_trade_audit(audit, t, None, pair=pair, primary_tf=primary_tf, arm=arm,
                                  period=period, seed=seed,
                                  entries=getattr(exc, "audit_evidence", []))
            raise
        stale += sum(1 for a in c.fill_audit if a.get("fx_stale"))
        if audit is not None:
            _emit_trade_audit(audit, t, c, pair=pair, primary_tf=primary_tf, arm=arm,
                              period=period, seed=seed)
        if c.status != CONVERTED_R_OK:
            fx_bad = True
            invalid_obs.append({
                "instrument": pair, "primary_timeframe": primary_tf,
                "arm": arm, "signal_source": t.signal_source, "seed": seed,
                "schema_version": 1,
                "opportunity_id": _opportunity_id(t, pair, primary_tf),
                "observation_id": _observation_id(t, pair, primary_tf, arm, seed),
                "event_id": _event_id(_observation_id(t, pair, primary_tf, arm, seed), 0),
                "fill_sequence": 0, "fill_type": "entry",
                "candle_index": t.candle_idx, "direction": t.direction,
                "decision_time": t.decision_time.isoformat() if t.decision_time is not None else None,
                "entry_time": t.entry_time.isoformat(),
                "entry_open_utc": t.fill_time.isoformat() if t.fill_time is not None else None,
                "period": period, "comparison_period": period,
                "event_type": "entry",
                "event_utc": c.entry_event_utc.isoformat() if c.entry_event_utc is not None else None,
                "status": c.status,
                "failure_code": c.failure_code,
                "failure_message": c.failure_message})
            continue
        rs.append(c.r)
    if fx_bad:
        return None, True, stale
    if not rs or any(not math.isfinite(v) for v in rs):
        return None, False, stale
    return sum(rs) / len(rs), False, stale


def _random_baseline_cells_corrected(records: List[Dict[str, Any]], *, pair: str, tf_token: str,
                                     primary_tf: str, cfg: Dict, df_4h_full: pd.DataFrame,
                                     atr_series: pd.Series, dt_index: pd.Index,
                                     cost_entry: float, cost_exit: float,
                                     strategy_trades: Dict[str, List["Trade"]],
                                     accounting: StrategyAccounting,
                                     audit: Any = None,
                                     executable: Optional[np.ndarray] = None) -> Dict[str, Dict]:
    """Stage 4E: the 200-seed random baseline in corrected USD accounting.

    Same draw loop, Arm A/B populations, pip checks, embargo/crossing rules and seed keys as
    _random_baseline_cells (legacy, untouched). Differences: every trade (strategy and random)
    is valued with converted_trade_r, so strategy and random R share one conversion.

    Cell status: INVALID_FX if any seed or the strategy period has an FX-rejected trade (no P95,
    no verdict); else VALID when _bv.cell_summary reports SAMPLE_STATUS_OK (200 valid seeds and
    sample requirements met); else INSUFFICIENT_SAMPLE. Invalid observations are kept per cell.
    """
    if accounting.mode != ACCOUNTING_USD_CORRECTED:
        raise ValueError("corrected random baseline requires corrected USD accounting")
    cost = cost_entry + cost_exit
    periods = (_bv.PERIOD_TRAIN, _bv.PERIOD_VALIDATION, _bv.PERIOD_OOS)
    keep_to_period = {_bv.PURGE_KEEP_TRAIN: _bv.PERIOD_TRAIN,
                      _bv.PERIOD_VALIDATION: _bv.PERIOD_VALIDATION,
                      _bv.PURGE_KEEP_TEST: _bv.PERIOD_OOS}
    excluded_reasons = (_bv.PURGE_EMBARGO, _bv.PURGE_OUTSIDE, _bv.PURGE_CROSSING)
    frozen_b = _bv.arm_b_frozen(records)
    arms = (_bv.ARM_A, _bv.ARM_B)
    cell_keys = [(a, p) for a in arms for p in periods]
    seed_vals: Dict[Tuple[str, str], List[Optional[float]]] = {k: [] for k in cell_keys}
    seed_fx: Dict[Tuple[str, str], List[bool]] = {k: [] for k in cell_keys}
    invalid_obs: Dict[Tuple[str, str], List[Dict[str, Any]]] = {k: [] for k in cell_keys}
    stale_n: Dict[Tuple[str, str], int] = {k: 0 for k in cell_keys}
    streams: Dict[Tuple[str, str], List[Dict[str, Any]]] = {k: [] for k in cell_keys}

    def _simulate(rec: Dict[str, Any], direction: str, arm: str, period: str,
                  buckets: Dict, a_exit_holder: Optional[List[int]]) -> Optional[str]:
        """Build, pip-check and simulate one baseline trade (same mechanics as the legacy loop).
        Returns None if the pip check fails; otherwise a kept period token or an excluded reason."""
        idx = rec["idx"]
        entry = float(df_4h_full["open"].iloc[idx + 1])
        sl, tp1, tp2, tp3 = _baseline_levels(direction, entry, rec["atr"], cfg)
        if not _bv.pip_ok(entry, sl, cfg["pip_value"]):
            return None
        t = Trade(
            pair=pair, direction=direction,
            entry_price=entry, entry_time=rec["dt"],
            sl_price=sl, tp1_price=tp1, tp2_price=tp2, tp3_price=tp3,
            atr_at_entry=rec["atr"], cost_per_unit=cost,
            candle_idx=idx, confidence=50.0,
            signal_source="random",
            entry_cost_per_unit=cost_entry, exit_cost_per_unit=cost_exit,
            decision_time=rec["close4h"],
            fill_time=df_4h_full["datetime"].iloc[idx + 1].to_pydatetime(),
        )
        t = (_simulate_trade(t, df_4h_full, idx, atr_series, exit_tf=primary_tf, executable=executable)
             if executable is not None else
             _simulate_trade(t, df_4h_full, idx, atr_series, exit_tf=primary_tf))
        t.exit_index = _exit_bar_index(t, dt_index)
        if a_exit_holder is not None:
            a_exit_holder[0] = t.exit_index
        keep = _bv.classify_trade_ts(rec["close4h"], _exit_close_utc(t.exit_time, primary_tf))
        bucket = keep_to_period.get(keep)
        if bucket is not None:
            buckets[(arm, bucket)].append(t)
        return keep

    def _note(k: Tuple[str, str], outcome: Optional[str],
              unexec_s: Dict, excl_s: Dict) -> None:
        if outcome is None:
            unexec_s[k] += 1
        elif outcome in excluded_reasons:
            excl_s[k][outcome] += 1

    for seed in range(_bv.RANDOM_MASTER_SEEDS):
        buckets: Dict[Tuple[str, str], List["Trade"]] = {k: [] for k in cell_keys}
        draws_s = {k: 0 for k in cell_keys}
        unexec_s = {k: 0 for k in cell_keys}
        excl_s = {k: {r: 0 for r in excluded_reasons} for k in cell_keys}

        # Arm A: every eligible bar, its own open-trade state (inclusive exit bar).
        streams_a = {p: _bv.make_stream(seed, _bv.ARM_A, pair, tf_token, p) for p in periods}
        a_exit: List[Optional[int]] = [None]
        for rec in records:
            p = rec["period"]
            k = (_bv.ARM_A, p)
            u = streams_a[p].random()          # drawn before any gate or blocking
            draws_s[k] += 1
            d = _bv.arm_a_decision(rec["idx"], a_exit[0], u)
            if d is None:
                continue                       # blocked: draw discarded
            _note(k, _simulate(rec, d, _bv.ARM_A, p, buckets, a_exit), unexec_s, excl_s)

        # Arm B: frozen gate-passing list, no blocking, pip failures kept in the list.
        streams_b = {p: _bv.make_stream(seed, _bv.ARM_B, pair, tf_token, p) for p in periods}
        for rec in frozen_b:
            p = rec["period"]
            k = (_bv.ARM_B, p)
            u = streams_b[p].random()
            draws_s[k] += 1
            _note(k, _simulate(rec, _bv.draw_direction(u), _bv.ARM_B, p, buckets, None),
                  unexec_s, excl_s)

        for k in cell_keys:
            arm, p = k
            val, fx_bad, st = _corrected_bucket_r(buckets[k], pair=pair, accounting=accounting,
                                                  arm=arm, period=p, seed=seed, primary_tf=primary_tf,
                                                  invalid_obs=invalid_obs[k], audit=audit)
            seed_vals[k].append(val)
            seed_fx[k].append(fx_bad)
            stale_n[k] += st
            key = _bv.rng_key(seed, arm, pair, tf_token, p)
            streams[k].append({
                "master_seed": seed, "arm": arm, "instrument": pair, "timeframe": tf_token,
                "period": p, "key": key, "sha256": _bv.stream_digest(key),
                "draws": draws_s[k], "unexecutable": unexec_s[k],
                "excluded": dict(excl_s[k]), "value": val, "fx_invalid": fx_bad,
            })

    cells: Dict[str, Dict] = {}
    eligible_p = {p: [r for r in records if r["period"] == p] for p in periods}
    entry_p = {p: [r for r in frozen_b if r["period"] == p] for p in periods}
    if audit is not None:
        # Simulator-side population evidence (R14): counted from the populations the seed loop draws over.
        audit.set_population({
            "source": "simulator", "verifiable_from_stream": False,
            "per_period": {p: {"arm_a_eligible_bars": len(eligible_p[p]),
                               "arm_b_frozen_entries": len(entry_p[p]),
                               "strategy_trades": len(strategy_trades.get(p, []))}
                           for p in periods},
        })
    eligible_sha = {p: _bv.bar_list_sha256(pair, tf_token, "eligible", p, eligible_p[p])
                    for p in periods}
    entry_sha = {p: _bv.bar_list_sha256(pair, tf_token, "entry_frozen", p, entry_p[p])
                 for p in periods}
    # Strategy comparison observations: evaluated once per period and reused for both arms
    # (the value does not depend on arm). Evaluating inside the arm loop counted them twice.
    strat_by_p: Dict[str, Tuple[List[Dict[str, Any]], Optional[float], bool, int]] = {}
    for p in periods:
        strat_obs_p: List[Dict[str, Any]] = []
        sv, sb, ss = _corrected_bucket_r(
            strategy_trades.get(p, []), pair=pair, accounting=accounting,
            arm="STRATEGY", period=p, seed=None, primary_tf=primary_tf, invalid_obs=strat_obs_p,
            audit=audit)
        strat_by_p[p] = (strat_obs_p, sv, sb, ss)
    for arm, p in cell_keys:
        k = (arm, p)
        strat_obs, strat_val, strat_bad, strat_stale = strat_by_p[p]
        recs = streams[k]
        fx_invalid_seeds = sum(1 for b in seed_fx[k] if b)
        unexec_total = sum(s["unexecutable"] for s in recs)
        excl_by_reason = {r: sum(s["excluded"][r] for s in recs) for r in excluded_reasons}
        if strat_bad or fx_invalid_seeds > 0:
            status = "INVALID_FX"
            summ = {"p95": None, "verdict": None, "n_seeds_beaten": None, "n_seeds_tied": None}
        else:
            summ = _bv.cell_summary(strat_val, seed_vals[k], unexecutable_total=unexec_total,
                                    frozen_list=(arm == _bv.ARM_B))
            status = ("VALID" if summ["status"] == _bv.SAMPLE_STATUS_OK
                      else "INSUFFICIENT_SAMPLE")
        cell = {"status": status, "accounting": ACCOUNTING_USD_CORRECTED, "currency": "USD",
                "strategy_value": strat_val, "seed_values": list(seed_vals[k]),
                "seeds_total": len(seed_vals[k]),
                "seeds_valid": sum(1 for v in seed_vals[k] if v is not None),
                "fx_invalid_seeds": fx_invalid_seeds,
                "strategy_fx_invalid": strat_bad,
                "invalid_observations": invalid_obs[k],
                "strategy_invalid_observations": strat_obs,
                "stale_fill_count": stale_n[k] + strat_stale,
                "p95": summ.get("p95"), "verdict": summ.get("verdict"),
                "n_seeds_beaten": summ.get("n_seeds_beaten"),
                "n_seeds_tied": summ.get("n_seeds_tied"),
                "arm": arm, "period": p,
                "unexecutable_total": unexec_total,
                "draws_total": sum(s["draws"] for s in recs),
                "excluded_by_reason": excl_by_reason,
                "excluded_total": sum(excl_by_reason.values()),
                "eligible_bar_count": len(eligible_p[p]),
                "eligible_bar_sha256": eligible_sha[p],
                "entry_bar_count": len(entry_p[p]),
                "entry_bar_sha256": entry_sha[p],
                "streams": recs}
        cells[f"{arm}|{p}"] = cell
    return cells


def _portfolio_stream_sink(audit: Any, stream_name: str):
    """Per-stream sink for bv's FX records. Enriches each record with the PORTFOLIO schema fields and
    streams it at the conversion event through audit.emit_portfolio. event_seq is the per-stream
    emission order, so the writer's ordering key is strictly increasing."""
    if audit is None:
        return None
    seq = [0]

    def _sink(rec: Dict[str, Any]) -> None:
        seq[0] += 1
        out = dict(rec)
        out.update(schema_version=_fxaw.SCHEMA_VERSION, arm=_fxaw.ARM_PORTFOLIO, event_seq=seq[0],
                   event_type=rec["stage"],
                   conversion_status=rec.get("conversion_status") or (
                       _fxaw.STATUS_IDENTITY if rec.get("fx_rate_convention") == "identity" else _fxaw.STATUS_EURUSD_OK),
                   fx_stale=bool(rec.get("fx_stale", False)))
        audit.emit_portfolio(stream_name, out)

    return _sink


def _simulate_strategy_ledgers(*, pair, split_policy, accounting, trades_is, trades_val, trades_oos,
                               closes, bar_open_utc, primary_tf, pwin, index_split_idx, n_4h,
                               portfolio_audit: Any = None) -> Dict[str, Any]:
    """Run the three strategy ledgers (IS, validation, OOS) for one split policy.

    Each ledger is a separate account with its own ACCOUNT_BALANCE. The random baseline is never
    passed here. Corrected-accounting extras are validated before any simulation runs.
    """
    bar_close_utc = [_exit_close_utc(d, primary_tf) for d in bar_open_utc]
    caps = dict(start_balance=ACCOUNT_BALANCE, risk_pct=RISK_PER_TRADE_PCT,
                max_concurrent=(MAX_CONCURRENT_POSITIONS if CAPS_ENABLED else None),
                max_exposure_pct=(MAX_EXPOSURE_PCT if CAPS_ENABLED else None),
                lot_spec=LOT_SPECS[pair],
                entry_open_utc=bar_open_utc, scheduled_close_utc=bar_close_utc)
    kw = {**caps, **_strategy_ledger_kwargs(pair, accounting, bar_open_utc, bar_close_utc, len(closes))}

    def _kw_for(split: str) -> Dict[str, Any]:
        # Each split is its own account; its FX records stream to its own PORTFOLIO stream.
        return {**kw, "fx_audit_sink": _portfolio_stream_sink(
            portfolio_audit, f"PORTFOLIO|{pair}|{primary_tf}|{split}")}

    if split_policy == "index":
        # IS: decision_idx < split; window [WARMUP, max_exit_IS + 1). Empty IS -> [WARMUP, WARMUP).
        # Validation: none in the index policy (empty window [split, split)).
        # OOS: decision_idx >= split; window [split, n).
        _is_end = (max(int(t.exit_index) for t in trades_is) + 1) if trades_is else WARMUP_CANDLES
        return {
            "strategy_is":  _bv.simulate_checked(_to_candidates(trades_is), closes, WARMUP_CANDLES, _is_end, **_kw_for("IS")),
            "strategy_val": _bv.simulate_checked([], closes, index_split_idx, index_split_idx, **_kw_for("VAL")),
            "strategy_oos": _bv.simulate_checked(_to_candidates(trades_oos), closes, index_split_idx, n_4h, **_kw_for("OOS")),
        }
    _is_bars, _val_bars, _oos_bars = pwin[_bv.PERIOD_TRAIN], pwin[_bv.PERIOD_VALIDATION], pwin[_bv.PERIOD_OOS]
    return {
        "strategy_is":  _bv.simulate_checked(_to_candidates(trades_is),  closes, _is_bars[0],  _is_bars[1],  **_kw_for("IS")),
        "strategy_val": _bv.simulate_checked(_to_candidates(trades_val), closes, _val_bars[0], _val_bars[1], **_kw_for("VAL")),
        "strategy_oos": _bv.simulate_checked(_to_candidates(trades_oos), closes, _oos_bars[0], _oos_bars[1], **_kw_for("OOS")),
    }


def _index_strategy_evidence_corrected(*, pair: str, accounting: StrategyAccounting, primary_tf: str,
                                       strategy_trades: Dict[str, List["Trade"]], audit: Any) -> None:
    """Stage 4E, index policy, corrected USD: strategy conversion evidence only.

    Emits the STRATEGY observations once per period (no seed loop, no Arm A/B population, no random
    stream). Records the simulator population as strategy trades only. Random comparison stays unavailable."""
    if accounting.mode != ACCOUNTING_USD_CORRECTED:
        raise ValueError("index strategy evidence requires corrected USD accounting")
    periods = (_bv.PERIOD_TRAIN, _bv.PERIOD_VALIDATION, _bv.PERIOD_OOS)
    audit.set_population({
        "source": "simulator", "verifiable_from_stream": False,
        "random_comparison": "unavailable_split_policy_index",
        "per_period": {p: {"strategy_trades": len(strategy_trades.get(p, []))} for p in periods},
    })
    for p in periods:
        _corrected_bucket_r(strategy_trades.get(p, []), pair=pair, accounting=accounting,
                            arm="STRATEGY", period=p, seed=None, primary_tf=primary_tf,
                            invalid_obs=[], audit=audit)


def _random_cells_for_run(*, accounting: StrategyAccounting, split_policy: str,
                          records: List[Dict[str, Any]], pair: str, tf_token: str, primary_tf: str,
                          cfg: Dict, df_4h_full: pd.DataFrame, atr_series: pd.Series,
                          dt_index: pd.Index, cost_entry: float, cost_exit: float,
                          strategy_trades: Dict[str, List["Trade"]],
                          audit: Any = None,
                          executable: Optional[np.ndarray] = None) -> Dict[str, Any]:
    """Stage 4E comparison dispatch. The strategy and random R of one comparison always share a currency.

    index policy: random comparison unavailable (unchanged). Corrected USD: converted strategy R is
    compared only with converted random R (_random_baseline_cells_corrected). Legacy: native R
    against native random R (_random_baseline_cells, unchanged). Any other mode is an error."""
    if split_policy == "index":
        if audit is not None:
            _index_strategy_evidence_corrected(pair=pair, accounting=accounting, primary_tf=primary_tf,
                                               strategy_trades=strategy_trades, audit=audit)
        return {"status": "unavailable", "reason": "split_policy=index"}
    kwargs = dict(records=records, pair=pair, tf_token=tf_token, primary_tf=primary_tf, cfg=cfg,
                  df_4h_full=df_4h_full, atr_series=atr_series, dt_index=dt_index,
                  cost_entry=cost_entry, cost_exit=cost_exit, strategy_trades=strategy_trades,
                  executable=executable)
    if accounting.mode == ACCOUNTING_USD_CORRECTED:
        return _random_baseline_cells_corrected(**kwargs, accounting=accounting, audit=audit)
    if accounting.mode == ACCOUNTING_LEGACY:
        return _random_baseline_cells(**kwargs)
    raise ValueError(f"unknown accounting mode {accounting.mode!r}")


class AuditReferenceError(ValueError):
    """Corrected-mode audit evidence or its reference is missing, incomplete or inconsistent.
    Raised while building the result document, so nothing is inserted."""


def _audit_reference(run_dir: str, verified: Dict[str, Any]) -> Dict[str, Any]:
    """Compact reference to a verified COMPLETE manifest. Built only from the manifest bytes on disk,
    which must equal the manifest that verify_run just checked. Contains no records and no invalid-observation lists."""
    with open(os.path.join(run_dir, _fxaw.MANIFEST_NAME), "rb") as fh:
        raw = fh.read()
    if json.loads(raw.decode("utf-8")) != verified:
        raise AuditReferenceError("audit manifest changed between verification and reference capture")
    artifacts = []
    for a in verified["artifacts"]:
        parts = a["stream"].split("__")
        if len(parts) != 4:
            raise AuditReferenceError(f"stream name is not instrument__timeframe__arm__period: {a['stream']!r}")
        instrument, timeframe, arm, period = parts
        artifacts.append({"instrument": instrument, "timeframe": timeframe, "arm": arm, "period": period,
                          "path": a["path"], "sha256": a["sha256"], "record_count": a["record_count"],
                          "counters": a["counters"]})
    return {"schema_version": _fxaw.SCHEMA_VERSION,
            "manifest_path": _fxaw.MANIFEST_NAME,
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "verification_status": "VERIFIED",
            "total_records": verified["total_records"],
            "simulator_population": verified.get("simulator_population"),
            "artifacts": artifacts}


def _audit_document_refs(r: "PairResult") -> Dict[str, Any]:
    """Return the audit reference for a corrected pair result, or raise AuditReferenceError."""
    ref = r.audit_ref
    if not isinstance(ref, dict):
        raise AuditReferenceError(f"{r.pair}: corrected result has no verified audit reference")
    if (ref.get("schema_version") != _fxaw.SCHEMA_VERSION or ref.get("verification_status") != "VERIFIED"
            or ref.get("manifest_path") != _fxaw.MANIFEST_NAME or not ref.get("manifest_sha256")):
        raise AuditReferenceError(f"{r.pair}: audit reference is incomplete or not verified")
    arts = ref.get("artifacts") or []
    if not arts:
        raise AuditReferenceError(f"{r.pair}: audit reference lists no artifacts")
    if sum(a["record_count"] for a in arts) != ref.get("total_records"):
        raise AuditReferenceError(f"{r.pair}: audit reference record total does not reconcile")
    seen = set()
    for a in arts:
        if a["instrument"] != r.pair:
            raise AuditReferenceError(f"{r.pair}: artifact {a['path']} belongs to {a['instrument']}")
        if a["arm"] not in (_bv.ARM_A, _bv.ARM_B, "STRATEGY", _fxaw.ARM_PORTFOLIO) or a["period"] not in (
                _bv.PERIOD_TRAIN, _bv.PERIOD_VALIDATION, _bv.PERIOD_OOS):
            raise AuditReferenceError(f"{r.pair}: artifact {a['path']} has unknown arm or period")
        key = (a["timeframe"], a["arm"], a["period"])
        if key in seen:
            raise AuditReferenceError(f"{r.pair}: duplicate audit artifact for {key}")
        seen.add(key)
    return ref


def _publish_audit_run(sink: "_fxaw.AuditSink", run_dir: str) -> Dict[str, Any]:
    """Close every audit stream, verify every artifact and the reconciliation counters, and only then
    publish the COMPLETE manifest atomically. A verification failure raises before any COMPLETE manifest
    exists, so no result document is published for this run. Returns the compact reference to the verified run."""
    infos = sink.close_all()
    artifacts = []
    total = 0
    for name in sink.order:
        info = infos[name]
        is_portfolio = info.get("kind") == _fxaw.KIND_PORTFOLIO
        entry = {"stream": name, "path": info["path"], "sha256": info["sha256"],
                 "record_count": info["record_count"],
                 "counters": info["counters"] if is_portfolio else sink.counters[name]}
        if is_portfolio:
            entry["kind"] = _fxaw.KIND_PORTFOLIO
        artifacts.append(entry)
        total += info["record_count"]
    _fxaw.verify_listing(run_dir, artifacts, total)
    _fxaw.write_manifest(run_dir, {"artifacts": artifacts, "total_records": total,
                                   "simulator_population": sink.population})
    try:
        return _audit_reference(run_dir, _fxaw.verify_run(run_dir))
    except Exception as exc:
        # COMPLETE was already published. Demote it so the run is never left COMPLETE and failed.
        try:
            _fxaw.quarantine_complete_manifest(run_dir, f"post-publication verification failed: {exc}")
        except Exception as q:  # the COMPLETE manifest may remain; the runner still rejects it via result absence
            exc.add_note(f"quarantine failed, COMPLETE manifest may remain: {q}")
        raise


def _audit_failure_status(exc: BaseException) -> str:
    """Classify an exception raised inside the audit window so fatal FX, audit write, audit verify,
    interruption and other run failures stay distinct in the failure manifest."""
    if isinstance(exc, _fxaw.AuditVerifyError):
        return _fxaw.STATUS_FAILED_AUDIT_VERIFY
    if isinstance(exc, _fxaw.AuditWriteError):
        return _fxaw.STATUS_FAILED_AUDIT_WRITE
    if isinstance(exc, _fxc.FxError):
        return _fxaw.STATUS_FAILED_FX_FATAL
    if not isinstance(exc, Exception):
        return _fxaw.STATUS_INTERRUPTED
    return _fxaw.STATUS_FAILED_RUN


def _rwp_tf_label(tf: str) -> str:
    """Map engine timeframe constants ("1h"/"4h") to the research policy labels ("H1"/"H4")."""
    return {TF_1H: "H1", TF_4H: "H4"}[tf]


async def _run_walkforward(
    pair: str,
    cfg: Dict,
    tfs: Dict[str, Optional[pd.DataFrame]],
    system: "HybridPortfolioSystemV3",
    corr_dfs: Optional[Dict[str, Optional[pd.DataFrame]]] = None,
    strategy_mode: str = "original",
    confidence_threshold: float = 70.0,
    accounting: Optional["StrategyAccounting"] = None,
) -> PairResult:
    """
    Walk forward one 4H candle at a time and call the production signal.

    Parameters
    ----------
    corr_dfs : Optional dict of correlation asset DataFrames keyed by short
               symbol name (e.g. "DXY", "EURUSD").  When provided, a
               price_data dict is built at each step and passed to
               generate_signal() so the correlation engine can filter
               signals based on USD-regime changes.
    strategy_mode : str
               Which strategy philosophy to use.  Passed directly to
               generate_signal().  One of: "original", "mean_reversion",
               "price_action", "macro_filtered", "consensus".
    confidence_threshold : float
               Minimum confidence % required to take a trade.

    Returns a PairResult with all trades and split statistics.
    """
    df_primary    = tfs.get(TF_4H)
    df_1h_full    = tfs.get(TF_1H)
    # Backtest-only: BT_PRIMARY_TF=1h runs the whole walk-forward on H1 bars.
    # Indicators, exits and the bar-close lookup all follow the primary frame.
    primary_tf    = TF_1H if os.environ.get("BT_PRIMARY_TF", "").strip().lower() == "1h" else TF_4H
    if primary_tf == TF_1H and df_1h_full is None:
        raise RuntimeError("BT_PRIMARY_TF=1h but the H1 primary frame is missing; refusing to fall back to H4")
    if primary_tf == TF_1H and df_1h_full is not None:
        df_primary = df_1h_full
    # Research weekend policy (BT_RESEARCH_WEEKEND_POLICY=1): exec masks on the full frames.
    # Legacy (flag off): exec_arr None, df_1h_mtf is df_1h_full, loop start WARMUP_CANDLES.
    if _rwp.policy_enabled():
        exec_arr = _rwp.executable_mask(df_primary, _rwp_tf_label(primary_tf))
        _h1_exec = _rwp.executable_mask(df_1h_full, _rwp_tf_label(TF_1H)) if df_1h_full is not None else None
        df_1h_mtf = (df_1h_full.loc[_h1_exec].reset_index(drop=True)
                     if df_1h_full is not None else None)
        _loop_start = max(WARMUP_CANDLES, _rwp.warmup_start_index(exec_arr, WARMUP_CANDLES))
    else:
        exec_arr = None
        df_1h_mtf = df_1h_full
        _loop_start = WARMUP_CANDLES
    df_daily_full = tfs.get(TF_DAILY)
    df_weekly_full= tfs.get(TF_WEEKLY)
    if exec_arr is not None and df_daily_full is not None:
        _loop_start = max(_loop_start, _rwp.daily_gate_index(df_primary, _rwp_tf_label(primary_tf), _rwp.daily_gate_close(df_daily_full)))

    if df_primary is None or len(df_primary) < WARMUP_CANDLES + TIMEOUT_CANDLES + 10:
        print(f"  ✗ Insufficient 4H data for {pair} — skipping.", flush=True)
        return PairResult(pair=pair, data_source="insufficient", candles_4h=0, split_idx=0)

    n_4h      = len(df_primary)
    # Task 60: period windows from bar OPEN instants (B1, B2). Train starts after warm-up.
    _pwin         = _bv.period_index_windows(df_primary["datetime"], WARMUP_CANDLES)
    split_idx     = _pwin[_bv.PERIOD_VALIDATION][0]   # training ends, validation starts (B1)
    oos_start_idx = _pwin[_bv.PERIOD_OOS][0]          # out-of-sample starts (B2)

    # BT_SPLIT_POLICY=index only: baseline 283287c split (primary-frame length convention).
    index_split_idx = int(n_4h * IN_SAMPLE_RATIO)

    # Pre-compute ATR. Policy path: Wilder ATR runs on the executable (non-filler) rows only,
    # so filler bars never enter the recursion; values are mapped back to the original row
    # positions and filler rows stay NaN. Legacy path is unchanged.
    if exec_arr is not None:
        _exec_pos = np.flatnonzero(exec_arr)
        _atr_exec = _compute_atr_series(df_primary.iloc[_exec_pos].reset_index(drop=True), ATR_PERIOD)
        atr_series = pd.Series(np.nan, index=df_primary.index, dtype=float)
        atr_series.iloc[_exec_pos] = _atr_exec.values
    else:
        atr_series = _compute_atr_series(df_primary, ATR_PERIOD)

    # ATR stats (skip NaN warmup)
    valid_atrs = atr_series.dropna().values
    atr_mean   = float(valid_atrs.mean()) if len(valid_atrs) else 0.0
    atr_min    = float(valid_atrs.min())  if len(valid_atrs) else 0.0
    atr_max    = float(valid_atrs.max())  if len(valid_atrs) else 0.0

    result = PairResult(
        pair=pair,
        data_source="real",
        candles_4h=n_4h,
        split_idx=split_idx,
        oos_start_idx=oos_start_idx,
        atr_mean=atr_mean,
        atr_min=atr_min,
        atr_max=atr_max,
        strategy_mode=strategy_mode,
        confidence_threshold=confidence_threshold,
    )
    result.calendar_mode = system.calendar_mode
    result.calendar_status = system.CALENDAR_STATUS_DISABLED if system.calendar_mode == "disabled" else "LIVE"
    _cal_before = system.calendar_skipped

    strategy_trades_is:  List[Trade] = []
    strategy_trades_oos: List[Trade] = []
    strategy_trades_val: List[Trade] = []   # Task 60: validation period (B1 to B2)

    _cost_entry, _cost_exit = _bv.CostModel(
        spread=cfg["spread"], commission=cfg["commission"], slippage=cfg["slippage"],
    ).per_side()
    cost = _cost_entry + _cost_exit  # round trip; net = gross - entry - exit

    print(f"\n  Walking forward {n_4h - WARMUP_CANDLES} candles "
          f"(split at candle {split_idx}) …", flush=True)

    _first_signal_printed = False   # diagnostic flag
    all_strat: List[Trade] = []   # every strategy decision, before purge (used by rolling folds)
    _bl_records: List[Dict[str, Any]] = []   # Task 63: eligible decision bars, pass 1
    _purge_breakdown: Dict[str, Dict[str, int]] = {
        "strategy": {r: 0 for r in _CLASS_KEYS},
    }
    tb_signals = None
    if exec_arr is not None and strategy_mode in ("trend_breakout", "pullback"):
        # Research weekend policy: frozen candidates computed on executable rows only, then
        # mapped back to original positions (filler rows NEUTRAL). Params pinned; env not read.
        from ml_engine.trend_breakout import trend_breakout_series
        from ml_engine.research_strategies import pullback_series
        _exec_pos_sig = np.flatnonzero(exec_arr)
        _df_exec = df_primary.iloc[_exec_pos_sig].reset_index(drop=True)
        if strategy_mode == "trend_breakout":
            _sig_exec = trend_breakout_series(_df_exec, lookback=55, ema_period=100, buffer_atr=0.0)
        else:
            _sig_exec = pullback_series(_df_exec, mid=50, slow=200)
        tb_signals = pd.Series("NEUTRAL", index=df_primary.index, dtype=object)
        tb_signals.iloc[_exec_pos_sig] = _sig_exec.values
    elif strategy_mode == "trend_breakout":
        from ml_engine.trend_breakout import trend_breakout_series
        tb_signals = trend_breakout_series(
            df_primary,
            lookback=int(_env_float("BT_BREAKOUT_N") or 20),
            ema_period=int(_env_float("BT_EMA") or 100),
            buffer_atr=float(_env_float("BT_BREAKOUT_BUFFER_ATR") or 0.0),
        )
    elif strategy_mode == "ma_adx":
        from ml_engine.research_strategies import ma_adx_series
        tb_signals = ma_adx_series(df_primary)
    elif strategy_mode == "pullback":
        from ml_engine.research_strategies import pullback_series
        tb_signals = pullback_series(df_primary)
    elif strategy_mode in ("tb_union", "tb_confirmed"):
        from ml_engine.trend_breakout import trend_breakout_series
        _fast = trend_breakout_series(df_primary, 55, 100)
        if strategy_mode == "tb_union":
            # N55 first; the slow breakout (120 / EMA300) only when N55 is silent.
            _slow = trend_breakout_series(df_primary, 120, 300)
            tb_signals = _fast.where(_fast != "NEUTRAL", _slow)
        else:
            tb_signals = _fast
    # Optional trend filter: only trade in the direction of the EMA (BT_TREND_EMA = period)
    _trend_ema_n = int(_env_float("BT_TREND_EMA") or 0)
    trend_ema = (
        df_primary["close"].astype(float).ewm(span=_trend_ema_n, adjust=False).mean()
        if _trend_ema_n > 0 else None
    )
    # Optional volatility filter: skip signals when ATR is below BT_VOL_MIN x its
    # rolling 100-candle mean (quiet markets).
    _vol_min = _env_float("BT_VOL_MIN") or 0.0
    atr_mean100 = atr_series.rolling(100, min_periods=50).mean() if _vol_min > 0 else None
    last_exit_idx = -1                      # BT_ONE_AT_A_TIME gating (kept across boundaries)
    n_embargo_excluded = 0                  # Task 60: decision bars never simulated
    n_outside_excluded = 0
    dt_index = pd.Index(df_primary["datetime"])
    # H4 closed-bar snapshot (spec 15.1): each H4 bar's scheduled end is the decision-time
    # snapshot for signal, guard and MTF slices. Only applies when the primary TF is 4h.
    h4_decision = (
        [_bv.h4_scheduled_end(d.to_pydatetime()) for d in df_primary["datetime"]]
        if primary_tf == TF_4H else None
    )
    if h4_decision is not None:
        _n_rej = sum(1 for d in h4_decision if d["scheduled_end"] is None)
        result.h4_rejected_bar_count = _n_rej
        if _n_rej:
            print(f"  H4 scheduled-end: {_n_rej} bars rejected (excluded from windows, never decided)", flush=True)

    for idx in range(_loop_start, n_4h - TIMEOUT_CANDLES):
        current_dt       = df_primary["datetime"].iloc[idx]
        atr              = float(atr_series.iloc[idx])
        if np.isnan(atr) or atr <= 0:
            continue

        # Close time of the current 4H bar — the anchor for all MTF slices.
        # Only bars whose close time <= current_4h_close are considered fully
        # closed and therefore safe to use (strict no-lookahead guarantee).
        if h4_decision is not None:
            _dec = h4_decision[idx]
            if _dec["scheduled_end"] is None:
                continue  # rejected H4 bar: never a decision bar
            current_4h_close = _dec["scheduled_end"]
        else:
            current_4h_close = _get_bar_close_time(current_dt, primary_tf)

        # Task 60 (spec 5): embargo and outside-interval decisions are never simulated.
        if SPLIT_POLICY == "index":
            # Index policy: every eligible decision is walked; membership by decision index.
            _dpd = _bv.PERIOD_TRAIN if idx < index_split_idx else _bv.PERIOD_OOS
        else:
            _dpd = _bv.decision_period(current_4h_close)
            if _dpd == _bv.PURGE_EMBARGO:
                n_embargo_excluded += 1
                continue
            if _dpd == _bv.PURGE_OUTSIDE:
                n_outside_excluded += 1
                continue
        # Task 63: every eligible decision bar (after embargo/outside skip) is recorded
        # before any strategy gate: Arm A draws on it, and Arm B freezes gate-passing ones.
        if exec_arr is not None and not (exec_arr[idx] and exec_arr[idx + 1]):
            continue  # policy: filler decision bar, or entry bar (idx+1) is filler: not a decision
        _rec = {"idx": idx, "period": _dpd, "dt": current_dt, "close4h": current_4h_close,
                "atr": atr, "gate2": False, "strat_open": False}
        _bl_records.append(_rec)

        # ── Build rolling windows ────────────────────────────────────────────
        if h4_decision is not None:
            # Exclude any H4 bar whose scheduled end is later than the snapshot, and any rejected bar.
            _keep = [
                k for k in range(max(0, idx - ROLLING_WINDOW_4H + 1), idx + 1)
                if h4_decision[k]["scheduled_end"] is not None
                and h4_decision[k]["scheduled_end"] <= current_4h_close
                and (exec_arr is None or exec_arr[k])
            ]
            df_4h_window = df_primary.iloc[_keep].copy()
        else:
            _wpos = [k for k in range(max(0, idx - ROLLING_WINDOW_4H + 1), idx + 1)
                     if exec_arr is None or exec_arr[k]]
            df_4h_window = df_primary.iloc[_wpos].copy()
        df_daily_window = _slice_mtf_df(df_daily_full, TF_DAILY,  current_4h_close, ROLLING_WINDOW_DAILY)

        # MTF slices — only fully-closed bars (close_time <= current_4h_close)
        mtf_dfs = {
            "1h":     _slice_mtf_df(df_1h_mtf,     TF_1H,    current_4h_close, 100),
            "4h":     df_4h_window,
            "1day":   df_daily_window,
            "1week":  _slice_mtf_df(df_weekly_full, TF_WEEKLY, current_4h_close, 52),
        }

        # ── Diagnostic: MTF slice proof every 100 candles ────────────────────
        if (idx - WARMUP_CANDLES) % 100 == 0:
            for tf_label, tf_key in [("1h", TF_1H), ("1day", TF_DAILY), ("1week", TF_WEEKLY)]:
                tf_df = mtf_dfs.get(tf_label)
                if tf_df is not None and not tf_df.empty:
                    last_bar_dt   = tf_df["datetime"].iloc[-1]
                    bar_close_t   = _get_bar_close_time(last_bar_dt, tf_key)
                    fully_closed  = bar_close_t <= current_4h_close
                    print(
                        f"  [MTF proof idx={idx}] {tf_label}: "
                        f"last_dt={last_bar_dt.strftime('%Y-%m-%d %H:%M')}  "
                        f"close_time={bar_close_t.strftime('%Y-%m-%d %H:%M')}  "
                        f"4h_close={current_4h_close.strftime('%Y-%m-%d %H:%M')}  "
                        f"fully_closed={'✅' if fully_closed else '❌ LOOKAHEAD'}",
                        flush=True,
                    )

        # ── Build price_data for correlation engine ──────────────────────────
        # Construct a dict of close-price Series aligned to the current bar.
        # The primary symbol is always included; correlation assets are sliced
        # to only include candles whose datetime <= current bar's datetime so
        # there is no lookahead bias.
        price_data: Dict[str, pd.Series] = {}

        # Primary symbol — use the rolling 4H window already built above
        if len(df_4h_window) > 0:
            price_data[pair] = df_4h_window["close"].reset_index(drop=True)

        # Correlation assets — align by datetime to avoid lookahead
        if corr_dfs:
            for corr_symbol, corr_df in corr_dfs.items():
                if corr_df is None or len(corr_df) == 0:
                    continue
                # Keep only candles whose datetime <= current 4H bar datetime
                # Keep only correlation bars whose CLOSE is at or before the decision bar's close
                # (harness-level rule: _bv.correlation_mask, unit-tested in test_correlation_masking.py).
                mask, rejected_off_grid = _bv.correlation_mask_report(
                    corr_df["datetime"], current_4h_close, "4h")
                if rejected_off_grid > 0:
                    raise CorrelationFeedError(
                        f"Correlation feed {corr_symbol}: {rejected_off_grid} 4H bar(s) "
                        f"are off the UTC grid (00/04/08/12/16/20). Zero tolerance: the run "
                        f"is stopped, not continued with a partial feed. Investigate the "
                        f"{corr_symbol} timestamps before re-running.")
                aligned = corr_df.loc[mask, "close"]
                if len(aligned) > 0:
                    price_data[corr_symbol] = aligned.reset_index(drop=True)

        # Only pass price_data when we have the primary symbol + ≥1 corr asset
        _price_data_arg = price_data if len(price_data) >= 2 else None

        # ── Call production signal ───────────────────────────────────────────
        if strategy_mode == "tb_confirmed" and tb_signals.iloc[idx] == "NEUTRAL":
            signal_result = {"signal": "NEUTRAL", "confidence": 0.0, "meets_threshold": False}
        elif strategy_mode in ("trend_breakout", "ma_adx", "pullback", "tb_union"):
            # Research candidate: precomputed, no lookahead (see ml_engine/trend_breakout.py)
            _tb = tb_signals.iloc[idx]
            signal_result = {
                "signal": _tb,
                "confidence_pct": 100.0 if _tb in ("BUY", "SELL") else 0.0,
                "component_votes": {"breakout": _tb},
            }
        else:
            try:
                # Patch MTF confirmation to use pre-fetched data (no live API calls)
                mtf_result = system.mtf_confirmation.analyze_sync(
                    dfs={tf: df for tf, df in mtf_dfs.items() if df is not None},
                    symbol=pair,
                )
                # Temporarily override the async analyze() to return the sync result
                # by monkey-patching for this one call
                _orig_analyze = system.mtf_confirmation.analyze

                async def _patched_analyze(symbol_arg: str) -> Dict:
                    return mtf_result

                system.mtf_confirmation.analyze = _patched_analyze  # type: ignore[method-assign]

                signal_result = await asyncio.wait_for(
                    system.generate_signal(
                        symbol=pair,
                        df_4h=df_4h_window,
                        df_daily=df_daily_window,
                        price_data=_price_data_arg,
                        strategy_mode="original" if strategy_mode == "tb_confirmed" else strategy_mode,
                        corr_dfs=corr_dfs,
                        as_of=current_4h_close,
                    ),
                    timeout=15.0,
                )
            except asyncio.TimeoutError:
                signal_result = {"signal": "NEUTRAL", "confidence": 0.0, "meets_threshold": False}
            except Exception as exc:
                logger.debug(f"Signal error at idx={idx}: {exc}")
                signal_result = {"signal": "NEUTRAL", "confidence": 0.0, "meets_threshold": False}
            finally:
                # Restore original async analyze
                try:
                    system.mtf_confirmation.analyze = _orig_analyze  # type: ignore[method-assign]
                except Exception:
                    pass

        # ── Research trend gate (Task 5). Off in baseline; mean_reversion only. ──
        if _RESEARCH_TREND_GATE and strategy_mode == "mean_reversion" \
                and signal_result.get("signal") in ("BUY", "SELL"):
            _tg_frame = None
            if df_daily_window is not None and "datetime" in df_daily_window.columns:
                # trend_gate needs a UTC DatetimeIndex; the slice carries bar opens in a column.
                _tg_frame = df_daily_window.set_index(pd.DatetimeIndex(pd.to_datetime(df_daily_window["datetime"], utc=True)))
            _tg_ok, _tg_reason, _ = _trend_gate(signal_result["signal"], _tg_frame, current_4h_close)
            if not _tg_ok:
                _RESEARCH_TREND_REJECTS[_tg_reason] = _RESEARCH_TREND_REJECTS.get(_tg_reason, 0) + 1
                signal_result = {"signal": "NEUTRAL", "confidence": 0.0, "meets_threshold": False,
                                 "rejection_reason": _tg_reason}

        result.signals_raw += 1
        # Reporting only: macro availability bucket for this decision (no effect on signal).
        _mc_reason = ((signal_result.get("components") or {}).get("macro_filter") or {}).get("macro_reason")
        _mc_bucket = _MACRO_REASON_BUCKET.get(_mc_reason, "other")
        result.macro_counts[_mc_bucket] += 1
        _rec["macro_status"] = _mc_bucket
        signal     = signal_result.get("signal", "NEUTRAL")
        if strategy_mode == "tb_confirmed" and signal != tb_signals.iloc[idx]:
            signal = "NEUTRAL"           # old logic must agree with the breakout's direction
        # "original" mode returns confidence as a 0-1 fraction and also provides
        # confidence_pct (0-100); the other modes return a percentage in
        # "confidence". Thresholds are percentages, so prefer confidence_pct
        # (this is also what the live server does in gold_server_v3.py).
        _conf_pct  = signal_result.get("confidence_pct")
        confidence = float(_conf_pct if _conf_pct is not None else signal_result.get("confidence", 0.0))

        # ── Diagnostic: log every signal evaluation with component votes ─────
        _votes           = signal_result.get("component_votes", {})
        _conf_components = signal_result.get("confidence_components", {})
        _quality         = signal_result.get("signal_quality", "N/A")
        _rejection       = signal_result.get("rejection_reason", "")
        _macro_modifier  = signal_result.get("macro_modifier", None)

        # Build a human-readable vote string that works for all strategy modes
        if _votes:
            _vote_str = "  ".join(f"{k}={v}" for k, v in _votes.items())
        else:
            _vote_str = "votes=N/A"

        # Confidence breakdown (original mode has A/B/C; new modes may differ)
        if _conf_components:
            _conf_str = "  ".join(
                f"{k}={v:.0f}%" for k, v in _conf_components.items()
            )
        else:
            _conf_str = ""

        # Macro modifier annotation
        _macro_str = (
            f"  macro_mod={_macro_modifier:+.0%}" if _macro_modifier is not None else ""
        )

        if signal in ("BUY", "SELL") and confidence >= confidence_threshold:
            print(
                f"  [SIGNAL idx={idx}] {signal} conf={confidence:.1f}% "
                f"quality={_quality}  {_vote_str}  {_conf_str}{_macro_str}",
                flush=True,
            )
        elif signal in ("BUY", "SELL"):
            # Signal fired but below threshold
            print(
                f"  [FILTERED idx={idx}] {signal} conf={confidence:.1f}% "
                f"(below {confidence_threshold:.0f}%)  {_vote_str}  {_conf_str}{_macro_str}",
                flush=True,
            )
        elif _rejection:
            # Rejected — log reason every 50 candles to avoid spam
            if (idx - WARMUP_CANDLES) % 50 == 0:
                print(
                    f"  [REJECTED idx={idx}] {_rejection}  {_vote_str}",
                    flush=True,
                )

        # ── Trend filter (optional) ──────────────────────────────────────────
        if trend_ema is not None and signal in ("BUY", "SELL"):
            _c = float(df_primary["close"].iloc[idx])
            _e = float(trend_ema.iloc[idx])
            if (signal == "BUY" and _c <= _e) or (signal == "SELL" and _c >= _e):
                signal = "NEUTRAL"

        # ── Volatility filter (optional) ─────────────────────────────────────
        if atr_mean100 is not None and signal in ("BUY", "SELL"):
            _m = atr_mean100.iloc[idx]
            _a = atr_series.iloc[idx]
            if pd.notna(_m) and pd.notna(_a) and _m > 0 and (_a / _m) < _vol_min:
                signal = "NEUTRAL"

        # ── Confidence filter ────────────────────────────────────────────────
        # Gate 2 (production trade decision, gold_server_v3 L1358): reject if
        # NEUTRAL or confidence < MIN_CONFIDENCE. Gate 1 is informational only.
        if not _bv.gate2_accepts(signal, confidence, min_conf=confidence_threshold):
            continue

        result.signals_used += 1
        _rec["gate2"] = True
        _rec["strat_open"] = bool(ONE_AT_A_TIME and idx <= last_exit_idx)
        # Executable entry: the signal is known only at this bar's close, so the
        # first executable price is the NEXT bar's open (not this bar's close).
        entry = float(df_primary["open"].iloc[idx + 1])

        # ── Build TP / SL levels ─────────────────────────────────────────────
        if signal == "BUY":
            sl_price  = round(entry - atr * cfg["atr_sl"],  cfg["decimals"])
            tp1_price = round(entry + atr * cfg["atr_tp1"], cfg["decimals"])
            tp2_price = round(entry + atr * cfg["atr_tp2"], cfg["decimals"])
            tp3_price = round(entry + atr * cfg["atr_tp3"], cfg["decimals"])
        else:
            sl_price  = round(entry + atr * cfg["atr_sl"],  cfg["decimals"])
            tp1_price = round(entry - atr * cfg["atr_tp1"], cfg["decimals"])
            tp2_price = round(entry - atr * cfg["atr_tp2"], cfg["decimals"])
            tp3_price = round(entry - atr * cfg["atr_tp3"], cfg["decimals"])

        # Task 63: pip distance is an execution constraint, not an eligibility rule.
        if not _bv.pip_ok(entry, sl_price, cfg["pip_value"]):
            continue

        if ONE_AT_A_TIME and idx <= last_exit_idx:
            continue                         # previous trade still open

        # ── Strategy trade ───────────────────────────────────────────────────
        strat_trade = Trade(
            pair=pair, direction=signal,
            entry_price=entry, entry_time=current_dt,
            sl_price=sl_price, tp1_price=tp1_price,
            tp2_price=tp2_price, tp3_price=tp3_price,
            atr_at_entry=atr, cost_per_unit=cost,
            candle_idx=idx, confidence=confidence,
            signal_source="strategy",
            entry_cost_per_unit=_cost_entry, exit_cost_per_unit=_cost_exit,
            decision_time=current_4h_close,
            fill_time=df_primary["datetime"].iloc[idx + 1].to_pydatetime(),
        )
        _sim_kw = {} if exec_arr is None else {"executable": exec_arr}
        strat_trade = _simulate_trade(strat_trade, df_primary, idx, atr_series, exit_tf=primary_tf, **_sim_kw)
        strat_trade.exit_index = _exit_bar_index(strat_trade, dt_index)
        strat_trade.exit_verification = verify_exit_multipliers(strat_trade, cfg)
        # Explicit reason tags from the engine's component votes (not inferred later).
        if isinstance(_votes, dict) and "A_trend" in _votes:
            strat_trade.tags = _bv.reason_tags(
                str(_votes.get("A_trend", "NEUTRAL")),
                str(_votes.get("B_sr", "NEUTRAL")),
                str(_votes.get("C_mtf", "NEUTRAL")),
                signal,
            )
        if ONE_AT_A_TIME:
            try:
                last_exit_idx = int(dt_index.get_loc(strat_trade.exit_time))
            except Exception:
                last_exit_idx = idx + TIMEOUT_CANDLES

        # ── Purge: classify the strategy decision by its ACTUAL exit bar ─────
        # Trade occupies bars d+1..exit_index inclusive; reaching or crossing a period
        # end is crossing-excluded (backtest_validation.classify_trade_ts).
        all_strat.append(strat_trade)
        if SPLIT_POLICY == "index":
            # Index policy: membership by decision index (no date classification, no crossing purge).
            if idx < index_split_idx:
                strategy_trades_is.append(strat_trade)
            else:
                strategy_trades_oos.append(strat_trade)
            continue
        _sr = _bv.classify_trade_ts(current_4h_close,
                                    _exit_close_utc(strat_trade.exit_time, primary_tf))
        _purge_breakdown["strategy"][_sr] += 1
        if _sr == _bv.PURGE_KEEP_TRAIN:
            strategy_trades_is.append(strat_trade)
        elif _sr == _bv.PERIOD_VALIDATION:
            strategy_trades_val.append(strat_trade)
        elif _sr == _bv.PURGE_KEEP_TEST:
            strategy_trades_oos.append(strat_trade)

    # ── Task 63 random baselines: 200 seeds, per-key SHA256 streams (Arm B primary) ─
    # Index policy: random baseline uses date-period classification, so it is not computed.
    if accounting is None:
        accounting = STRATEGY_ACCOUNTING
    # Stage 4E audit destination: set by the comparison runner (BT_FX_AUDIT_DIR). Corrected mode only.
    _audit_dir = os.environ.get("BT_FX_AUDIT_DIR", "").strip()
    _audit_sink = None
    if _audit_dir and accounting.mode == ACCOUNTING_USD_CORRECTED:
        os.makedirs(_audit_dir, exist_ok=False)
        _audit_sink = _fxaw.AuditSink(_audit_dir)
    _audit_ref: Optional[Dict[str, Any]] = None
    try:
        _random_cells = _random_cells_for_run(
            accounting=accounting, split_policy=SPLIT_POLICY, records=_bl_records, pair=pair,
            tf_token=("1H" if primary_tf == TF_1H else "4H"), primary_tf=primary_tf, cfg=cfg,
            df_4h_full=df_primary, atr_series=atr_series, dt_index=dt_index,
            cost_entry=_cost_entry, cost_exit=_cost_exit, executable=exec_arr,
            strategy_trades={_bv.PERIOD_TRAIN: strategy_trades_is,
                             _bv.PERIOD_VALIDATION: strategy_trades_val,
                             _bv.PERIOD_OOS: strategy_trades_oos},
            audit=_audit_sink,
        )
        _pr = _simulate_strategy_ledgers(
            pair=pair, split_policy=SPLIT_POLICY, accounting=accounting,
            trades_is=strategy_trades_is, trades_val=strategy_trades_val, trades_oos=strategy_trades_oos,
            closes=df_primary["close"].astype(float).values,
            bar_open_utc=[d.to_pydatetime() for d in df_primary["datetime"]],
            primary_tf=primary_tf, pwin=_pwin, index_split_idx=index_split_idx, n_4h=n_4h,
            portfolio_audit=_audit_sink,
        )
        if _audit_sink is not None:
            _audit_ref = _publish_audit_run(_audit_sink, _audit_dir)
    except BaseException as exc:
        if _audit_sink is not None:
            _audit_sink.abort_all()
            # Record the failure class so the runner never sees a missing manifest for a failed run.
            # A manifest already present (already demoted by _publish_audit_run) is kept as it is.
            if not os.path.exists(os.path.join(_audit_dir, _fxaw.MANIFEST_NAME)):
                try:
                    _fxaw.write_failure_manifest(_audit_dir, _audit_failure_status(exc),
                                                 f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass  # no manifest could be written; the run still has no COMPLETE manifest
        raise

    result.portfolio = _pr

    # ── Statistics, all from the ledger ─────────────────────────────────────
    result.in_sample  = _stats_from_ledger(strategy_trades_is,  _pr["strategy_is"],  "in-sample", pair)
    result.validation = _stats_from_ledger(strategy_trades_val, _pr["strategy_val"], "validation", pair)
    result.out_sample = _stats_from_ledger(strategy_trades_oos, _pr["strategy_oos"], "out-of-sample", pair)
    result.random_cells = _random_cells
    result.accounting_mode = accounting.mode
    result.audit_ref = _audit_ref if _audit_sink is not None else None
    result.embargo_excluded = n_embargo_excluded
    result.outside_excluded = n_outside_excluded
    _interval_total = len(strategy_trades_is) + len(strategy_trades_val) + len(strategy_trades_oos)
    result.sample_status = {p: "not_applicable_index" for p in (_bv.PERIOD_TRAIN, _bv.PERIOD_VALIDATION, _bv.PERIOD_OOS)} if SPLIT_POLICY == "index" else {
        p: _bv.period_sample_status(p, c, _interval_total, _pwin[p][1] - _pwin[p][0])
        for p, c in ((_bv.PERIOD_TRAIN, len(strategy_trades_is)),
                     (_bv.PERIOD_VALIDATION, len(strategy_trades_val)),
                     (_bv.PERIOD_OOS, len(strategy_trades_oos)))
    }


    _sb = _purge_breakdown["strategy"]
    result.purge_breakdown = ({"status": "not_applicable_index"} if SPLIT_POLICY == "index"
                              else _purge_breakdown)
    result.purge_dropped = None if SPLIT_POLICY == "index" else (
        sum(_sb.values()) - _sb[_bv.PURGE_KEEP_TRAIN]
        - _sb[_bv.PERIOD_VALIDATION] - _sb[_bv.PURGE_KEEP_TEST])
    result.calendar_checks_skipped = system.calendar_skipped - _cal_before
    result.split_policy = SPLIT_POLICY
    result.index_split_idx = index_split_idx if SPLIT_POLICY == "index" else None
    result.effective_config = {
        "split_policy": SPLIT_POLICY,
        "caps_enabled": CAPS_ENABLED,
        "one_at_a_time": bool(ONE_AT_A_TIME),
        "entry_rule": "open[idx+1]",
        "warmup_candles": WARMUP_CANDLES,
        "in_sample_ratio": IN_SAMPLE_RATIO,
        "primary_tf": primary_tf,
        "primary_rows": n_4h,
        "primary_first_datetime": str(df_primary["datetime"].iloc[0]),
        "primary_last_datetime": str(df_primary["datetime"].iloc[-1]),
        "mtf_h1_rows": (len(df_1h_full) if df_1h_full is not None else None),
        "mtf_h4_rows": (len(tfs[TF_4H]) if tfs.get(TF_4H) is not None else None),
        "mtf_d1_rows": (len(df_daily_full) if df_daily_full is not None else None),
        "macro": "historical macro not enabled (neutral)",
        "inputs": _csv_input_manifest(pair),
    }
    return result


# ---------------------------------------------------------------------------
# Report printer
# ---------------------------------------------------------------------------

_SEP  = "─" * 72
_SEP2 = "═" * 72


def _bar(value: float, max_val: float, width: int = 18, char: str = "█") -> str:
    if max_val <= 0:
        return ""
    filled = max(0, min(int(round(value / max_val * width)), width))
    return char * filled + "░" * (width - filled)


def _pf_str(pf: float) -> str:
    return "∞" if pf == float("inf") else f"{pf:.2f}"


def _print_split(stats: SplitStats, label: str, ccy: str = "USD") -> None:
    """Print one split's statistics block. Absolute amounts are in the pair's quote currency (ccy)."""
    sign = "+" if stats.return_pct >= 0 else ""
    print(f"\n  ┌─ {label.upper()} (portfolio ledger)")
    print(f"  │  Balance       : {ccy} {stats.start_balance:,.2f} start -> {ccy} {stats.final_balance:,.2f} end")
    if stats.total_trades == 0:
        print(f"  └─ no trades: ledger empty; win rate, profit factor, Sharpe and R average not applicable")
        return
    _caps_note = "" if stats.caps_enabled else "  [caps DISABLED: capacity/exposure not applied]"
    print(f"  │  Trades        : accepted {stats.accepted_trades}  rejected {stats.rejected_trades}  {stats.rejections}{_caps_note}")
    print(f"  │  Win rate      : {stats.win_rate:>6.1f}%  "
          f"(W={stats.wins} L={stats.losses} BE={stats.be_exits} T={stats.timeouts})")
    print(f"  │  Return        : {sign}{stats.return_pct:>+7.2f}%  "
          f"({ccy} {stats.final_balance:,.2f} final)")
    print(f"  │  Profit factor : {_pf_str(stats.profit_factor):>6}  "
          f"Sharpe: {stats.sharpe_ratio:>6.2f}")
    print(f"  │  Max drawdown  : {stats.max_drawdown_pct:>6.2f}%  "
          f"({ccy} {stats.max_drawdown_usd:,.2f})")
    print(f"  └─ Gross P&L {stats.gross_pnl:>+10.2f}  Costs {stats.total_costs:>+8.2f}  "
          f"Net P&L {stats.net_pnl:>+10.2f}  ({ccy}, ledger)")
    _print_risk(stats, label, ccy)


def _print_risk(stats: SplitStats, label: str, ccy: str) -> None:
    """Cumulative risk block. Amounts are in the pair's quote currency (ccy).

    These are CUMULATIVE risk amounts summed over accepted trades. They are not
    maximum drawdown and not realised losses. Price risk is stop distance times
    units; cost risk is the modelled spread, slippage and commission estimate.
    Gaps can make real losses exceed the stop-distance risk.
    """
    r = stats.risk or {}
    if not r:
        return
    rc = r.get("ccy") or ccy
    print(f"  RISK ({label}) cumulative, {rc} — not max drawdown, not realised loss")
    print(f"    Intended risk (sum)          : {rc} {r['intended_risk']:>12,.2f}")
    print(f"    Price-distance risk (lots)   : {rc} {r['price_risk']:>12,.2f}")
    print(f"    Est. transaction-cost risk   : {rc} {r['cost_risk']:>12,.2f}")
    print(f"    Intended minus price risk    : {rc} {r['intended_minus_price']:>12,.2f}")
    print(f"    Rejected BELOW_MIN_LOT       : {r['below_min_lot']}")
    print(f"    Rejected ABOVE_MAX_LOT       : {r['above_max_lot']}")
    print(f"    Gap-through-stop exits       : {r.get('gap_stop_exits', 0)}")
    print(f"    Additional gap loss (beyond stop risk): {rc} {r.get('gap_loss', 0.0):>12,.2f}")


def _print_random_cells(cells: Dict) -> None:
    """Task 63: one line per (arm, period) cell with the 200-seed P95 comparison.

    Draws, unexecutable and excluded columns are totals over all 200 seeds; per-seed
    counts are in the JSON under each cell's 'streams'."""
    if cells.get("status") == "unavailable":
        print(f"  unavailable: {cells.get('reason', 'unknown')}")
        return
    def _f(x, spec):
        return "n/a" if x is None else format(x, spec)
    print(f"  {'arm':<4} {'period':<11} {'strategy':>10} {'P95':>10} {'verdict':>13} "
          f"{'beaten':>7} {'tied':>5} {'invalid':>8} {'unexec':>7} {'draws':>8} "
          f"{'excl_emb':>9} {'excl_out':>9} {'excl_cross':>11}  status")
    for arm, label in (("B", "B*"), ("A", "A")):
        for p in ("train", "validation", "oos"):
            c = cells.get(f"{arm}|{p}")
            if c is None:
                continue
            ex = c["excluded_by_reason"]
            print(f"  {label:<4} {p:<11} {_f(c['strategy_value'], '+.4f'):>10} "
                  f"{_f(c['p95'], '+.4f'):>10} {_f(c['verdict'], ''):>13} "
                  f"{_f(c['n_seeds_beaten'], 'd'):>7} {_f(c['n_seeds_tied'], 'd'):>5} "
                  f"{c['invalid_seeds']:>8} {c['unexecutable_total']:>7} {c['draws_total']:>8} "
                  f"{ex[_bv.PURGE_EMBARGO]:>9} {ex[_bv.PURGE_OUTSIDE]:>9} "
                  f"{ex[_bv.PURGE_CROSSING]:>11}  {c['status']}")
    print("  * Arm B is the primary benchmark. Values are mean net R per period.")
    print("  Counts are totals over 200 seeds. unexec = pip-unexecutable attempts; "
          "excl_* = random trades not kept (embargo, outside period, crossing).")


def _print_comparison(strat: SplitStats, rand: SplitStats, label: str) -> None:
    """Print strategy vs random comparison for one split."""
    edge_wr  = strat.win_rate  - rand.win_rate
    edge_ret = strat.return_pct - rand.return_pct
    edge_pf  = (
        (strat.profit_factor - rand.profit_factor)
        if strat.profit_factor != float("inf") and rand.profit_factor != float("inf")
        else float("nan")
    )
    print(f"\n  ┌─ STRATEGY vs RANDOM  [{label}]")
    print(f"  │  {'Metric':<22} {'Strategy':>10}  {'Random':>10}  {'Edge':>10}")
    print(f"  │  {'─'*22} {'─'*10}  {'─'*10}  {'─'*10}")
    print(f"  │  {'Win rate':<22} {strat.win_rate:>9.1f}%  {rand.win_rate:>9.1f}%  "
          f"{edge_wr:>+9.1f}%")
    print(f"  │  {'Return':<22} {strat.return_pct:>+9.2f}%  {rand.return_pct:>+9.2f}%  "
          f"{edge_ret:>+9.2f}%")
    pf_s = _pf_str(strat.profit_factor)
    pf_r = _pf_str(rand.profit_factor)
    pf_e = f"{edge_pf:>+9.2f}" if not math.isnan(edge_pf) else "       N/A"
    print(f"  │  {'Profit factor':<22} {pf_s:>10}  {pf_r:>10}  {pf_e}")
    print(f"  │  {'Sharpe':<22} {strat.sharpe_ratio:>10.2f}  {rand.sharpe_ratio:>10.2f}  "
          f"{strat.sharpe_ratio - rand.sharpe_ratio:>+10.2f}")
    print(f"  │  {'Max drawdown':<22} {strat.max_drawdown_pct:>9.2f}%  "
          f"{rand.max_drawdown_pct:>9.2f}%  "
          f"{strat.max_drawdown_pct - rand.max_drawdown_pct:>+9.2f}%")
    has_edge = edge_ret > 0 and edge_wr > 0
    verdict  = "✅ EDGE DETECTED" if has_edge else "❌ NO CLEAR EDGE"
    print(f"  └─ Verdict: {verdict}")


OVERFIT_MIN_OOS_TRADES = 30      # research sample-adequacy floor for the OOS verdict
OVERFIT_DECAY_LIMIT    = 10.0    # percentage points of return/win-rate decay before instability


def overfit_verdict(is_stats: SplitStats, oos_stats: SplitStats,
                    min_trades: int = OVERFIT_MIN_OOS_TRADES,
                    decay_limit: float = OVERFIT_DECAY_LIMIT) -> str:
    """Profitability and IS->OOS stability, reported separately.

    Profitability is OOS net P&L > 0. Stability is the IS->OOS decay test. A
    strategy-level positive verdict requires both, and an unprofitable OOS can never
    produce an unqualified positive verdict.
    """
    if oos_stats.total_trades < min_trades:
        return (f"INSUFFICIENT SAMPLE (OOS trades {oos_stats.total_trades} < {min_trades}); "
                "no performance verdict")
    ret_decay = is_stats.return_pct - oos_stats.return_pct
    wr_decay  = is_stats.win_rate   - oos_stats.win_rate
    unstable  = ret_decay > decay_limit or wr_decay > decay_limit
    profitable = oos_stats.net_pnl > 0
    if not profitable:
        if unstable:
            return "NOT PROFITABLE OOS; DETERIORATING IS->OOS (no strategy verdict)"
        return "NOT PROFITABLE OOS (no strategy verdict)"
    if unstable:
        return "PROFITABLE OOS BUT UNSTABLE: POSSIBLE OVERFIT"
    return "PROFITABLE OOS, STABLE IS->OOS (stability only, not validation)"


def _print_overfit_check(is_stats: SplitStats, oos_stats: SplitStats) -> None:
    """Print in-sample vs out-of-sample overfit check."""
    ret_decay = is_stats.return_pct - oos_stats.return_pct
    wr_decay  = is_stats.win_rate   - oos_stats.win_rate
    print(f"\n  ┌─ OVERFIT CHECK  (in-sample → out-of-sample)")
    print(f"  │  {'Metric':<22} {'In-Sample':>10}  {'Out-Sample':>10}  {'Decay':>10}")
    print(f"  │  {'─'*22} {'─'*10}  {'─'*10}  {'─'*10}")
    print(f"  │  {'Return':<22} {is_stats.return_pct:>+9.2f}%  "
          f"{oos_stats.return_pct:>+9.2f}%  {-ret_decay:>+9.2f}%")
    print(f"  │  {'Win rate':<22} {is_stats.win_rate:>9.1f}%  "
          f"{oos_stats.win_rate:>9.1f}%  {-wr_decay:>+9.1f}%")
    print(f"  │  {'Sharpe':<22} {is_stats.sharpe_ratio:>10.2f}  "
          f"{oos_stats.sharpe_ratio:>10.2f}  "
          f"{oos_stats.sharpe_ratio - is_stats.sharpe_ratio:>+10.2f}")
    print(f"  │  {'Max drawdown':<22} {is_stats.max_drawdown_pct:>9.2f}%  "
          f"{oos_stats.max_drawdown_pct:>9.2f}%")
    print(f"  └─ Verdict: {overfit_verdict(is_stats, oos_stats)}")


def print_pair_report(result: PairResult) -> None:
    """Print the full report for one pair."""
    _ccy = (result.in_sample.risk.get("ccy") if result.in_sample and result.in_sample.risk else None) or ""  # ledger account currency; empty if not established
    # Use the per-result threshold (set when the walk-forward ran) so that
    # multi-mode runs ("all") display the correct threshold for each mode
    # rather than the stale module-level CONFIDENCE_THRESHOLD constant.
    _threshold = result.confidence_threshold if result.confidence_threshold > 0 else CONFIDENCE_THRESHOLD
    _mode_label = result.strategy_mode.upper() if result.strategy_mode else STRATEGY_MODE.upper()

    print(f"\n{_SEP2}")
    print(f"  PRODUCTION SIGNAL BACKTEST — {result.pair}  [{result.data_source.upper()} DATA]"
          f"  [MODE: {_mode_label}]")
    print(f"{_SEP2}")
    print(f"  Calendar filter: {result.calendar_status} (checks skipped: {result.calendar_checks_skipped})")
    _ls = LOT_SPECS.get(result.pair)
    if _ls is not None:
        print(f"  Lot spec: {_ls.symbol}  contract {_ls.contract_size:g} units/lot  "
              f"min {_ls.min_lot:g}  step {_ls.lot_step:g}  max {_ls.max_lot:g} lots  "
              f"P&L ccy {_ls.quote_ccy}")
        print(f"  PROVISIONAL \u2014 USER-REPORTED MT5 VALUE; UNIT UNCONFIRMED. Research only, not broker-executable.")
        print(f"  Equity is treated as quote-currency ({_ls.quote_ccy}). Gaps can exceed stop risk. "
              f"Margin, leverage, margin-call and stop-out: UNAVAILABLE.")

    print(f"\n  DATA SUMMARY")
    print(f"  {'4H candles fetched':<30} {result.candles_4h:>8}")
    _n4 = result.candles_4h or 1
    print(f"  {'Training candles (before B1)':<30} {result.split_idx:>8}  "
          f"({result.split_idx / _n4 * 100:.0f}%)")
    print(f"  {'Validation candles (B1-B2)':<30} {result.oos_start_idx - result.split_idx:>8}")
    print(f"  {'OOS candles (B2 onward)':<30} {result.candles_4h - result.oos_start_idx:>8}")
    print(f"  {'Embargo decisions skipped':<30} {result.embargo_excluded:>8}")
    print(f"  {'Outside-interval skipped':<30} {result.outside_excluded:>8}")
    if result.sample_status:
        print(f"  {'Sample status':<30} {result.sample_status}")
    print(f"  {'ATR mean / min / max':<30} "
          f"{result.atr_mean:.2f} / {result.atr_min:.2f} / {result.atr_max:.2f}")
    print(f"  {'Signals generated (raw)':<30} {result.signals_raw:>8}")
    print(f"  {'Signals after ≥{:.0f}% filter'.format(_threshold):<30} "
          f"{result.signals_used:>8}  "
          f"({result.signals_used / result.signals_raw * 100:.1f}% pass rate)"
          if result.signals_raw > 0 else
          f"  {'Signals after filter':<30} {'0':>8}")
    _mc_total = sum(result.macro_counts.values())
    print(f"  {'Macro decisions':<30} {_mc_total:>8}  "
          f"{'reconciled' if _mc_total == result.signals_raw else 'MISMATCH vs ' + str(result.signals_raw)}")
    for _k in MACRO_BUCKETS:
        print(f"    {_k:<28} {result.macro_counts[_k]:>8}")

    print(f"\n{_SEP}")
    print(f"  STRATEGY PERFORMANCE")
    print(f"{_SEP}")
    _print_split(result.in_sample,  "Training (before B1)", _ccy)
    _print_split(result.validation, "Validation (B1 to B2)", _ccy)
    _print_split(result.out_sample, "Out-of-Sample (B2 onward) - HEADLINE", _ccy)

    print(f"\n{_SEP}")
    print(f"  RANDOM BASELINE (200 seeds, nearest-rank P95; Arm B primary, Arm A supplementary)")
    print(f"{_SEP}")
    _print_random_cells(result.random_cells)

    print(f"\n{_SEP}")
    print(f"  OVERFIT ANALYSIS")
    print(f"{_SEP}")
    _print_overfit_check(result.in_sample, result.out_sample)

    # Last 10 strategy trades (out-of-sample)
    oos_trades = result.out_sample.trades
    if oos_trades:
        print(f"\n{_SEP}")
        print(f"  LAST 10 OUT-OF-SAMPLE TRADES")
        print(f"{_SEP}")
        print(f"  {'#':<4} {'Dir':<5} {'Conf':>5} {'Entry':>8} {'Exit':>8} "
              f"{'Result':<12} {'Net P&L':>9}  {'BE':>3} {'TP1':>3}")
        print(f"  {'-'*4} {'-'*5} {'-'*5} {'-'*8} {'-'*8} "
              f"{'-'*12} {'-'*9}  {'-'*3} {'-'*3}")
        for i, t in enumerate(oos_trades[-10:], 1):
            ep   = f"{t.exit_price:.2f}" if t.exit_price else "—"
            be   = "✓" if t.be_activated else " "
            tp1  = "✓" if t.tp1_hit else " "
            sign = "+" if t.net_pnl >= 0 else ""
            print(
                f"  {i:<4} {t.direction:<5} {t.confidence:>4.0f}% "
                f"{t.entry_price:>8.2f} {ep:>8} "
                f"{t.result:<12} {sign}{t.net_pnl:>+8.2f}  {be:>3} {tp1:>3}"
            )

    print(f"\n{_SEP2}\n")


def print_trade_list(results: List[PairResult]) -> None:
    """One line per simulated strategy trade (IS and OOS), printed early so the
    API output cap does not cut it. Enabled with BT_TRADE_LIST=1.
    Fields: TRADE split pair direction entry_time result net_pnl atr_at_entry sl_dist"""
    print("TRADE_LIST_BEGIN split pair dir entry_time result net_pnl atr sl_dist", flush=True)
    for r in results:
        for split, stats in (("IS", r.in_sample), ("OOS", r.out_sample)):
            for t in stats.trades:
                print(
                    f"TRADE {split} {r.pair} {t.direction} {t.entry_time.isoformat()} "
                    f"{t.result} {t.net_pnl:.6f} {t.atr_at_entry:.5f} {abs(t.entry_price - t.sl_price):.5f}",
                    flush=True,
                )
    print("TRADE_LIST_END", flush=True)


def print_combined_summary(results: List[PairResult]) -> None:
    """Print a combined summary across all pairs."""
    if len(results) < 2:
        return

    print(f"\n{_SEP2}")
    print(f"  COMBINED SUMMARY — ALL PAIRS")
    print(f"{_SEP2}")

    for label, attr_is, attr_oos in [
        ("STRATEGY",       "in_sample",  "out_sample"),
    ]:
        print(f"\n  {label}")
        print(f"  {'Pair':<10} {'IS Return':>10}  {'OOS Return':>10}  "
              f"{'IS WR':>7}  {'OOS WR':>7}  {'IS PF':>7}  {'OOS PF':>7}")
        print(f"  {'─'*10} {'─'*10}  {'─'*10}  {'─'*7}  {'─'*7}  {'─'*7}  {'─'*7}")
        for r in results:
            is_s  = getattr(r, attr_is)
            oos_s = getattr(r, attr_oos)
            print(
                f"  {r.pair:<10} "
                f"{is_s.return_pct:>+9.2f}%  {oos_s.return_pct:>+9.2f}%  "
                f"{is_s.win_rate:>6.1f}%  {oos_s.win_rate:>6.1f}%  "
                f"{_pf_str(is_s.profit_factor):>7}  {_pf_str(oos_s.profit_factor):>7}"
            )

    # Overall verdict
    strat_oos_returns = [r.out_sample.return_pct for r in results]
    avg_strat = sum(strat_oos_returns) / len(strat_oos_returns)
    print(f"\n  {'─'*72}")
    print(f"  Avg OOS return — Strategy: {avg_strat:>+7.2f}%")
    # Task 63: the random baseline is per-cell (RANDOM BASELINE above); no pooled random verdict.
    if avg_strat <= 0:
        verdict = "❌ NOT PROFITABLE OUT-OF-SAMPLE — average strategy return is negative"
    else:
        verdict = "⚠️  POSITIVE OOS — see per-cell RANDOM BASELINE (Arm B primary) before any claim of edge"
    print(f"  VERDICT: {verdict}")
    print(f"{_SEP2}\n")


# ---------------------------------------------------------------------------
# MongoDB persistence
# ---------------------------------------------------------------------------

def _exit_bar_elapsed_h(t: Trade) -> Optional[float]:
    """Hours from exit bar open (exit_time) to scheduled close (exit_bar_close_utc)."""
    if t.exit_time is None or t.exit_bar_close_utc is None:
        return None
    o = t.exit_time if t.exit_time.tzinfo else t.exit_time.replace(tzinfo=timezone.utc)
    c = t.exit_bar_close_utc if t.exit_bar_close_utc.tzinfo else t.exit_bar_close_utc.replace(tzinfo=timezone.utc)
    return round((c - o).total_seconds() / 3600.0, 6)


def _exit_bar_flags(t: Trade) -> List[str]:
    """Flags for the exit H4 bar. Standard 4-hour bars carry no flag."""
    if t.exit_bar_tf != TF_4H:
        return []   # H1 (or unknown) exits never carry H4 duration flags
    h = _exit_bar_elapsed_h(t)
    if h is None:
        return []
    return [] if abs(h - 4.0) <= 1e-9 else ["h4_nonstandard_duration"]


def _trade_to_dict(t: Trade) -> Dict:
    return {
        "pair":           t.pair,
        "direction":      t.direction,
        "signal_source":  t.signal_source,
        "confidence":     round(t.confidence, 2),
        "entry_price":    t.entry_price,
        "entry_time":     t.entry_time.isoformat(),
        "exit_price":     t.exit_price,
        "exit_time":      t.exit_time.isoformat() if t.exit_time else None,
        "exit_bar_close_utc": t.exit_bar_close_utc.isoformat() if t.exit_bar_close_utc else None,
        "exit_bar_tf":    t.exit_bar_tf,
        "exit_bar_elapsed_h": _exit_bar_elapsed_h(t),
        "exit_bar_flags": _exit_bar_flags(t),
        "sl_price":       t.sl_price,
        "tp1_price":      t.tp1_price,
        "tp2_price":      t.tp2_price,
        "tp3_price":      t.tp3_price,
        "atr_at_entry":   round(t.atr_at_entry, 5),
        "result":         t.result,
        "gross_pnl":      round(t.gross_pnl, 6),
        "net_pnl":        round(t.net_pnl, 6),
        "be_activated":   t.be_activated,
        "tp1_hit":        t.tp1_hit,
        "tp2_hit":        t.tp2_hit,
        "tp3_hit":        t.tp3_hit,
        "max_adverse":    round(t.max_adverse, 6),
        "max_favourable": round(t.max_favourable, 6),
        # Additive accounting fields (reporting only)
        "sl_price_initial":      t.sl_price_initial,
        "initial_risk_per_unit": round(t.initial_risk_per_unit, 6),
        "partial_fills":         [dict(f) for f in t.partial_fills],
        "final_exit":            dict(t.final_exit) if t.final_exit else None,
        "r_net":                 round(t.r_net, 6) if t.r_net is not None else None,
        "profitable":            t.profitable,
        "accounting_check":      t.accounting_check,
        "exit_verification":     t.exit_verification,
    }


def _reporting_block(s: SplitStats, pair: str, accounting_mode: str) -> Dict[str, Any]:
    """Nested, currency-labelled reporting for one split (Stage 5). Reporting only: every value is
    read from the ledger or the risk summary; nothing is recomputed here. Names that duplicate a
    top-level split key point at that key instead of copying it. Values not held by SplitStats are
    None with a reason, never a guess."""
    spec = LOT_SPECS.get(pair)
    quote = spec.quote_ccy if spec is not None else None   # instrument quote currency (instrument property)
    ccy = (s.risk or {}).get("ccy", "") or None           # ledger monetary denomination; None = not established
    r = lambda v: round(v, 4) if isinstance(v, (int, float)) else None
    return {
        "account_currency":   ccy,
        "quote_currency":     quote,
        "trading_account_currency": "USD",
        "accounting_mode":    accounting_mode,
        "monetary_unit":     ccy,
        # Legacy XAUEUR: the *_usd fields elsewhere in this split hold native EUR, not USD.
        "legacy_usd_fields_hold_native_quote": accounting_mode != ACCOUNTING_USD_CORRECTED and quote not in (None, "USD"),
        "starting_balance":   r(s.start_balance),
        "ending_balance_equity": r(s.final_balance),
        "gross_realised_pnl": r(s.gross_pnl),
        "entry_costs":        r(s.entry_costs),
        "exit_costs":         r(s.exit_costs),
        "total_costs":        r(s.total_costs),
        "net_realised_pnl":   r(s.net_pnl),
        # Zero by construction: the portfolio ledger raises if a position is still open at the end.
        "ending_unrealised_pnl": 0.0,
        "max_drawdown":       r(s.max_drawdown_usd),
        # Structured reference: the per-month values are the split key monthly_pnl (not copied here).
        "monthly_pnl": {
            "currency": ccy,
            "attribution": "entry_month",
            "source_key": "monthly_pnl",
            "months": sorted(s.monthly_pnl.keys()),
            "sum": r(sum(s.monthly_pnl.values())),
        },
        "intended_monetary_risk": r((s.risk or {}).get("intended_risk")),
        "rounded_initial_stop_risk": r((s.risk or {}).get("price_risk")),
        "transaction_cost_risk": r((s.risk or {}).get("cost_risk")),
        "realised_gain_loss": r(s.net_pnl),
        # Sum of ledger booked R (booked_net / price_risk, costs excluded), None if any trade lacks it.
        "booked_portfolio_r": round(s.booked_r_total, 6) if s.booked_r_total is not None else None,
        # Per-unit Trade R (net_rec / initial_risk_per_unit). Unsized: not sized portfolio P&L.
        "unsized_comparison_r": round(s.r_net_total, 6),
        "unsized_comparison_reason": "sum of per-unit Trade R; not sized ledger P&L",
    }


def _split_to_dict(s: SplitStats, pair: str = "XAUUSD", accounting_mode: str = ACCOUNTING_LEGACY) -> Dict:
    pf = s.profit_factor if s.profit_factor != float("inf") else None
    return {
        "label":            s.label,
        "total_trades":     s.total_trades,
        "has_trades":       s.total_trades > 0,
        "wins":             s.wins,
        "losses":           s.losses,
        "timeouts":         s.timeouts,
        "be_exits":         s.be_exits,
        "win_rate":         round(s.win_rate, 4) if s.total_trades else None,
        "gross_pnl":        round(s.gross_pnl, 4),
        "net_pnl":          round(s.net_pnl, 4),
        "total_costs":      round(s.total_costs, 4),
        "profit_factor":    round(pf, 4) if pf is not None else None,
        "sharpe_ratio":     round(s.sharpe_ratio, 4) if s.total_trades else None,
        "max_drawdown_pct": round(s.max_drawdown_pct, 4),
        "max_drawdown_usd": round(s.max_drawdown_usd, 4),
        "start_balance":    round(s.start_balance, 4),
        "final_balance":    round(s.final_balance, 4),
        "return_pct":       round(s.return_pct, 4),
        "accepted_trades":  s.accepted_trades,
        "rejected_trades":  s.rejected_trades,
        "rejections":       dict(s.rejections),
        "caps_enabled":     s.caps_enabled,
        "risk":             {k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.risk.items()},
        "be_activations":   s.be_activations,
        "partial_closes":   s.partial_closes,
        "monthly_pnl":      {k: round(v, 4) for k, v in s.monthly_pnl.items()},
        # Additive R / accounting summary (reporting only)
        "profitable_trades":          s.profitable_trades,
        "r_net_total":                round(s.r_net_total, 6),
        "r_net_avg":                  round(s.r_net_avg, 6) if s.total_trades else None,
        "accounting_failures":        s.accounting_failures,
        "exit_verification_failures": s.exit_verification_failures,
        "reporting":                  _reporting_block(s, pair, accounting_mode),
    }


def build_result_document(results: List[PairResult]) -> Dict[str, Any]:
    """Build the result document shared by the MongoDB and JSON outputs."""
    pairs_docs = []
    for r in results:
        all_strat_trades = r.in_sample.trades + r.out_sample.trades

        pairs_docs.append({
            "pair":         r.pair,
            "data_source":  r.data_source,
            "candles_4h":   r.candles_4h,
            "split_idx":    r.split_idx,
            "oos_start_idx": r.oos_start_idx,
            "sample_status": r.sample_status,
            "embargo_excluded": r.embargo_excluded,
            "outside_excluded": r.outside_excluded,
            "validation":   _split_to_dict(r.validation, r.pair, r.accounting_mode),
            "atr_mean":     round(r.atr_mean, 4),
            "atr_min":      round(r.atr_min, 4),
            "atr_max":      round(r.atr_max, 4),
            "signals_raw":  r.signals_raw,
            "signals_used": r.signals_used,
            "macro_reporting": {
                "counts":      dict(r.macro_counts),
                "total":       sum(r.macro_counts.values()),
                "signals_raw": r.signals_raw,
                "reconciles":  sum(r.macro_counts.values()) == r.signals_raw,
                "status":      "; ".join(f"{k} {r.macro_counts[k]}" for k in MACRO_BUCKETS),
            },
            "calendar_mode": r.calendar_mode,
            "calendar_status": r.calendar_status,
            "calendar_checks_skipped": r.calendar_checks_skipped,
            "in_sample":    _split_to_dict(r.in_sample, r.pair, r.accounting_mode),
            "out_sample":   _split_to_dict(r.out_sample, r.pair, r.accounting_mode),
            "random_cells": r.random_cells,
            "split_policy": r.split_policy,
            "index_split_idx": r.index_split_idx,
            "effective_config": r.effective_config,
            "strategy_trades": [_trade_to_dict(t) for t in all_strat_trades],
            # Additive H4 reporting (pair level). h4_rejected_bar_count is null when the primary is not 4h.
            # Invalid H4 exit bars raise instead of being counted, so a completed run has no rejected exits.
            "h4_nonstandard_bar_count": sum(1 for t in all_strat_trades if _exit_bar_flags(t)),
            "h4_nonstandard_bars": [
                {"exit_time": t.exit_time.isoformat(),
                 "exit_bar_close_utc": t.exit_bar_close_utc.isoformat(),
                 "elapsed_h": _exit_bar_elapsed_h(t)}
                for t in all_strat_trades if _exit_bar_flags(t) and t.exit_time and t.exit_bar_close_utc
            ],
            "h4_rejected_bar_count": r.h4_rejected_bar_count,
        })
        if r.accounting_mode == ACCOUNTING_USD_CORRECTED:
            # Corrected results carry a compact reference to their verified audit run; legacy docs get no key.
            pairs_docs[-1]["audit"] = _audit_document_refs(r)

    document = {
        "timestamp":   datetime.now(timezone.utc).isoformat(),
        "script":      "backtest_production_signal.py",
        "version":     "1.0.0",
        "config": {
            "confidence_threshold": CONFIDENCE_THRESHOLD,
            "warmup_candles":       WARMUP_CANDLES,
            "rolling_window_4h":    ROLLING_WINDOW_4H,
            "timeout_candles":      TIMEOUT_CANDLES,
            "be_activation_r":      BE_ACTIVATION_R,
            "account_balance":      ACCOUNT_BALANCE,
            "risk_per_trade_pct":   RISK_PER_TRADE_PCT,
            "in_sample_ratio":      IN_SAMPLE_RATIO,
            "fetch_outputsize":     FETCH_OUTPUTSIZE,
            # Additive: effective stop management and exit settings (reporting only)
            "trail_atr_mult":       TRAIL_ATR_MULT,
            "partial_sizes":        dict(PARTIAL_SIZES),
            "exit_multipliers":     {p: {k: PAIRS[p][k] for k in ("atr_sl", "atr_tp1", "atr_tp2", "atr_tp3")}
                                     for p in PAIRS},
            "r_accounting_version": R_ACCOUNTING_VERSION,
            "profitability_definition": "final net P&L > 0 after costs, counted once",
        },
        "pairs": pairs_docs,
    }
    return document


def _memo_document(results: List[PairResult]) -> Callable[[], Dict[str, Any]]:
    """Return a getter that builds the result document once and replays its outcome."""
    cache: Dict[str, Any] = {}

    def get() -> Dict[str, Any]:
        if "error" in cache:
            raise cache["error"]
        if "doc" not in cache:
            try:
                cache["doc"] = build_result_document(results)
            except Exception as exc:
                cache["error"] = exc
                raise
        return cache["doc"]

    return get


def _json_safe(obj: Any) -> Any:
    """Convert supported types explicitly; NaN/inf are left for json.dumps(allow_nan=False) to reject."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        return float(obj)
    if obj is pd.NaT:
        raise ValueError("NaT timestamp cannot be serialized to result JSON")
    if isinstance(obj, (datetime, pd.Timestamp)):
        return obj.isoformat()
    if isinstance(obj, PurePath):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    raise TypeError(f"unsupported type for result JSON: {type(obj).__name__}")


def _write_result_json(path: str, document: Dict[str, Any]) -> None:
    """Serialize strictly, then write atomically via a temporary file and rename."""
    payload = json.dumps(_json_safe(document), allow_nan=False, indent=2, ensure_ascii=False)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_results_to_mongodb(results: List[PairResult], get_document: Optional[Callable[[], Dict[str, Any]]] = None) -> Optional[str]:
    """Persist all backtest results to MongoDB."""
    if not _PYMONGO_AVAILABLE:
        print("  ⚠  pymongo not installed — skipping MongoDB save.", flush=True)
        return None

    mongo_url = os.environ.get("MONGO_URL", "").strip()
    if not mongo_url:
        print("  ⚠  MONGO_URL not set — skipping MongoDB save.", flush=True)
        return None

    try:
        client = MongoClient(mongo_url, serverSelectionTimeoutMS=5_000)
        db     = client[os.environ.get("DB_NAME", "gold_signals_v4")]
        col    = db["backtest_production_signal"]

        document = get_document() if get_document is not None else build_result_document(results)

        res    = col.insert_one(document)
        doc_id = str(res.inserted_id)
        client.close()
        print(f"  ✓ Results saved to MongoDB  (id={doc_id})", flush=True)
        return doc_id

    except Exception as exc:
        print(f"  ✗ MongoDB save failed: {exc}", flush=True)
        return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def _run_single_mode(
    mode: str,
    pairs_tfs: Dict[str, Dict[str, Optional[pd.DataFrame]]],
    system: "HybridPortfolioSystemV3",
    corr_dfs: Dict[str, Optional[pd.DataFrame]],
) -> List[PairResult]:
    """
    Run the walk-forward backtest for all pairs under a single strategy mode.

    Parameters
    ----------
    mode       : Strategy mode string (e.g. "mean_reversion").
    pairs_tfs  : Dict mapping pair name → timeframe DataFrames.
    system     : Shared HybridPortfolioSystemV3 instance.
    corr_dfs   : Pre-fetched correlation asset DataFrames.

    Returns a list of PairResult objects (one per pair).
    """
    threshold = _confidence_threshold_for_mode(mode)
    results: List[PairResult] = []

    for pair, tfs in pairs_tfs.items():
        cfg = PAIRS[pair]
        df_4h = tfs.get(TF_4H)
        if df_4h is None or len(df_4h) < WARMUP_CANDLES + TIMEOUT_CANDLES + 10:
            print(f"  ✗ Insufficient 4H data for {pair} — skipping.", flush=True)
            continue

        print(
            f"\n  [{mode.upper()}] Walking forward {pair} "
            f"(threshold={threshold:.0f}%) …",
            flush=True,
        )
        result = await _run_walkforward(
            pair=pair,
            accounting=accounting_from_env(os.environ, pair=pair),
            cfg=cfg,
            tfs=tfs,
            system=system,
            corr_dfs=corr_dfs,
            strategy_mode=mode,
            confidence_threshold=threshold,
        )
        results.append(result)

    return results


def _print_mode_comparison(
    mode_results: Dict[str, List[PairResult]],
) -> None:
    """
    Print a side-by-side comparison of all strategy modes.

    Shows OOS win rate, OOS return, and OOS profit factor for each mode
    and each pair, then declares the best-performing mode.
    """
    print(f"\n{_SEP2}")
    print("  STRATEGY MODE COMPARISON — OUT-OF-SAMPLE")
    print(_SEP2)

    modes = list(mode_results.keys())
    pairs = list({r.pair for results in mode_results.values() for r in results})

    # Header
    header = f"  {'Pair':<10} {'Mode':<18} {'OOS WR':>8}  {'OOS Ret':>9}  {'OOS PF':>8}  {'Trades':>7}"
    print(header)
    print(f"  {'─'*10} {'─'*18} {'─'*8}  {'─'*9}  {'─'*8}  {'─'*7}")

    best_mode_by_return: Dict[str, Tuple[str, float]] = {}  # pair → (mode, return)

    for pair in pairs:
        for mode in modes:
            pair_results = [r for r in mode_results.get(mode, []) if r.pair == pair]
            if not pair_results:
                print(f"  {pair:<10} {mode:<18} {'N/A':>8}  {'N/A':>9}  {'N/A':>8}  {'N/A':>7}")
                continue
            oos = pair_results[0].out_sample
            pf_str = _pf_str(oos.profit_factor)
            sign   = "+" if oos.return_pct >= 0 else ""
            print(
                f"  {pair:<10} {mode:<18} {oos.win_rate:>7.1f}%  "
                f"{sign}{oos.return_pct:>+8.2f}%  {pf_str:>8}  {oos.total_trades:>7}"
            )
            # Track best mode per pair
            if pair not in best_mode_by_return or oos.return_pct > best_mode_by_return[pair][1]:
                best_mode_by_return[pair] = (mode, oos.return_pct)

    print(f"\n  {'─'*72}")
    print("  BEST MODE PER PAIR (by OOS return):")
    for pair, (best_mode, best_ret) in best_mode_by_return.items():
        sign = "+" if best_ret >= 0 else ""
        print(f"    {pair:<10}  {best_mode:<18}  {sign}{best_ret:>+.2f}%")

    # Overall best mode (average OOS return across all pairs)
    mode_avg_returns: Dict[str, float] = {}
    for mode in modes:
        oos_returns = []
        for results in [mode_results.get(mode, [])]:
            for r in results:
                oos_returns.append(r.out_sample.return_pct)
        if oos_returns:
            mode_avg_returns[mode] = sum(oos_returns) / len(oos_returns)

    if mode_avg_returns:
        overall_best = max(mode_avg_returns, key=lambda m: mode_avg_returns[m])
        print(f"\n  OVERALL BEST MODE: {overall_best.upper()} "
              f"(avg OOS return: {mode_avg_returns[overall_best]:>+.2f}%)")
        print(f"\n  All mode averages:")
        for mode, avg in sorted(mode_avg_returns.items(), key=lambda x: -x[1]):
            sign = "+" if avg >= 0 else ""
            print(f"    {mode:<18}  {sign}{avg:>+.2f}%")

    print(f"{_SEP2}\n")


def _csv_input_manifest(pair: str) -> Dict:
    """SHA-256 and byte size of each input CSV (BT_CSV_DIR). Read-only; candles are never modified."""
    import hashlib
    csv_dir = os.environ.get("BT_CSV_DIR", "").strip()
    if not csv_dir:
        return {"source": "api", "csv_dir": None, "csv_inputs": {}}
    sym = pair.upper()
    inputs: Dict[str, Dict] = {}
    for tf_label in ("H1", "H4", "D1"):
        p = os.path.join(csv_dir, f"{sym}_{tf_label}.csv")
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            inputs[f"{sym}_{tf_label}"] = {"file": os.path.basename(p), "sha256": digest, "bytes": os.path.getsize(p)}
        else:
            inputs[f"{sym}_{tf_label}"] = {"file": os.path.basename(p), "missing": True}
    return {"source": "csv", "csv_dir": csv_dir, "csv_inputs": inputs}


def _load_csv_tfs(pair: str, csv_dir: str) -> Dict[str, Optional[pd.DataFrame]]:
    """CSV mode: H1, H4, D1 from BT_CSV_DIR. No weekly data exists in the CSVs (None)."""
    from csv_candle_loader import load_candle_csv
    from pathlib import Path as _Path
    sym = pair.upper()
    out: Dict[str, Optional[pd.DataFrame]] = {TF_1H: None, TF_4H: None, TF_DAILY: None, TF_WEEKLY: None}
    for tf_label, tf_key in (("H1", TF_1H), ("H4", TF_4H), ("D1", TF_DAILY)):
        df, info = load_candle_csv(_Path(csv_dir) / f"{sym}_{tf_label}.csv")
        print(f"  CSV {sym}_{tf_label}: rows={info['rows']} trimmed={info['trimmed_rows']}", flush=True)
        out[tf_key] = df
    return out


async def _main_async() -> None:
    api_key = (
        os.environ.get("TWELVEDATA_API_KEY", "")
        or os.environ.get("TWELVE_DATA_API_KEY", "")
    ).strip()

    # ── Determine which modes to run ─────────────────────────────────────────
    # Re-read the raw env var here so the log is unambiguous even if the
    # module-level STRATEGY_MODE was already normalised/defaulted above.
    _raw_mode_main = os.environ.get("STRATEGY_MODE", "")
    print(
        f"[main] STRATEGY_MODE env var: {_raw_mode_main!r}  →  resolved module value: {STRATEGY_MODE!r}",
        flush=True,
    )

    run_all = STRATEGY_MODE == "all"

    if run_all:
        run_modes: List[str] = ["mean_reversion", "price_action", "macro_filtered"]
    elif STRATEGY_MODE == "mean_reversion":
        run_modes = ["mean_reversion"]
    elif STRATEGY_MODE == "price_action":
        run_modes = ["price_action"]
    elif STRATEGY_MODE == "macro_filtered":
        run_modes = ["macro_filtered"]
    elif STRATEGY_MODE == "consensus":
        run_modes = ["consensus"]
    elif STRATEGY_MODE == "original":
        run_modes = ["original"]
    elif STRATEGY_MODE in ("trend_breakout", "ma_adx", "pullback", "tb_union", "tb_confirmed"):
        run_modes = [STRATEGY_MODE]
    else:
        # Should never reach here because the module-level guard already
        # defaulted unrecognised values to "mean_reversion", but be explicit.
        print(
            f"[main] ⚠  Unrecognised STRATEGY_MODE {STRATEGY_MODE!r} — "
            f"valid modes: {sorted(_VALID_STRATEGY_MODES - {'all'})}\n"
            f"  Falling back to 'mean_reversion'.",
            flush=True,
        )
        run_modes = ["mean_reversion"]

    active_threshold = _confidence_threshold_for_mode(run_modes[0]) if not run_all else 60.0

    print(_SEP2)
    print("  PRODUCTION SIGNAL BACKTEST — HybridPortfolioSystemV3 v3.2")
    print(f"  Pairs        : {', '.join(PAIRS)}")
    print(f"  Strategy mode: {STRATEGY_MODE.upper()}"
          + (f"  (running: {', '.join(run_modes)})" if run_all else f"  (running: {run_modes[0]})"))
    print(f"  Confidence   : ≥{active_threshold:.0f}%  |  Warmup: {WARMUP_CANDLES} candles")
    print(f"  Fetch size   : {FETCH_OUTPUTSIZE} candles/TF  |  Timeout: {TIMEOUT_CANDLES} candles")
    _c = PAIRS["XAUUSD"] if "XAUUSD" in PAIRS else next(iter(PAIRS.values()))
    print(f"  Exits (ATR)  : SL {_c['atr_sl']}  TP {_c['atr_tp1']}/{_c['atr_tp2']}/{_c['atr_tp3']}  "
          f"BE {BE_ACTIVATION_R}  |  one trade at a time: {ONE_AT_A_TIME}")
    print(f"  Overrides    : " + (", ".join(f"{k}={os.environ[k]}" for k in sorted(os.environ)
          if k.startswith("BT_") or k in ("HONEST_CONFIDENCE", "MIN_MTF_ALIGNMENT_PCT", "MIN_SMC_SCORE",
                                          "CONSENSUS_THRESHOLD")) or "none"))
    print(f"  Research cfg : {_mrrc.effective_dict(RESEARCH_CONFIG)}")
    print("  Split        : train before B1 2025-07-01, validation B1-B2, OOS from B2 2025-10-01 (UTC); 240h embargo")
    print(f"  Account      : ${ACCOUNT_BALANCE:,.0f}  |  Risk/trade: {RISK_PER_TRADE_PCT}%")
    print(_SEP2)

    if not _PRODUCTION_AVAILABLE:
        print("\n❌ Production engine not available — cannot run backtest.", flush=True)
        sys.exit(1)

    accounting_from_env(os.environ)  # validates BT_ACCOUNTING_MODE / BT_FX_AUDIT_DIR before any data load
    csv_dir = os.environ.get("BT_CSV_DIR", "").strip()
    if csv_dir:
        if os.environ.get("SPOT_NO_VOLUME_REWEIGHT", "").strip().lower() not in ("1", "true", "yes", "on"):
            print("\n❌ BT_CSV_DIR needs SPOT_NO_VOLUME_REWEIGHT=true: the CSVs have no volume.", flush=True)
            sys.exit(1)
        print(f"\n✓ BT_CSV_DIR set — loading candle CSVs from {csv_dir} (no API calls)\n", flush=True)
    elif api_key:
        print(f"\n✓ TWELVEDATA_API_KEY detected — fetching real market data\n", flush=True)
    else:
        print(
            "\n⚠  TWELVEDATA_API_KEY not set.\n"
            "   Set TWELVEDATA_API_KEY to fetch real data.\n"
            "   Without it, no candles can be fetched and the backtest cannot run.\n",
            flush=True,
        )
        sys.exit(1)

    # Initialise production system (one shared instance across all modes and pairs)
    print("Initialising HybridPortfolioSystemV3 …", flush=True)
    system = ResearchHybridPortfolioSystem(account_balance=ACCOUNT_BALANCE, calendar_mode=CALENDAR_MODE)

    # ── Fetch correlation assets once (shared across all pairs and modes) ────
    print(f"\n{'─'*72}", flush=True)
    corr_dfs = {} if csv_dir else fetch_correlation_assets(
        api_key=api_key,
        outputsize=FETCH_OUTPUTSIZE,
        rate_limit_sleep=1.2,
    )
    n_corr_fetched = sum(1 for v in corr_dfs.values() if v is not None)
    print(
        f"\n  Correlation engine status: "
        f"{n_corr_fetched}/{len(CORRELATION_ASSETS)} assets available"
        + (" — engine ENABLED ✅" if n_corr_fetched > 0 else " — engine DISABLED ⚠️"),
        flush=True,
    )

    # ── Fetch all timeframes for each pair once (reused across modes) ────────
    pairs_tfs: Dict[str, Dict[str, Optional[pd.DataFrame]]] = {}
    for pair, cfg in PAIRS.items():
        print(f"\n{'─'*72}")
        print(f"  Fetching data for {pair} ({cfg['symbol']}) …", flush=True)
        tfs = _load_csv_tfs(pair, csv_dir) if csv_dir else fetch_all_timeframes(
            symbol_td=cfg["symbol"],
            api_key=api_key,
            outputsize=FETCH_OUTPUTSIZE,
            rate_limit_sleep=1.2,
        )
        df_4h = tfs.get(TF_4H)
        if df_4h is None or len(df_4h) < WARMUP_CANDLES + TIMEOUT_CANDLES + 10:
            print(f"  ✗ Insufficient 4H data for {pair} — skipping.", flush=True)
            continue
        pairs_tfs[pair] = tfs

    if not pairs_tfs:
        print("\n❌ No pairs with sufficient data.", flush=True)
        sys.exit(1)

    # ── Run backtest(s) ──────────────────────────────────────────────────────
    mode_results: Dict[str, List[PairResult]] = {}

    for mode in run_modes:
        print(f"\n{'═'*72}")
        print(f"  RUNNING MODE: {mode.upper()}")
        print(f"{'═'*72}")
        results = await _run_single_mode(
            mode=mode,
            pairs_tfs=pairs_tfs,
            system=system,
            corr_dfs=corr_dfs,
        )
        mode_results[mode] = results

        if os.environ.get("BT_TRADE_LIST", "").strip().lower() in ("1", "true", "yes", "on"):
            print_trade_list(results)

        for result in results:
            print_pair_report(result)

        if len(results) >= 2:
            print_combined_summary(results)

    if not any(mode_results.values()):
        print("\n❌ No pairs completed successfully.", flush=True)
        sys.exit(1)

    # ── Multi-mode comparison (only when running "all") ──────────────────────
    if run_all and len(mode_results) > 1:
        _print_mode_comparison(mode_results)

    # ── MongoDB persistence ──────────────────────────────────────────────────
    # Save the results for the primary (or last) mode
    primary_results = mode_results.get(run_modes[-1], [])
    result_document = _memo_document(primary_results) if primary_results else None
    if primary_results:
        print("Saving results to MongoDB …", flush=True)
        doc_id = save_results_to_mongodb(primary_results, get_document=result_document)
        if doc_id:
            print(f"✓ MongoDB document ID: {doc_id}\n", flush=True)
        else:
            print("  (MongoDB save skipped or failed — results printed above)\n", flush=True)

    # ── Optional JSON output (only when BT_RESULT_JSON is set) ──────────────
    json_path = os.environ.get("BT_RESULT_JSON", "").strip()
    if json_path and result_document is not None:
        try:
            _write_result_json(json_path, result_document())
        except Exception as exc:
            print(f"✗ Result JSON write failed: {exc}", flush=True)
            sys.exit(1)
        print(f"✓ Result JSON written: {json_path}", flush=True)


def main() -> None:
    asyncio.run(_main_async())


if __name__ == "__main__":
    main()
