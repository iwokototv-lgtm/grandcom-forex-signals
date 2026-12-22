"""Task 6 instrument selector in backtest_production_signal (synthetic).

Each case imports the module in a fresh subprocess so BT_INSTRUMENT is read at import time, exactly as
a research child process would. Unset BT_INSTRUMENT must reproduce the production selection (both pairs).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
PROBE = (
    "import backtest_production_signal as b\n"
    "print('PAIRS=' + ','.join(b.PAIRS))\n"
    "print('INSTRUMENTS=' + ','.join(b.INSTRUMENTS))\n"
    "print('LOT=' + ','.join(sorted(b.LOT_SPECS)))\n"
)


def _run(value):
    env = {k: v for k, v in os.environ.items() if k not in ("BT_INSTRUMENT", "BT_RESEARCH_CONFIG", "BT_ATR_TP3")}
    if value is not None:
        env["BT_INSTRUMENT"] = value
    return subprocess.run([sys.executable, "-c", PROBE], cwd=str(BACKEND), env=env,
                          capture_output=True, text=True, timeout=300)


def _fields(proc):
    out = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


@pytest.mark.parametrize("value, want", [
    (None, "XAUUSD,XAUEUR"),          # default: production behaviour unchanged
    ("XAUUSD", "XAUUSD"),
    ("XAUEUR", "XAUEUR"),
    ("XAUEUR,XAUUSD", "XAUUSD,XAUEUR"),
])
def test_selection_isolates_pairs(value, want):
    proc = _run(value)
    assert proc.returncode == 0, proc.stderr[-2000:]
    f = _fields(proc)
    assert f["PAIRS"] == want
    assert f["INSTRUMENTS"] == want


def test_xauusd_only_does_not_touch_xaueur_config():
    proc = _run("XAUUSD")
    assert proc.returncode == 0, proc.stderr[-2000:]
    # LOT_SPECS is the accounting table and is not filtered; the selection only filters the run loop.
    assert "XAUEUR" in _fields(proc)["LOT"]
    assert _fields(proc)["PAIRS"] == "XAUUSD"


@pytest.mark.parametrize("value", ["", "   ", "XAUUSD,,XAUEUR", "XAUXX", "EURUSD", "XAUUSD,XAUUSD"])
def test_invalid_selection_fails_at_import(value):
    proc = _run(value)
    assert proc.returncode != 0
    assert "ValueError" in proc.stderr
