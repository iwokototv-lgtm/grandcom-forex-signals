"""Stage 4E audit storage: streamed, verified, gzip JSON Lines artifacts.

Design (R10 as corrected by R11):
- UTF-8 JSON Lines, gzip level 6, schema_version 1.
- One stream per (instrument, timeframe, arm, period); strategy per (instrument, timeframe, period).
- Duplicate/order detection: strictly increasing last-key check per stream. Memory is O(1) per
  stream (the last key only). The emitted order is seed asc, candle_idx asc, dir rank, fill_seq,
  verified against the simulator; any violation raises AuditOrderError.
- Atomic completion per artifact: exclusive .partial create -> gzip over explicitly managed raw file
  -> incremental writes -> gzip close (trailer) -> flush -> fsync raw -> close raw -> stream-verify
  compressed sha256, gzip integrity and line count -> atomic rename -> fsync parent directory.
- Whole-run completion: a manifest is published atomically (tmp -> fsync -> rename -> fsync dir)
  only after every artifact is verified and reconciliation counters match. A manifest alone is not
  completion; the result document may only be published after verify_run() succeeds.
- Storage failures raise AuditWriteError (ENOSPC/IO). They are never converted into FX status.
  Partial files are kept for diagnosis; nothing is deleted or overwritten.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import zlib
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = 1
GZIP_LEVEL = 6
PARTIAL_SUFFIX = ".partial"
MANIFEST_NAME = "manifest.json"
# A COMPLETE manifest whose post-publication verification failed is moved here (diagnostics kept).
MANIFEST_REJECTED_NAME = "manifest.rejected.json"
MANIFEST_TMP_SUFFIX = ".tmp"
PREFLIGHT_FACTOR = 1.25
PREFLIGHT_RESERVE_BYTES = 2 * 1024 ** 3
CHUNK = 1 << 20

STATUS_COMPLETE = "COMPLETE"
STATUS_FAILED_FX_FATAL = "FAILED_FX_FATAL"
STATUS_FAILED_AUDIT_WRITE = "FAILED_AUDIT_WRITE"
STATUS_INTERRUPTED = "INTERRUPTED"
STATUS_FAILED_PREFLIGHT = "FAILED_PREFLIGHT"
STATUS_FAILED_AUDIT_VERIFY = "FAILED_AUDIT_VERIFY"
STATUS_FAILED_RUN = "FAILED_RUN"


class AuditError(Exception):
    """Base class for audit storage errors."""


class AuditOrderError(AuditError):
    """A record key did not strictly increase within its stream (duplicate or out of order)."""


class AuditWriteError(AuditError):
    """Storage failure (ENOSPC, IO, fsync). Never an FX status."""


class AuditVerifyError(AuditError):
    """Verification of a written artifact or manifest failed."""


class AuditPreflightError(AuditError):
    """Not enough free disk space for the estimated audit output."""


def estimate_required_bytes(estimated_uncompressed_bytes: int) -> int:
    """Required free space: estimated uncompressed x 1.25 + 2 GiB reserve."""
    return int(estimated_uncompressed_bytes * PREFLIGHT_FACTOR) + PREFLIGHT_RESERVE_BYTES


def preflight_disk(directory: str, estimated_uncompressed_bytes: int) -> Dict[str, int]:
    """Check free space before start and periodically. Raises AuditPreflightError when short."""
    st = os.statvfs(directory)
    free = st.f_bavail * st.f_frsize
    required = estimate_required_bytes(estimated_uncompressed_bytes)
    if free < required:
        raise AuditPreflightError(
            f"insufficient disk for audit: free={free} required={required} dir={directory}")
    return {"free_bytes": free, "required_bytes": required}


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def record_key_tuple(record: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """Ordering key: (seed, candle_index, dir_rank, fill_sequence). Strategy uses seed -1."""
    return (int(record["master_seed"]), int(record["candle_index"]),
            int(record["dir_rank"]), int(record["fill_sequence"]))


# ── PORTFOLIO arm (Stage 5). Same schema_version 1 and same gzip/verify/publish path. Differences:
# the ordering key is a single event_seq assigned by the simulator in emission order (concurrent
# positions and several valuations per candle are therefore ordered, not collided), and counters
# are PORTFOLIO_COUNTER_KEYS, where a mark is never counted as an exit. Artifacts carry kind="portfolio"
# in the manifest; artifacts without a kind use the Stage 4E path unchanged.
ARM_PORTFOLIO = "PORTFOLIO"
KIND_PORTFOLIO = "portfolio"
PORTFOLIO_STAGES = ("entry", "fill", "exit", "mark")
PORTFOLIO_COUNTER_KEYS = ("records", "entry", "fill", "exit", "mark", "identity", "eurusd_ok",
                          "failed", "fatal", "stale", "lookups")


def portfolio_key_tuple(record: Dict[str, Any]) -> Tuple[int]:
    """Ordering key for PORTFOLIO streams: the simulator emission sequence."""
    return (int(record["event_seq"]),)


class AuditStream:
    """One gzip JSON Lines artifact written incrementally and verified before publication."""

    def __init__(self, final_path: str, *, key_fn=record_key_tuple):
        self.final_path = final_path
        self.partial_path = final_path + PARTIAL_SUFFIX
        self._key_fn = key_fn
        self._last_key: Optional[Tuple] = None
        self._raw = None
        self._gz = None
        self.record_count = 0
        self.uncompressed_bytes = 0
        self.sha256: Optional[str] = None
        self.compressed_bytes: Optional[int] = None
        self.closed = False

    def open(self) -> "AuditStream":
        try:
            fd = os.open(self.partial_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            self._raw = os.fdopen(fd, "wb")
            self._gz = gzip.GzipFile(fileobj=self._raw, mode="wb", compresslevel=GZIP_LEVEL)
        except FileExistsError as exc:
            raise AuditWriteError(f"partial artifact already exists, refusing overwrite: {self.partial_path}") from exc
        except OSError as exc:
            raise AuditWriteError(f"cannot create {self.partial_path}: {exc}") from exc
        return self

    def write(self, record: Dict[str, Any]) -> None:
        if self._gz is None:
            raise AuditWriteError("stream is not open")
        if record.get("schema_version") != SCHEMA_VERSION:
            raise AuditError("record schema_version must be 1")
        key = self._key_fn(record)
        if self._last_key is not None and not (key > self._last_key):
            raise AuditOrderError(
                f"non-increasing key {key} after {self._last_key} in {self.final_path}")
        line = (json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        try:
            self._gz.write(line)
        except OSError as exc:
            raise AuditWriteError(f"write failed {self.partial_path}: {exc}") from exc
        self._last_key = key
        self.record_count += 1
        self.uncompressed_bytes += len(line)

    def close_and_publish(self) -> Dict[str, Any]:
        """Complete the gzip trailer, fsync, verify, then atomically rename. Returns artifact info."""
        if self.closed:
            raise AuditError("stream already closed")
        try:
            self._gz.close()                 # writes gzip trailer into raw
            self._raw.flush()
            os.fsync(self._raw.fileno())
            self._raw.close()
        except OSError as exc:
            raise AuditWriteError(f"close/fsync failed {self.partial_path}: {exc}") from exc
        self.closed = True
        self._gz = None
        self._raw = None
        info = verify_gzip_jsonl(self.partial_path, expected_count=self.record_count, key_fn=self._key_fn)
        self.sha256 = info["sha256"]
        self.compressed_bytes = info["compressed_bytes"]
        try:
            os.replace(self.partial_path, self.final_path)
            _fsync_dir(os.path.dirname(self.final_path) or ".")
        except OSError as exc:
            raise AuditWriteError(f"rename/fsync failed {self.final_path}: {exc}") from exc
        return {"path": os.path.basename(self.final_path), "sha256": self.sha256,
                "record_count": self.record_count, "uncompressed_bytes": self.uncompressed_bytes,
                "compressed_bytes": self.compressed_bytes}

    def abort(self) -> None:
        """Close handles after a failure. The partial file is kept for diagnosis."""
        for obj in (self._gz, self._raw):
            try:
                if obj is not None:
                    obj.close()
            except OSError:
                pass
        self._gz = None
        self._raw = None
        self.closed = True


def verify_gzip_jsonl(path: str, expected_count: Optional[int] = None, key_fn=record_key_tuple) -> Dict[str, Any]:
    """Stream-verify: compressed sha256 and size, gzip integrity (full decompression), UTF-8 JSON
    lines, schema_version 1, strictly increasing keys, and the record count."""
    try:
        compressed_bytes = os.path.getsize(path)
        sha = _sha256_file(path)
        count = 0
        last: Optional[Tuple] = None
        with gzip.open(path, "rb") as gz:
            for raw_line in gz:
                line = raw_line.decode("utf-8")
                rec = json.loads(line)
                if rec.get("schema_version") != SCHEMA_VERSION:
                    raise AuditVerifyError(f"bad schema_version in {path}")
                key = key_fn(rec)
                if last is not None and not (key > last):
                    raise AuditVerifyError(f"order violation in {path}: {key} after {last}")
                last = key
                count += 1
    except (OSError, EOFError, ValueError, zlib.error, json.JSONDecodeError) as exc:
        raise AuditVerifyError(f"verification failed for {path}: {exc}") from exc
    if expected_count is not None and count != expected_count:
        raise AuditVerifyError(f"record count mismatch in {path}: {count} != {expected_count}")
    return {"sha256": sha, "record_count": count, "compressed_bytes": compressed_bytes}


def write_manifest(run_dir: str, manifest: Dict[str, Any]) -> str:
    """Publish the COMPLETE manifest atomically. Only a verified, fully written run may call this.
    Any caller-supplied status other than COMPLETE is refused: failed evidence never becomes COMPLETE.
    Failure outcomes go through write_failure_manifest."""
    if manifest.get("status", STATUS_COMPLETE) != STATUS_COMPLETE:
        raise AuditWriteError(f"write_manifest publishes COMPLETE only, got {manifest.get('status')!r}")
    return _publish_manifest(run_dir, {**manifest, "status": STATUS_COMPLETE})


FAILURE_STATUSES = (STATUS_FAILED_FX_FATAL, STATUS_FAILED_AUDIT_WRITE, STATUS_INTERRUPTED,
                    STATUS_FAILED_PREFLIGHT, STATUS_FAILED_AUDIT_VERIFY, STATUS_FAILED_RUN)


RETAINED_PARTIAL_DESIGNATION = "INCOMPLETE_RECOVERY_EVIDENCE"


def _retained_partial_reference(run_dir: str, rel: str) -> Dict[str, Any]:
    """Diagnostic reference to a retained .partial file. Never raises: a verification failure is recorded
    in verification_status and the file is left in place. The entry is not a published artifact."""
    path = os.path.join(run_dir, rel)
    entry: Dict[str, Any] = {"path": rel, "designation": RETAINED_PARTIAL_DESIGNATION, "published": False}
    try:
        entry["bytes"] = os.path.getsize(path)
        entry["sha256"] = _sha256_file(path)
    except OSError as exc:
        entry.update(bytes=None, sha256=None, decoded_records=None,
                     verification_status=f"UNREADABLE: {type(exc).__name__}: {exc}")
        return entry
    try:
        count = 0
        with gzip.open(path, "rb") as fh:
            for line in fh:
                json.loads(line.decode("utf-8"))
                count += 1
        entry.update(decoded_records=count, verification_status="DECODED")
    except (OSError, EOFError, zlib.error, ValueError) as exc:
        entry.update(decoded_records=None,
                     verification_status=f"DECODE_FAILED: {type(exc).__name__}: {exc}")
    return entry


def write_failure_manifest(run_dir: str, status: str, reason: str) -> str:
    """Record a non-success outcome as a diagnostic manifest. Verification always rejects it.

    Retained .partial files directly under run_dir are referenced in retained_partial_artifacts as
    incomplete recovery evidence (never as artifacts). The key is present only when such files exist.
    """
    if status not in FAILURE_STATUSES:
        raise AuditWriteError(f"unknown failure status {status!r}")
    manifest: Dict[str, Any] = {"status": status, "reason": str(reason), "artifacts": [],
                                "total_records": 0}
    try:
        partials = sorted(n for n in os.listdir(run_dir) if n.endswith(PARTIAL_SUFFIX))
    except OSError:
        partials = []
    if partials:
        manifest["retained_partial_artifacts"] = [_retained_partial_reference(run_dir, n) for n in partials]
    return _publish_manifest(run_dir, manifest)


def quarantine_complete_manifest(run_dir: str, reason: str) -> str:
    """Demote a COMPLETE manifest whose post-publication verification failed.
    The COMPLETE manifest is moved to MANIFEST_REJECTED_NAME (its content is kept as diagnostic evidence),
    then a FAILED_AUDIT_VERIFY manifest is published at MANIFEST_NAME. Raises AuditWriteError when either
    step cannot be completed; in that case the caller must report that the COMPLETE manifest may remain."""
    final = os.path.join(run_dir, MANIFEST_NAME)
    rejected = os.path.join(run_dir, MANIFEST_REJECTED_NAME)
    try:
        with open(final, "r", encoding="utf-8") as f:
            current = json.load(f)
    except (OSError, ValueError) as exc:
        raise AuditWriteError(f"cannot read manifest to quarantine: {exc}") from exc
    if current.get("status") != STATUS_COMPLETE:
        raise AuditWriteError("quarantine applies only to a COMPLETE manifest")
    if os.path.exists(rejected):
        raise AuditWriteError(f"rejected manifest already exists, refusing overwrite: {rejected}")
    try:
        os.replace(final, rejected)
        _fsync_dir(run_dir)
    except OSError as exc:
        raise AuditWriteError(f"quarantine rename failed: {exc}") from exc
    return write_failure_manifest(run_dir, STATUS_FAILED_AUDIT_VERIFY, reason)


def _publish_manifest(run_dir: str, manifest: Dict[str, Any]) -> str:
    final = os.path.join(run_dir, MANIFEST_NAME)
    if os.path.exists(final):
        raise AuditWriteError(f"manifest already exists, refusing overwrite: {final}")
    tmp = final + MANIFEST_TMP_SUFFIX
    data = json.dumps({**manifest, "schema_version": SCHEMA_VERSION},
                      ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
        _fsync_dir(run_dir)
    except OSError as exc:
        raise AuditWriteError(f"manifest publish failed: {exc}") from exc
    return final


def verify_run(run_dir: str) -> Dict[str, Any]:
    """Re-verify every artifact named in the manifest. Raises AuditVerifyError on any mismatch.
    Artifact paths must be relative and inside run_dir."""
    mpath = os.path.join(run_dir, MANIFEST_NAME)
    try:
        with open(mpath, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError) as exc:
        raise AuditVerifyError(f"manifest unreadable: {exc}") from exc
    if manifest.get("status") != STATUS_COMPLETE:
        raise AuditVerifyError("manifest is not COMPLETE")
    verify_listing(run_dir, manifest.get("artifacts", []), manifest.get("total_records"))
    return manifest


def verify_listing(run_dir: str, artifacts, total_records) -> None:
    """Check every listed artifact (path, sha256, record count, counters) and the total against the files.
    Used by verify_run and, before publication, by the writer caller. Raises AuditVerifyError on mismatch."""
    if not artifacts:
        raise AuditVerifyError("manifest lists no artifacts; a COMPLETE run needs at least one verified stream")
    total = 0
    for art in artifacts:
        rel = art["path"]
        if os.path.isabs(rel) or ".." in rel.split(os.sep):
            raise AuditVerifyError(f"artifact path must be relative: {rel}")
        full = os.path.join(run_dir, rel)
        is_portfolio = art.get("kind") == KIND_PORTFOLIO
        info = verify_gzip_jsonl(full, expected_count=art["record_count"],
                                 key_fn=portfolio_key_tuple if is_portfolio else record_key_tuple)
        if info["sha256"] != art["sha256"]:
            raise AuditVerifyError(f"sha256 mismatch for {rel}")
        recomputed = portfolio_counters_from_file(full) if is_portfolio else counters_from_file(full)
        if art.get("counters") != recomputed:
            raise AuditVerifyError(f"reconciliation counter mismatch for {rel}")
        total += info["record_count"]
    if total != total_records:
        raise AuditVerifyError("total_records reconciliation mismatch")


def iter_records(path: str) -> Iterable[Dict[str, Any]]:
    """Diagnostic reader for a verified or partial artifact. Yields records until the first error."""
    with gzip.open(path, "rb") as gz:
        for raw_line in gz:
            yield json.loads(raw_line.decode("utf-8"))


# ── Reconciliation counters (R13). Derived from record contents only; the sink accumulates them while
# emitting and verify_run recomputes them from the streamed artifact. A mismatch is an AuditVerifyError.
COUNTER_KEYS = ("records", "entry_records", "exit_records", "identity", "eurusd_ok", "failed",
                "invalid_entry", "fatal_exit", "stale", "attempts", "lookups")
STATUS_IDENTITY = "IDENTITY"
STATUS_EURUSD_OK = "OK"
STATUS_FATAL_EXIT = "FAILED_FX_FATAL"


def _new_counters() -> Dict[str, Any]:
    return {"totals": {k: 0 for k in COUNTER_KEYS}, "per_seed": {}}


def accumulate_counters(counters: Dict[str, Any], record: Dict[str, Any]) -> None:
    """Add one record to totals and to its master seed. Only fixed-size state; no identity sets."""
    status = record.get("conversion_status")
    is_entry = record.get("event_type") == "entry"
    inc = {k: 0 for k in COUNTER_KEYS}
    inc["records"] = 1
    inc["entry_records"] = 1 if is_entry else 0
    inc["exit_records"] = 0 if is_entry else 1
    inc["attempts"] = 1
    if status == STATUS_IDENTITY:
        inc["identity"] = 1
    else:
        inc["lookups"] = 1
        if status == STATUS_EURUSD_OK:
            inc["eurusd_ok"] = 1
        else:
            inc["failed"] = 1
            if is_entry:
                inc["invalid_entry"] = 1
            if status == STATUS_FATAL_EXIT:
                inc["fatal_exit"] = 1
    if record.get("fx_stale") is True:
        inc["stale"] = 1
    for k in COUNTER_KEYS:
        counters["totals"][k] += inc[k]
    seed = str(record.get("master_seed", record.get("seed")))
    bucket = counters["per_seed"].setdefault(seed, {k: 0 for k in COUNTER_KEYS})
    for k in COUNTER_KEYS:
        bucket[k] += inc[k]


def observation_summary(totals: Dict[str, int]) -> Dict[str, int]:
    """Observation-level counts derived from conversion-level totals.
    attempted = one entry record per observation; a fatal exit observation has a valid entry record,
    so completed_valid = entry_records - invalid_entry - fatal_exit."""
    attempted = totals["entry_records"]
    completed_valid = attempted - totals["invalid_entry"] - totals["fatal_exit"]
    return {"attempted_observations": attempted, "completed_valid_observations": completed_valid,
            "invalid_entry_observations": totals["invalid_entry"],
            "fatal_exit_observations": totals["fatal_exit"]}


def counters_from_file(path: str) -> Dict[str, Any]:
    counters = _new_counters()
    for record in iter_records(path):
        accumulate_counters(counters, record)
    return counters


def _new_portfolio_counters() -> Dict[str, int]:
    return {k: 0 for k in PORTFOLIO_COUNTER_KEYS}


def accumulate_portfolio_counters(counters: Dict[str, int], record: Dict[str, Any]) -> None:
    """Fixed-size portfolio counters. A mark increments only mark, never exit, entry or fill."""
    stage = record.get("stage")
    if stage not in PORTFOLIO_STAGES:
        raise AuditVerifyError(f"unknown portfolio stage {stage!r}")
    status = record.get("conversion_status")
    counters["records"] += 1
    counters[stage] += 1
    if status == STATUS_IDENTITY:
        counters["identity"] += 1
    else:
        counters["lookups"] += 1
        if status == STATUS_EURUSD_OK:
            counters["eurusd_ok"] += 1
        else:
            counters["failed"] += 1
            if status == STATUS_FATAL_EXIT:
                counters["fatal"] += 1
    if record.get("fx_stale") is True:
        counters["stale"] += 1


def portfolio_counters_from_file(path: str) -> Dict[str, int]:
    counters = _new_portfolio_counters()
    for record in iter_records(path):
        accumulate_portfolio_counters(counters, record)
    return counters


class AuditSink:
    """Routes records to one AuditStream per named stream, opened lazily in a directory.

    Stream names are mapped to deterministic file names. Each stream keeps the strictly
    increasing key check of AuditStream, so the sink holds O(1) state per stream and no
    set of record identities. Failures are never retried or swallowed: they propagate.
    """

    def __init__(self, directory: str):
        self.directory = directory
        self._streams: Dict[str, AuditStream] = {}
        self.order: List[str] = []
        self.counters: Dict[str, Dict[str, Any]] = {}
        # Simulator-side opportunity populations (eligible bars, frozen Arm B list, strategy trades per
        # period). These are NOT derivable from the streamed records and are recorded as declared evidence.
        self.population: Optional[Dict[str, Any]] = None
        # PORTFOLIO streams (Stage 5): names, and their fixed-size counters.
        self._portfolio: set = set()
        self.portfolio_counters: Dict[str, Dict[str, int]] = {}
    def set_population(self, population: Dict[str, Any]) -> None:
        self.population = population

    @staticmethod
    def file_name(stream_name: str) -> str:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in stream_name)
        return f"{safe}.jsonl.gz"

    def emit(self, stream_name: str, record: Dict[str, Any]) -> None:
        s = self._streams.get(stream_name)
        if s is None:
            s = AuditStream(os.path.join(self.directory, self.file_name(stream_name))).open()
            self._streams[stream_name] = s
            self.order.append(stream_name)
        s.write(record)
        accumulate_counters(self.counters.setdefault(stream_name, _new_counters()), record)

    def emit_portfolio(self, stream_name: str, record: Dict[str, Any]) -> None:
        """Portfolio stream record. Keyed by event_seq; counted with PORTFOLIO_COUNTER_KEYS."""
        s = self._streams.get(stream_name)
        if s is None:
            s = AuditStream(os.path.join(self.directory, self.file_name(stream_name)),
                            key_fn=portfolio_key_tuple).open()
            self._streams[stream_name] = s
            self.order.append(stream_name)
            self._portfolio.add(stream_name)
        s.write(record)
        if stream_name not in self.portfolio_counters:
            self.portfolio_counters[stream_name] = _new_portfolio_counters()
        accumulate_portfolio_counters(self.portfolio_counters[stream_name], record)

    def close_all(self) -> Dict[str, Dict[str, Any]]:
        """Publish every stream. Returns per-stream info keyed by stream name."""
        out: Dict[str, Dict[str, Any]] = {}
        for name in self.order:
            info = self._streams[name].close_and_publish()
            if name in self._portfolio:
                info["kind"] = KIND_PORTFOLIO
                info["counters"] = self.portfolio_counters[name]
            out[name] = info
        return out

    def abort_all(self) -> None:
        """Close open streams without publishing; .partial files are kept for diagnosis."""
        for name in self.order:
            self._streams[name].abort()
