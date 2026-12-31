"""Inject deterministic stale weekend filler into synthetic frames (6C fixture).
Flat bars (open=high=low=close) on scheduled grid slots inside the E3 window, forming
runs of >= MIN_RUN (H1 6, H4 2) consecutive grid slots. Preflight asserts exclusions > 0."""
import sys
sys.path.insert(0, "/repos/gold-signals-production/backend")
import numpy as np, pandas as pd
from ml_engine import research_weekend_policy as p

def inject(df, tf, runs_per_weekend=1):
    d = df.copy()
    grid = p.scheduled_grid(pd.Timestamp(d["datetime"].min()), pd.Timestamp(d["datetime"].max()), tf)
    step = p.STEP[tf]
    idx_of = {pd.Timestamp(t): i for i, t in enumerate(pd.to_datetime(d["datetime"], utc=True))}
    # weekend start candidates: Friday grid slots inside the window
    fri = [g for g in grid if g.weekday() in (4, 5, 6) and p.in_window(g)]
    for k, start in enumerate(fri):
        if k % 2:  # every other Friday, to keep runs distinct
            continue
        need = p.MIN_RUN[tf]
        run = [start + step * j for j in range(need)]
        for t in run:
            i = idx_of.get(t)
            if i is None or not p.in_window(t):
                continue
            c = float(d.at[i, "close"])
            d.at[i, "open"] = c; d.at[i, "high"] = c; d.at[i, "low"] = c
    return d

if __name__ == "__main__":
    print("module ok")
