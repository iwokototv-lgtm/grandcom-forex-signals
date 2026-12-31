"""Focused tests for the MongoDB singleton guard in ml_engine/data_collector.py.

Each import-time case runs in a fresh subprocess with a controlled environment,
because the module creates its singletons at import time.
No MongoDB connection is made: the configured and unset cases replace
motor.motor_asyncio.AsyncIOMotorClient with a recorder that never connects.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

# Import the module, optionally with a recording fake motor, then print one JSON line.
_FAKE_MOTOR_PRELUDE = r'''
import types, sys
_calls = []
class _FakeCollection:
    def __init__(self, name):
        self.name = name
class _FakeDb:
    def __init__(self, name):
        self.name = name
    def __getitem__(self, key):
        return _FakeCollection(key)
class _FakeClient:
    def __init__(self, *args, **kwargs):
        _calls.append({"args": list(args), "kwargs": dict(kwargs)})
    def __getitem__(self, key):
        return _FakeDb(key)
_mod = types.ModuleType("motor.motor_asyncio")
_mod.AsyncIOMotorClient = _FakeClient
_pkg = types.ModuleType("motor")
_pkg.motor_asyncio = _mod
sys.modules["motor"] = _pkg
sys.modules["motor.motor_asyncio"] = _mod
'''

_REPORT = r'''
import json
import ml_engine.data_collector as dc
out = {
    "historical_is_none": dc.historical_collector is None,
    "signal_is_none": dc.signal_tracker is None,
    "mongo_url": dc.MONGO_URL,
    "db_name": dc.DB_NAME,
}
if dc.historical_collector is not None:
    out["historical_collection"] = dc.historical_collector.collection.name
    out["historical_db"] = dc.historical_collector.db.name
if dc.signal_tracker is not None:
    out["signal_collection"] = dc.signal_tracker.collection.name
    out["signal_db"] = dc.signal_tracker.db.name
try:
    out["fake_calls"] = _calls
except NameError:
    out["fake_calls"] = None
print("RESULT " + json.dumps(out))
'''


def _run(env_overrides, fake_motor):
    env = {k: v for k, v in os.environ.items() if k not in ("MONGO_URL", "DB_NAME")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(env_overrides)
    code = (_FAKE_MOTOR_PRELUDE if fake_motor else "") + "\nimport ml_engine.data_collector\n" + _REPORT
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"import failed:\n{proc.stderr[-3000:]}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
    assert lines, proc.stdout[-2000:]
    return json.loads(lines[-1][len("RESULT "):])


def test_empty_mongo_url_import_succeeds_with_none_singletons():
    # Real motor: AsyncIOMotorClient("") would raise, so the guard must skip it.
    out = _run({"MONGO_URL": ""}, fake_motor=False)
    assert out["mongo_url"] == ""
    assert out["historical_is_none"] is True
    assert out["signal_is_none"] is True


def test_empty_mongo_url_constructs_no_client():
    out = _run({"MONGO_URL": ""}, fake_motor=True)
    assert out["historical_is_none"] is True
    assert out["signal_is_none"] is True
    assert out["fake_calls"] == []


def test_whitespace_mongo_url_import_succeeds_with_none_singletons():
    out = _run({"MONGO_URL": "   \t "}, fake_motor=True)
    assert out["historical_is_none"] is True
    assert out["signal_is_none"] is True
    assert out["fake_calls"] == []


def test_configured_mongo_url_instantiates_both_singletons():
    url = "mongodb://127.0.0.1:27017"
    out = _run({"MONGO_URL": url, "DB_NAME": "guard_test_db"}, fake_motor=True)
    assert out["historical_is_none"] is False
    assert out["signal_is_none"] is False
    assert out["historical_collection"] == "historical_prices"
    assert out["signal_collection"] == "signal_results"
    assert out["historical_db"] == "guard_test_db"
    assert out["signal_db"] == "guard_test_db"
    # Each collector class builds one client with the configured URL.
    assert len(out["fake_calls"]) == 2
    for call in out["fake_calls"]:
        assert call["args"] == [url]


def test_unset_mongo_url_uses_localhost_default():
    out = _run({}, fake_motor=True)
    assert out["mongo_url"] == "mongodb://localhost:27017"
    assert out["db_name"] == "test_database"
    assert out["historical_is_none"] is False
    assert out["signal_is_none"] is False
    assert [c["args"] for c in out["fake_calls"]] == [["mongodb://localhost:27017"]] * 2


def test_guard_source_lines_present():
    # Structural check: the guard lines exist and the class names are unchanged.
    src = (BACKEND / "ml_engine" / "data_collector.py").read_text()
    assert "historical_collector = HistoricalDataCollector() if MONGO_URL.strip() else None" in src
    assert "signal_tracker = SignalResultTracker() if MONGO_URL.strip() else None" in src
    assert "class HistoricalDataCollector" in src
    assert "class SignalResultTracker" in src
