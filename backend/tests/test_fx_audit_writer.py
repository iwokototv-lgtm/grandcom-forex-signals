"""Synthetic tests for backend/fx_audit_writer.py (Stage 4E audit storage)."""
import errno
import gzip
import json
import os
import sys

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import fx_audit_writer as w  # noqa: E402


def _rec(seed, idx, rank=0, fs=0, **extra):
    r = {"schema_version": 1, "master_seed": seed, "candle_index": idx,
         "dir_rank": rank, "fill_sequence": fs, "status": "IDENTITY"}
    r.update(extra)
    return r


def _write_stream(path, records):
    s = w.AuditStream(path).open()
    for r in records:
        s.write(r)
    return s, s.close_and_publish()


def test_order_violation_raises(tmp_path):
    s = w.AuditStream(str(tmp_path / "a.jsonl.gz")).open()
    s.write(_rec(0, 5))
    with pytest.raises(w.AuditOrderError):
        s.write(_rec(0, 5))          # duplicate key
    s.abort()


def test_decreasing_key_raises(tmp_path):
    s = w.AuditStream(str(tmp_path / "b.jsonl.gz")).open()
    s.write(_rec(1, 0))
    with pytest.raises(w.AuditOrderError):
        s.write(_rec(0, 9))          # seed decreases
    s.abort()


def test_fill_sequence_increases_within_same_candle(tmp_path):
    final = str(tmp_path / "c.jsonl.gz")
    _, info = _write_stream(final, [_rec(0, 3, fs=0), _rec(0, 3, fs=1), _rec(0, 3, fs=2)])
    assert info["record_count"] == 3


def test_gzip_trailer_and_level6_roundtrip(tmp_path):
    final = str(tmp_path / "d.jsonl.gz")
    _, info = _write_stream(final, [_rec(0, 1), _rec(0, 2)])
    with open(final, "rb") as f:
        raw = f.read()
    assert raw[:2] == b"\x1f\x8b"                    # gzip magic
    assert gzip.decompress(raw).decode("utf-8").count("\n") == 2
    assert info["sha256"] == w._sha256_file(final)


def test_rename_only_after_close_and_final_absent_before(tmp_path):
    final = str(tmp_path / "e.jsonl.gz")
    s = w.AuditStream(final).open()
    s.write(_rec(0, 1))
    assert not os.path.exists(final)
    assert os.path.exists(final + w.PARTIAL_SUFFIX)
    s.close_and_publish()
    assert os.path.exists(final)
    assert not os.path.exists(final + w.PARTIAL_SUFFIX)


def test_existing_partial_is_never_overwritten(tmp_path):
    final = str(tmp_path / "f.jsonl.gz")
    with open(final + w.PARTIAL_SUFFIX, "wb") as f:
        f.write(b"old")
    with pytest.raises(w.AuditWriteError):
        w.AuditStream(final).open()
    with open(final + w.PARTIAL_SUFFIX, "rb") as f:
        assert f.read() == b"old"


def test_schema_version_required(tmp_path):
    s = w.AuditStream(str(tmp_path / "g.jsonl.gz")).open()
    with pytest.raises(w.AuditError):
        s.write({"master_seed": 0, "candle_index": 0, "dir_rank": 0, "fill_sequence": 0,
                 "schema_version": 2})
    s.abort()


def test_tampered_artifact_fails_verification(tmp_path):
    final = str(tmp_path / "h.jsonl.gz")
    _write_stream(final, [_rec(0, 1), _rec(0, 2)])
    data = bytearray(open(final, "rb").read())
    data[-12] ^= 0xFF                                 # corrupt compressed body
    open(final, "wb").write(bytes(data))
    with pytest.raises(w.AuditVerifyError):
        w.verify_gzip_jsonl(final, expected_count=2)


def test_truncated_gzip_fails_verification(tmp_path):
    final = str(tmp_path / "i.jsonl.gz")
    _write_stream(final, [_rec(0, 1), _rec(0, 2)])
    data = open(final, "rb").read()
    open(final, "wb").write(data[:-8])                # drops trailer
    with pytest.raises(w.AuditVerifyError):
        w.verify_gzip_jsonl(final, expected_count=2)


def test_record_count_mismatch_fails(tmp_path):
    final = str(tmp_path / "j.jsonl.gz")
    _write_stream(final, [_rec(0, 1)])
    with pytest.raises(w.AuditVerifyError):
        w.verify_gzip_jsonl(final, expected_count=2)


def test_estimate_and_preflight_arithmetic():
    assert w.estimate_required_bytes(1000) == 1250 + 2 * 1024 ** 3
    info = w.preflight_disk(str(os.path.dirname(os.path.abspath(__file__))), 0)
    assert info["required_bytes"] == 2 * 1024 ** 3


def test_preflight_fails_when_space_short(tmp_path):
    huge = 1 << 62
    with pytest.raises(w.AuditPreflightError):
        w.preflight_disk(str(tmp_path), huge)


def test_os_error_on_write_is_audit_write_error(tmp_path, monkeypatch):
    final = str(tmp_path / "k.jsonl.gz")
    s = w.AuditStream(final).open()

    def boom(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(s._gz, "write", boom)
    with pytest.raises(w.AuditWriteError):
        s.write(_rec(0, 1))
    s.abort()
    assert os.path.exists(final + w.PARTIAL_SUFFIX)   # kept for diagnosis
    assert not os.path.exists(final)


def test_manifest_published_only_after_verify_and_refuses_overwrite(tmp_path):
    run = tmp_path
    final = os.path.join(str(run), "art.jsonl.gz")
    _, info = _write_stream(final, [_rec(0, 1), _rec(0, 2)])
    manifest = {"artifacts": [{"path": "art.jsonl.gz", "sha256": info["sha256"],
                               "record_count": 2, "counters": w.counters_from_file(final)}],
                "total_records": 2}
    w.write_manifest(str(run), manifest)
    got = w.verify_run(str(run))
    assert got["status"] == w.STATUS_COMPLETE
    with pytest.raises(w.AuditWriteError):
        w.write_manifest(str(run), manifest)          # never overwrite


def test_manifest_rejects_absolute_or_escaping_paths(tmp_path):
    w.write_manifest(str(tmp_path), {"artifacts": [{"path": "../x.jsonl.gz",
                                                   "sha256": "0", "record_count": 0}],
                                     "total_records": 0})
    with pytest.raises(w.AuditVerifyError):
        w.verify_run(str(tmp_path))


def test_manifest_sha_mismatch_detected(tmp_path):
    final = str(tmp_path / "m.jsonl.gz")
    _, info = _write_stream(final, [_rec(0, 1)])
    w.write_manifest(str(tmp_path), {"artifacts": [{"path": "m.jsonl.gz",
                                                   "sha256": "deadbeef", "record_count": 1}],
                                     "total_records": 1})
    with pytest.raises(w.AuditVerifyError):
        w.verify_run(str(tmp_path))


def test_manifest_alone_without_artifacts_is_not_accepted_as_success(tmp_path):
    w.write_manifest(str(tmp_path), {"artifacts": [{"path": "missing.jsonl.gz",
                                                   "sha256": "0", "record_count": 0}],
                                     "total_records": 0})
    with pytest.raises(w.AuditVerifyError):
        w.verify_run(str(tmp_path))


def test_iter_records_reads_completed_artifact(tmp_path):
    final = str(tmp_path / "o.jsonl.gz")
    _write_stream(final, [_rec(0, 1), _rec(0, 4)])
    assert [r["candle_index"] for r in w.iter_records(final)] == [1, 4]


# ── R14: reconciliation counters, observation completion, failed-manifest refusal ──

def _conv(seed, idx, *, event="entry", status="OK", fs=0, stale=False):
    return _rec(seed, idx, fs=fs, event_type=event, conversion_status=status,
                fx_stale=stale)


def test_counters_identity_attempts_and_lookups_are_separate():
    recs = [_conv(0, 1, status="IDENTITY"), _conv(0, 2, status="OK"),
            _conv(0, 3, status="FAILED_FX_INVALID"), _conv(0, 4, status="OK", stale=True)]
    c = w._new_counters()
    for r in recs:
        w.accumulate_counters(c, r)
    t = c["totals"]
    assert t["attempts"] == 4                      # identity included in attempts
    assert t["identity"] == 1
    assert t["lookups"] == 3                       # identity is not a lookup
    assert t["eurusd_ok"] == 2 and t["failed"] == 1
    assert t["attempts"] == t["identity"] + t["eurusd_ok"] + t["failed"]
    assert t["stale"] <= t["eurusd_ok"]            # stale is a subset of successful lookups


def test_invalid_and_fatal_observations_counted_in_observation_summary():
    recs = [_conv(0, 1, status="OK"),                                  # valid entry
            _conv(0, 2, status="FAILED_FX_INVALID"),                   # invalid entry
            _conv(0, 3, status="OK"),                                  # entry that later hit fatal exit
            _conv(0, 3, event="exit", status="FAILED_FX_FATAL", fs=1)]
    c = w._new_counters()
    for r in recs:
        w.accumulate_counters(c, r)
    s = w.observation_summary(c["totals"])
    assert s["attempted_observations"] == 3
    assert s["invalid_entry_observations"] == 1
    assert s["fatal_exit_observations"] == 1
    assert s["completed_valid_observations"] == 1
    assert s["attempted_observations"] == (s["completed_valid_observations"]
                                           + s["invalid_entry_observations"]
                                           + s["fatal_exit_observations"])


def test_counter_mismatch_in_manifest_blocks_verification(tmp_path):
    final = str(tmp_path / "k.jsonl.gz")
    _, info = _write_stream(final, [_conv(0, 1), _conv(0, 2, status="IDENTITY")])
    counters = w.counters_from_file(final)
    counters["totals"]["attempts"] += 1           # tampered reconciliation counter
    w.write_manifest(str(tmp_path), {"artifacts": [{"path": "k.jsonl.gz", "sha256": info["sha256"],
                                                   "record_count": 2, "counters": counters}],
                                     "total_records": 2})
    with pytest.raises(w.AuditVerifyError):
        w.verify_run(str(tmp_path))


def test_write_manifest_refuses_failure_statuses(tmp_path):
    for status in ("FAILED_FX_FATAL", "FAILED_AUDIT_WRITE", "INTERRUPTED", "FAILED_PREFLIGHT"):
        with pytest.raises(w.AuditWriteError):
            w.write_manifest(str(tmp_path), {"status": status, "artifacts": [], "total_records": 0})
    assert not os.path.exists(os.path.join(str(tmp_path), "manifest.json"))


def test_failure_manifest_is_never_accepted_as_success(tmp_path):
    w.write_failure_manifest(str(tmp_path), w.STATUS_FAILED_FX_FATAL, "fatal exit FX missing")
    with pytest.raises(w.AuditVerifyError):
        w.verify_run(str(tmp_path))


def test_write_failure_manifest_rejects_success_status(tmp_path):
    with pytest.raises(w.AuditWriteError):
        w.write_failure_manifest(str(tmp_path), w.STATUS_COMPLETE, "not a failure")


def test_failed_listing_verification_publishes_no_manifest(tmp_path):
    # Publish order (R14 D1): verify_listing runs before write_manifest, so a listing that fails
    # verification must leave no manifest.json behind, not a COMPLETE one.
    run = tmp_path / "run"
    run.mkdir()
    sink = w.AuditSink(str(run))
    sink.emit("XAUUSD__4H__A__val", _rec(0, 1, fs=0, event_type="entry", conversion_status="OK", fx_stale=False))
    infos = sink.close_all()
    info = infos["XAUUSD__4H__A__val"]
    good = [{"stream": "XAUUSD__4H__A__val", "path": info["path"], "sha256": info["sha256"],
             "record_count": info["record_count"], "counters": sink.counters["XAUUSD__4H__A__val"]}]
    tampered = [dict(good[0], sha256="0" * 64)]
    with pytest.raises(w.AuditVerifyError):
        w.verify_listing(str(run), tampered, info["record_count"])
    assert not os.path.exists(os.path.join(str(run), w.MANIFEST_NAME))
    w.verify_listing(str(run), good, info["record_count"])  # the honest listing still verifies
    assert not os.path.exists(os.path.join(str(run), w.MANIFEST_NAME))  # verification publishes nothing


# ── R15 item 3: a COMPLETE manifest whose post-publication verification fails is demoted ──

def _complete_run(tmp_path):
    run = str(tmp_path / "run")
    os.makedirs(run, exist_ok=False)
    s, info = _write_stream(os.path.join(run, "a.jsonl.gz"), [_rec(0, 0), _rec(0, 1)])
    artifacts = [{"path": "a.jsonl.gz", "sha256": info["sha256"], "record_count": info["record_count"],
                  "counters": w.counters_from_file(os.path.join(run, "a.jsonl.gz"))}]
    w.write_manifest(run, {"artifacts": artifacts, "total_records": info["record_count"]})
    return run


def test_quarantine_demotes_complete_manifest_and_keeps_diagnostics(tmp_path):
    run = _complete_run(tmp_path)
    assert json.load(open(os.path.join(run, w.MANIFEST_NAME)))["status"] == w.STATUS_COMPLETE
    w.quarantine_complete_manifest(run, "post-publication verification failed: synthetic")
    final = json.load(open(os.path.join(run, w.MANIFEST_NAME)))
    rejected = json.load(open(os.path.join(run, w.MANIFEST_REJECTED_NAME)))
    assert final["status"] == w.STATUS_FAILED_AUDIT_VERIFY
    assert "synthetic" in final["reason"]
    assert final["artifacts"] == []
    assert rejected["status"] == w.STATUS_COMPLETE          # diagnostics kept, not published as success
    assert len(rejected["artifacts"]) == 1
    with pytest.raises(w.AuditVerifyError, match="manifest is not COMPLETE"):
        w.verify_run(run)


def test_quarantine_refuses_non_complete_manifest(tmp_path):
    run = str(tmp_path / "run")
    os.makedirs(run, exist_ok=False)
    w.write_failure_manifest(run, w.STATUS_FAILED_RUN, "synthetic")
    with pytest.raises(w.AuditWriteError, match="quarantine applies only to a COMPLETE manifest"):
        w.quarantine_complete_manifest(run, "x")
    assert json.load(open(os.path.join(run, w.MANIFEST_NAME)))["status"] == w.STATUS_FAILED_RUN
    assert not os.path.exists(os.path.join(run, w.MANIFEST_REJECTED_NAME))


def test_quarantine_refuses_to_overwrite_existing_rejected_manifest(tmp_path):
    run = _complete_run(tmp_path)
    with open(os.path.join(run, w.MANIFEST_REJECTED_NAME), "w") as f:
        f.write("{}")
    with pytest.raises(w.AuditWriteError, match="refusing overwrite"):
        w.quarantine_complete_manifest(run, "x")
    # COMPLETE manifest untouched when the quarantine is refused
    assert json.load(open(os.path.join(run, w.MANIFEST_NAME)))["status"] == w.STATUS_COMPLETE


def test_complete_manifest_listing_no_artifacts_is_rejected(tmp_path):
    run = str(tmp_path / "run")
    os.makedirs(run, exist_ok=False)
    with open(os.path.join(run, w.MANIFEST_NAME), "w", encoding="utf-8") as f:
        json.dump({"schema_version": 1, "status": w.STATUS_COMPLETE, "artifacts": [], "total_records": 0}, f)
    with pytest.raises(w.AuditVerifyError, match="lists no artifacts"):
        w.verify_run(run)
