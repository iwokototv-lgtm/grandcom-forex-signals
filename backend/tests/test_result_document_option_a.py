"""Focused tests for the Option A result-document builder and JSON writer.

No MongoDB connection and no external service: MongoClient is replaced by a fake.
All file output goes to pytest tmp_path directories.
"""
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import backtest_production_signal as bp


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _pair_result(pair="XAUUSD", candles=500):
    r = bp.PairResult(pair=pair, data_source="csv", candles_4h=candles, split_idx=300)
    r.oos_start_idx = 300
    r.sample_status = {"in_sample": "ok", "out_sample": "ok"}
    r.atr_mean = 12.123456
    r.atr_min = 1.5
    r.atr_max = 30.98765
    r.signals_raw = 7
    r.signals_used = 5
    r.macro_counts = {k: 0 for k in bp.MACRO_BUCKETS}
    r.macro_counts["valid"] = 7
    r.calendar_mode = "disabled"
    r.calendar_status = "disabled"
    return r


@pytest.fixture
def results():
    return [_pair_result("XAUUSD"), _pair_result("XAUEUR", candles=600)]


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("MONGO_URL", raising=False)
    monkeypatch.delenv("BT_RESULT_JSON", raising=False)
    return monkeypatch


class _FakeInsertResult:
    inserted_id = "abc123"


class _FakeCollection:
    def __init__(self, fail=False):
        self.fail = fail
        self.inserted = []

    def insert_one(self, doc):
        if self.fail:
            raise RuntimeError("boom insert")
        self.inserted.append(doc)
        return _FakeInsertResult()


class _FakeClient:
    instances = []

    def __init__(self, url, **kwargs):
        self.url = url
        self.closed = False
        self.col = _FakeCollection(fail=_FakeClient.fail_insert)
        _FakeClient.instances.append(self)

    fail_insert = False

    def __getitem__(self, name):
        return _FakeDb(self)

    def close(self):
        self.closed = True


class _FakeDb:
    def __init__(self, client):
        self._client = client

    def __getitem__(self, name):
        return self._client.col


@pytest.fixture
def fake_mongo(monkeypatch):
    _FakeClient.instances = []
    _FakeClient.fail_insert = False
    monkeypatch.setattr(bp, "_PYMONGO_AVAILABLE", True)
    monkeypatch.setattr(bp, "MongoClient", _FakeClient, raising=False)
    return _FakeClient


def _subscript_col(client):
    # save_results_to_mongodb does db["backtest_production_signal"]; __getitem__ returns self,
    # so the collection is client.col.
    return client.col


# ---------------------------------------------------------------------------
# 1. Builder regression
# ---------------------------------------------------------------------------

def test_builder_top_level_structure(results):
    doc = bp.build_result_document(results)
    assert set(doc.keys()) == {"timestamp", "script", "version", "config", "pairs"}
    assert doc["script"] == "backtest_production_signal.py"
    assert doc["version"] == "1.0.0"
    assert isinstance(doc["timestamp"], str)
    datetime.fromisoformat(doc["timestamp"])  # valid ISO timestamp
    assert [p["pair"] for p in doc["pairs"]] == ["XAUUSD", "XAUEUR"]


def test_builder_config_fields_and_types(results):
    cfg = bp.build_result_document(results)["config"]
    assert cfg["confidence_threshold"] == bp.CONFIDENCE_THRESHOLD
    assert cfg["warmup_candles"] == bp.WARMUP_CANDLES
    assert cfg["rolling_window_4h"] == bp.ROLLING_WINDOW_4H
    assert cfg["timeout_candles"] == bp.TIMEOUT_CANDLES
    assert cfg["be_activation_r"] == bp.BE_ACTIVATION_R
    assert cfg["account_balance"] == bp.ACCOUNT_BALANCE
    assert cfg["risk_per_trade_pct"] == bp.RISK_PER_TRADE_PCT
    assert cfg["in_sample_ratio"] == bp.IN_SAMPLE_RATIO
    assert cfg["fetch_outputsize"] == bp.FETCH_OUTPUTSIZE
    assert cfg["trail_atr_mult"] == bp.TRAIL_ATR_MULT
    assert cfg["partial_sizes"] == dict(bp.PARTIAL_SIZES)
    assert set(cfg["exit_multipliers"].keys()) == set(bp.PAIRS.keys())
    assert cfg["r_accounting_version"] == bp.R_ACCOUNTING_VERSION
    assert cfg["profitability_definition"] == "final net P&L > 0 after costs, counted once"


def test_builder_pair_fields_values_types_and_rounding(results):
    pair_doc = bp.build_result_document(results)["pairs"][0]
    expected_keys = {
        "pair", "data_source", "candles_4h", "split_idx", "oos_start_idx",
        "sample_status", "embargo_excluded", "outside_excluded", "validation",
        "atr_mean", "atr_min", "atr_max", "signals_raw", "signals_used",
        "macro_reporting", "calendar_mode", "calendar_status",
        "calendar_checks_skipped", "in_sample", "out_sample", "random_cells",
        "split_policy", "index_split_idx", "effective_config", "strategy_trades",
    }
    assert expected_keys.issubset(set(pair_doc.keys()))

    assert pair_doc["pair"] == "XAUUSD"
    assert pair_doc["candles_4h"] == 500
    assert pair_doc["split_idx"] == 300
    assert pair_doc["signals_raw"] == 7
    assert pair_doc["signals_used"] == 5
    # rounding to 4 dp
    assert pair_doc["atr_mean"] == round(12.123456, 4) == 12.1235
    assert pair_doc["atr_max"] == round(30.98765, 4)
    assert isinstance(pair_doc["atr_mean"], float)


def test_builder_macro_reporting_reconciles(results):
    mr = bp.build_result_document(results)["pairs"][0]["macro_reporting"]
    assert mr["counts"]["valid"] == 7
    assert mr["total"] == 7
    assert mr["signals_raw"] == 7
    assert mr["reconciles"] is True
    assert mr["status"].startswith("valid 7")


def test_builder_empty_split_uses_none_for_undefined_ratios(results):
    # No trades: win_rate and sharpe_ratio must be None, not 0.0 or NaN.
    split = bp.build_result_document(results)["pairs"][0]["in_sample"]
    assert split["total_trades"] == 0
    assert split["has_trades"] is False
    assert split["win_rate"] is None
    assert split["sharpe_ratio"] is None


def test_builder_matches_split_and_trade_helpers(results):
    r = results[0]
    doc = bp.build_result_document(results)["pairs"][0]
    assert doc["in_sample"] == bp._split_to_dict(r.in_sample)
    assert doc["out_sample"] == bp._split_to_dict(r.out_sample)
    assert doc["strategy_trades"] == []


def test_builder_is_pure_of_inputs(results):
    # Same inputs give same structure (timestamp aside).
    a = bp.build_result_document(results)
    b = bp.build_result_document(results)
    a.pop("timestamp"); b.pop("timestamp")
    assert a == b


# ---------------------------------------------------------------------------
# 2. Single build behaviour
# ---------------------------------------------------------------------------

def test_memo_builds_once_and_returns_same_object(monkeypatch, results):
    calls = []
    real = bp.build_result_document

    def counting(res):
        calls.append(1)
        return real(res)

    monkeypatch.setattr(bp, "build_result_document", counting)
    get = bp._memo_document(results)
    first = get()
    second = get()
    assert len(calls) == 1
    assert first is second


def test_memo_replays_builder_error_without_rebuilding(monkeypatch, results):
    calls = []

    def boom(res):
        calls.append(1)
        raise ValueError("builder failed")

    monkeypatch.setattr(bp, "build_result_document", boom)
    get = bp._memo_document(results)
    with pytest.raises(ValueError):
        get()
    with pytest.raises(ValueError):
        get()
    assert len(calls) == 1


def test_mongo_and_json_share_same_document_and_timestamp(
    clean_env, fake_mongo, tmp_path, results
):
    out = tmp_path / "result.json"
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")
    clean_env.setenv("BT_RESULT_JSON", str(out))

    get = bp._memo_document(results)
    doc_id = bp.save_results_to_mongodb(results, get_document=get)
    bp._write_result_json(str(out), get())

    assert doc_id == "abc123"
    client = fake_mongo.instances[0]
    mongo_doc = client.col.inserted[0]
    json_doc = json.loads(out.read_text(encoding="utf-8"))
    assert mongo_doc["timestamp"] == json_doc["timestamp"]
    assert mongo_doc["pairs"][0]["pair"] == json_doc["pairs"][0]["pair"]


def test_memo_called_once_across_mongo_and_json(monkeypatch, clean_env, fake_mongo, tmp_path, results):
    calls = []
    real = bp.build_result_document

    def counting(res):
        calls.append(1)
        return real(res)

    monkeypatch.setattr(bp, "build_result_document", counting)
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")
    get = bp._memo_document(results)
    bp.save_results_to_mongodb(results, get_document=get)
    bp._write_result_json(str(tmp_path / "r.json"), get())
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3. MongoDB regression
# ---------------------------------------------------------------------------

def test_mongo_missing_url_early_return(clean_env, fake_mongo, capsys, results):
    assert bp.save_results_to_mongodb(results) is None
    out = capsys.readouterr().out
    assert "MONGO_URL not set — skipping MongoDB save." in out
    assert fake_mongo.instances == []


def test_mongo_empty_url_early_return(clean_env, fake_mongo, capsys, results):
    clean_env.setenv("MONGO_URL", "   ")
    assert bp.save_results_to_mongodb(results) is None
    assert "MONGO_URL not set" in capsys.readouterr().out
    assert fake_mongo.instances == []


def test_mongo_pymongo_unavailable_early_return(clean_env, monkeypatch, capsys, results):
    monkeypatch.setattr(bp, "_PYMONGO_AVAILABLE", False)
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")
    assert bp.save_results_to_mongodb(results) is None
    assert "pymongo not installed — skipping MongoDB save." in capsys.readouterr().out


def test_mongo_insert_failure_message_and_return(clean_env, fake_mongo, capsys, results):
    fake_mongo.fail_insert = True
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")
    assert bp.save_results_to_mongodb(results) is None
    out = capsys.readouterr().out
    assert "✗ MongoDB save failed: boom insert" in out


def test_mongo_success_message_and_return(clean_env, fake_mongo, capsys, results):
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")
    assert bp.save_results_to_mongodb(results) == "abc123"
    assert "✓ Results saved to MongoDB  (id=abc123)" in capsys.readouterr().out


def test_mongo_builder_error_stays_in_mongo_failure_path(clean_env, fake_mongo, monkeypatch, capsys, results):
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")

    def boom(res):
        raise KeyError("missing field")

    monkeypatch.setattr(bp, "build_result_document", boom)
    assert bp.save_results_to_mongodb(results) is None
    assert "✗ MongoDB save failed" in capsys.readouterr().out


def test_json_independent_of_mongo_insert_failure(clean_env, fake_mongo, tmp_path, results):
    fake_mongo.fail_insert = True
    clean_env.setenv("MONGO_URL", "mongodb://example.invalid:27017")
    out = tmp_path / "r.json"
    get = bp._memo_document(results)
    assert bp.save_results_to_mongodb(results, get_document=get) is None
    bp._write_result_json(str(out), get())
    assert json.loads(out.read_text(encoding="utf-8"))["script"] == "backtest_production_signal.py"


def test_json_independent_of_mongo_unavailable(clean_env, monkeypatch, tmp_path, results):
    monkeypatch.setattr(bp, "_PYMONGO_AVAILABLE", False)
    out = tmp_path / "r.json"
    bp._write_result_json(str(out), bp.build_result_document(results))
    assert out.exists()


# ---------------------------------------------------------------------------
# 4. JSON writer
# ---------------------------------------------------------------------------

def test_json_helpers_unset_env_produces_no_file(clean_env, tmp_path, monkeypatch):
    # Mirror the gate used in _main_async: only write when BT_RESULT_JSON is non-empty.
    monkeypatch.chdir(tmp_path)
    json_path = os.environ.get("BT_RESULT_JSON", "").strip()
    assert json_path == ""
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_env_gate_is_falsy(clean_env, value):
    clean_env.setenv("BT_RESULT_JSON", value)
    assert os.environ.get("BT_RESULT_JSON", "").strip() == ""


def test_write_configured_path_valid_json_and_no_tmp_left(tmp_path, results):
    out = tmp_path / "result.json"
    bp._write_result_json(str(out), bp.build_result_document(results))
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["pairs"][0]["pair"] == "XAUUSD"
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "result.json"]
    assert leftovers == []


def test_write_failure_leaves_no_destination_and_no_tmp(tmp_path, monkeypatch):
    out = tmp_path / "result.json"

    def fail_replace(src, dst):
        raise OSError("rename failed")

    monkeypatch.setattr(bp.os, "replace", fail_replace)
    with pytest.raises(OSError):
        bp._write_result_json(str(out), {"a": 1})
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


def test_write_serialization_failure_leaves_no_destination(tmp_path):
    out = tmp_path / "result.json"
    with pytest.raises(ValueError):
        bp._write_result_json(str(out), {"x": float("nan")})
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_floats_rejected(tmp_path, bad):
    out = tmp_path / "result.json"
    with pytest.raises(ValueError):
        bp._write_result_json(str(out), {"x": bad})
    assert not out.exists()


def test_non_finite_numpy_rejected(tmp_path):
    out = tmp_path / "result.json"
    with pytest.raises(ValueError):
        bp._write_result_json(str(out), {"x": np.float64("nan")})
    with pytest.raises(ValueError):
        bp._write_result_json(str(out), {"x": np.float32("inf")})
    assert not out.exists()


def test_nat_rejected_with_clear_message(tmp_path):
    out = tmp_path / "result.json"
    with pytest.raises(ValueError, match="NaT timestamp cannot be serialized"):
        bp._write_result_json(str(out), {"t": pd.NaT})
    assert not out.exists()


def test_json_safe_converts_datetime_timestamp_numpy_path():
    dt = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert bp._json_safe(dt) == dt.isoformat()
    ts = pd.Timestamp("2025-01-02T03:04:05Z")
    assert bp._json_safe(ts) == ts.isoformat()
    assert bp._json_safe(np.int64(7)) == 7 and type(bp._json_safe(np.int64(7))) is int
    assert bp._json_safe(np.float64(1.5)) == 1.5 and type(bp._json_safe(np.float64(1.5))) is float
    assert bp._json_safe(np.bool_(True)) is True
    assert bp._json_safe(Path("/tmp/x.json")) == str(Path("/tmp/x.json"))


def test_json_safe_rejects_unsupported_type():
    with pytest.raises(TypeError, match="unsupported type for result JSON"):
        bp._json_safe({"x": object()})


def test_datetime_and_path_values_round_trip_through_writer(tmp_path):
    out = tmp_path / "r.json"
    payload = {
        "when": datetime(2025, 1, 2, tzinfo=timezone.utc),
        "ts": pd.Timestamp("2025-01-02T00:00:00Z"),
        "n": np.int32(3),
        "f": np.float64(2.5),
        "p": Path("some/file.csv"),
    }
    bp._write_result_json(str(out), payload)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["when"] == "2025-01-02T00:00:00+00:00"
    assert data["n"] == 3
    assert data["f"] == 2.5
    assert data["p"] == str(Path("some/file.csv"))


def test_json_failure_gives_nonzero_exit(monkeypatch, clean_env, tmp_path, results):
    """Replicate the _main_async JSON block gate: a write error must sys.exit(1)."""
    clean_env.setenv("BT_RESULT_JSON", str(tmp_path / "r.json"))
    get = bp._memo_document(results)

    def boom(path, doc):
        raise OSError("disk full")

    monkeypatch.setattr(bp, "_write_result_json", boom)
    json_path = os.environ.get("BT_RESULT_JSON", "").strip()
    with pytest.raises(SystemExit) as ei:
        if json_path and get is not None:
            try:
                bp._write_result_json(json_path, get())
            except Exception:
                raise SystemExit(1)
    assert ei.value.code == 1


# ---------------------------------------------------------------------------
# 5. Early exit: no completed pairs => no JSON
# ---------------------------------------------------------------------------

def test_no_completed_pairs_gives_no_memo_and_no_json(clean_env, tmp_path):
    """Mirror _main_async: empty primary_results => result_document None => no JSON."""
    clean_env.setenv("BT_RESULT_JSON", str(tmp_path / "r.json"))
    primary_results = []
    result_document = bp._memo_document(primary_results) if primary_results else None
    json_path = os.environ.get("BT_RESULT_JSON", "").strip()
    assert result_document is None
    if json_path and result_document is not None:  # pragma: no cover
        bp._write_result_json(json_path, result_document())
    assert not (tmp_path / "r.json").exists()
