"""Synthetic-only projection from the existing G.23I sealed clock journal.

No network, production database, server imports, trade or Telegram API calls.
The message is a preview, not an executable signal. Activation is deliberately
not implemented; the current registered study has no approved active ledger.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

PARENT = "42277edca234132881c7e483624d06859b973219abaf1d5d962f8680210a7618"
EXTENSION = "912d42ff5b4758eba83466f352182127561b63b4847de1a17d8714da7d30f132"
MODE = "SYNTHETIC_TEST_ONLY"
SCHEMA = "grandcom.forward.4g23i.synthetic.v1"
ARMS = ("ORIGINAL", "MATCHED", "RECON")
POLICIES = ("LEGACY_75", "QUALITY_75", "QUALITY_75_85", "QUALITY_75_80")
PAIRS = ("XAUUSD", "XAUEUR")


class PreviewError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise PreviewError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def utc(value):
    require(isinstance(value, str), "Expected UTC timestamp text")
    instant = datetime.fromisoformat(value)
    require(instant.utcoffset() == timedelta(0) and instant.isoformat() == value, "Noncanonical UTC clock")
    return instant


@dataclass(frozen=True)
class Projection:
    """Immutable, sanitized view for a dashboard and a Telegram preview."""
    record_json: str
    message: str | None

    @property
    def record(self):
        return json.loads(self.record_json)


def project_committed(ledger, pair: str, decision: str) -> Projection:
    """Read ONLY a committed CLOCK from the original G.23I/F Ledger.

    Call with a genuine Ledger on a private synthetic fixture. G.23I validates
    all source evidence, score arithmetic, policy membership and chain state.
    Rebuild before projection: no independently calculated signal or score.
    """
    require(pair in PAIRS, "Unregistered pair")
    utc(decision)
    c = ledger.config
    require(c.get("schema") == SCHEMA and c.get("mode") == MODE
            and c.get("authorized") is False and c.get("activation") is None
            and c.get("parent") == PARENT and c.get("extension") == EXTENSION,
            "Not the registered synthetic-only ledger")
    key = "CLOCK|" + pair + "|" + decision
    ck = pair + "|" + decision
    ledger.db.execute("BEGIN")
    try:
        ledger.verify_schema()
        state = ledger.rebuild()
        row = ledger.db.execute(
            "SELECT payload,event_hash FROM events WHERE event_key=?", (key,)
        ).fetchone()
        require(row is not None and ck in state.scans, "No committed clock")
        event = json.loads(row[0])
        require(event["source"] == MODE and event["kind"] == "CLOCK"
                and event["pair"] == pair and event["payload"]["decision"] == decision,
                "Wrong event identity")
        scan = state.scans[ck]
        require(scan["hash"] == digest(event["payload"]), "Committed scan mismatch")
        data = event["payload"]["arms"]
        require(set(data) == set(ARMS), "Incomplete three-arm clock")
        arms = {}
        for arm in ARMS:
            result = data[arm]
            status = result["status"]
            require(status == scan["status"][arm], "Different committed status")
            item = {"status": status}
            if status == "ELIGIBLE":
                # These are exact already-validated values; no recomputation.
                sig = result["signal"]
                require(sig["signal"] in ("BUY", "SELL"), "Unexpected direction")
                require(all(p in POLICIES for p in result["memberships"]), "Unknown policy")
                item.update(direction=sig["signal"], legacy=sig["confidence_pct"],
                            quality=result["quality"], policies=list(result["memberships"]))
            arms[arm] = item
        quarantined = pair in state.quarantined or ck in state.excluded_clocks
        reason = ("QUARANTINED" if quarantined else
                  "UNVERIFIED_CLOCK" if scan["execution"] != "HYPOTHETICAL_PROXY_ELIGIBLE" else
                  "OUTSIDE_COMMON100" if not scan["common100"] else
                  "NO_ELIGIBLE_ARM" if not any(a["status"] == "ELIGIBLE" for a in arms.values())
                  else "PREVIEW_READY")
        record = dict(schema="grandcom.observation.preview.v1", mode=MODE,
                      parent=PARENT, extension=EXTENSION, study=ledger.study,
                      event_key=key, event_hash=row[1], clock_payload_hash=scan["hash"],
                      observation_id=digest([ledger.study, key]), pair=pair,
                      timeframe="H4", decision=decision, seal=event["seen"],
                      common100=scan["common100"], strict100=scan["strict100"],
                      matched_count=scan["matched_count"], arms=arms,
                      disposition=reason, hypothetical_only=True,
                      telegram_sent=False, execution_authorized=False)
        ledger.db.commit()
    except BaseException:
        ledger.db.rollback()
        raise
    return Projection(canonical(record), render(record) if reason == "PREVIEW_READY" else None)


def render(r):
    """Plain human-readable preview; never BUY/SELL commands, price or order format."""
    require(r["mode"] == MODE and r["disposition"] == "PREVIEW_READY"
            and r["execution_authorized"] is False, "Preview-only boundary")
    lines = [
        "GRANDCOM | SYNTHETIC RESEARCH PREVIEW",
        "NOT A MARKET SIGNAL • NO TRADE • NOT SENT",
        f"Instrument: {r['pair']} | H4",
        f"Decision clock (UTC): {r['decision']}",
        f"D1 coverage: common100={r['common100']} | strict100={r['strict100']}",
        "Registered comparison (no policy promoted):",
    ]
    for arm in ARMS:
        a = r["arms"][arm]
        if a["status"] == "ELIGIBLE":
            direction = {"BUY": "upward", "SELL": "downward"}[a["direction"]]
            lines.append(f"{arm}: {direction} hypothesis; legacy {a['legacy']:.4f}; quality {a['quality']:.4f}")
            lines.append("  Membership: " + ", ".join(a["policies"]))
        else:
            lines.append(f"{arm}: {a['status']}")
    lines += [f"Observation: {r['observation_id']}", "No entry, stop, target or executable fill."]
    return "\n".join(lines)


class PreviewQueue:
    """Fixture-only local preview receipt, NOT a new market/outcome ledger.

    Uses a private temporary database. The unique observation ID makes exact
    retries no-ops across restarts; conflicting content is rejected. There is
    deliberately no send method, token, endpoint or real transport.
    """

    def __init__(self, path: Path):
        path = Path(path)
        require(path.parent.is_dir() and not path.parent.is_symlink()
                and path.parent.stat().st_mode & 0o077 == 0
                and not path.is_symlink(), "Preview directory must be private")
        self.db = sqlite3.connect(path, timeout=3, isolation_level=None)
        path.chmod(0o600)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS preview_receipts ("
                        "id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, "
                        "record TEXT NOT NULL, message TEXT NOT NULL)")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def enqueue(self, projection: Projection):
        r = projection.record
        require(r.get("mode") == MODE and r.get("execution_authorized") is False
                and r.get("telegram_sent") is False, "Nonfixture preview")
        if projection.message is None:
            require(r["disposition"] != "PREVIEW_READY", "Missing preview text")
            return "SUPPRESSED"
        require(projection.message == render(r), "Preview text does not match sealed projection")
        require(r["observation_id"] == digest([r["study"], r["event_key"]]), "Invalid identity")
        h = digest([projection.record_json, projection.message])
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute("SELECT content_hash,record,message FROM preview_receipts WHERE id=?",
                                    (r["observation_id"],)).fetchone()
            if prior:
                require(prior == (h, projection.record_json, projection.message), "Conflicting preview receipt")
                self.db.commit()
                return "EXACT_DUPLICATE_NOOP"
            self.db.execute("INSERT INTO preview_receipts VALUES (?,?,?,?)",
                            (r["observation_id"], h, projection.record_json, projection.message))
            self.db.commit()
            return "PREVIEW_QUEUED_NOT_SENT"
        except BaseException:
            self.db.rollback()
            raise
