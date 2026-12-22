"""Drive the REAL _run_walkforward on synthetic XAUUSD frames spanning the registered interval.
Usage: drive2.py <H1|H4>. Config/policy come from env (BT_RESEARCH_CONFIG, BT_RESEARCH_WEEKEND_POLICY).
Prints one line: RESULT {...json...}."""
import asyncio, json, os, sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import numpy as np, pandas as pd
sys.path.insert(0, "/repos/gold-signals-production/backend")
import backtest_production_signal as bps
from ml_engine.hybrid_portfolio_system_v3 import HybridPortfolioSystemV3
from d1_session import d1_open_utc

SYD = ZoneInfo("Australia/Sydney")
UTC = timezone.utc
H4_SLOTS = [3, 7, 11, 15, 19, 23]  # backtest_validation.H4_STANDARD_OPEN_LOCAL_HOURS, sorted per day

def opens(tf, start_utc, end_utc):
    if tf == "D1":
        d = start_utc.date()
        out = []
        while True:
            o = d1_open_utc(d)
            if o >= end_utc:
                break
            out.append(o)
            d += timedelta(days=1)
        return out
    out = []
    if tf == "H1":
        cur = start_utc
        while cur < end_utc:
            out.append(cur)
            cur += timedelta(hours=1)
        return out
    # H4: Sydney-local standard opens, sorted in time
    d = start_utc.astimezone(SYD).date()
    while True:
        for h in H4_SLOTS:
            o = datetime(d.year, d.month, d.day, h, 0, tzinfo=SYD).astimezone(UTC)
            if o < start_utc:
                continue
            if o >= end_utc:
                return out
            out.append(o)
        d += timedelta(days=1)

def walk(ts, seed):
    rng = np.random.default_rng(seed)
    n = len(ts)
    # Mean-reverting oscillation (probe: amp 40, period 24 bars gives BUY/SELL extremes; random walk gave none).
    close = 3000.0 + 40.0 * np.sin(2 * np.pi * np.arange(n) / 24.0) + rng.normal(0, 0.8, n)
    open_ = np.r_[close[0], close[:-1]]
    hl = np.abs(rng.normal(0, 1.5, n)) + 0.8
    return pd.DataFrame({"datetime": ts, "open": open_,
                         "high": np.maximum(open_, close) + hl,
                         "low": np.minimum(open_, close) - hl,
                         "close": close, "volume": 1.0})

START = datetime(2023, 11, 1, tzinfo=UTC)   # covers D1 warm-up (55 closed dailies) before 2024-01-02
END = datetime(2026, 12, 1, tzinfo=UTC)     # registered INTERVAL_END_UTC (exclusive)

def make_frames(tf, seed):
    try:
        import filler_inject as fi
    except ImportError:
        from tests.walkforward_fixture import filler_inject as fi
    from ml_engine import research_weekend_policy as p
    base = walk(opens(tf, START, END), seed)
    if tf not in ("H1", "H4"):
        return base  # D1 unfiltered: policy covers H1/H4 only
    df = fi.inject(base, tf)
    cal_excluded = int((~p.calendar_mask(df, tf)).sum())  # decision input (calendar-only)
    _, res = p.filler_mask(df, tf)                          # diagnostic only, never used for exec
    if cal_excluded <= 0:
        raise SystemExit(f"PREFLIGHT FAIL: {tf} zero calendar exclusions")
    print(f"PREFLIGHT {tf} rows={len(df)} calendar_excluded={cal_excluded} diag_filler={res.filler_in_window} runs={res.qualifying_runs}", flush=True)
    return df

def main():
    which = sys.argv[1]
    if which == "H1":
        os.environ["BT_PRIMARY_TF"] = "1h"  # BPS L2357-2362: H1 primary needs this switch
    else:
        os.environ.pop("BT_PRIMARY_TF", None)
    tfs = {bps.TF_4H: make_frames("H4", 11), bps.TF_1H: make_frames("H1", 12),
           bps.TF_DAILY: make_frames("D1", 13), bps.TF_WEEKLY: None}
    system = HybridPortfolioSystemV3(account_balance=10000.0)
    mode = "mean_reversion"  # production research mode; trend gate runs only in this mode (BPS L2653)
    pr = asyncio.run(bps._run_walkforward(pair="XAUUSD", accounting=bps.accounting_from_env(os.environ, pair="XAUUSD"),
                                          cfg=bps.PAIRS["XAUUSD"], tfs=tfs, system=system, corr_dfs=None,
                                          strategy_mode=mode, confidence_threshold=bps._confidence_threshold_for_mode(mode)))
    out = {"config": os.environ.get("BT_RESEARCH_CONFIG", "baseline"),
           "policy": os.environ.get("BT_RESEARCH_WEEKEND_POLICY", ""), "tf": which, "strategy_mode": pr.strategy_mode,
           "data_source": pr.data_source, "candles_4h": pr.candles_4h,
           "split_idx": pr.split_idx, "oos_start_idx": pr.oos_start_idx,
           "signals_raw": pr.signals_raw, "signals_used": pr.signals_used,
           "is_trades": pr.in_sample.total_trades, "val_trades": pr.validation.total_trades,
           "oos_trades": pr.out_sample.total_trades,
           "purge_breakdown": pr.purge_breakdown}
    # Research instrumentation (6C final): random-baseline cell counts, no streams.
    rc = {}
    for k, cell in (pr.random_cells or {}).items():
        rc[k] = {kk: vv for kk, vv in cell.items() if kk != "streams"}
    out["random_cells"] = rc
    print("RESULT " + json.dumps(out, default=str))

if __name__ == "__main__":
    main()
