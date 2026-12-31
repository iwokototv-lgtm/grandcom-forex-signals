"""Integration tests with the actual pinned G.23I ledger, not a mock engine."""
import argparse
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
# Supports staging alongside the service or the installed backend/tests path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services"))
import grandcom_observation_preview as P

I_SHA = "86ae140cd82bc9077207da0b0048146dfed84be66930a7966961ca1748e0ca2f"
I = None


def load_research(folder):
    global I
    path = folder / "grandcom_task4g23i.py"
    if not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != I_SHA:
        raise RuntimeError("G.23I source missing or different from frozen source")
    spec = importlib.util.spec_from_file_location("_grandcom_preview_i", path)
    I = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = I
    spec.loader.exec_module(I)
    I.load(folder)
    if I.G7.PARENT_ID != P.PARENT or I.H.G83.G8.EXTENSION_ID != P.EXTENSION:
        raise RuntimeError("Research registration identity differs")


class Tests(unittest.TestCase):
    def setUp(self):
        if I is None:
            self.skipTest("Pinned research ledger: run explicitly with --research-dir")
        self.tmp = tempfile.TemporaryDirectory(prefix="grandcom_preview_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = I.config(P.PARENT, P.EXTENSION, n=4)
        self.path = self.root / "original_fixture.sqlite3"
        self.queue = self.root / "preview_receipts.sqlite3"
        self.pair = "XAUUSD"
        self.d = self.cfg["slots"][0]["closed"]

    def ledger(self, create=True):
        return I.J.Ledger(self.path, self.cfg, create=create)

    def event(self, states=None, **kw):
        return I.fixture_clock(self.cfg, self.pair, 0, I.eligible() if states is None else states, **kw)

    def project(self, ledger, pair=None):
        return P.project_committed(ledger, pair or self.pair, self.d)

    def receipt(self, p):
        with P.PreviewQueue(self.queue) as q:
            return q.enqueue(p)

    def test_committed_three_arm_projection(self):
        with self.ledger() as l:
            e = self.event()
            l.append(e)
            p = self.project(l)
            r = p.record
            self.assertEqual(r["disposition"], "PREVIEW_READY")
            self.assertTrue(r["common100"])
            self.assertTrue(r["strict100"])
            for arm, a in e["payload"]["arms"].items():
                self.assertEqual(r["arms"][arm]["quality"], a["quality"])
                self.assertEqual(r["arms"][arm]["policies"], a["memberships"])
                self.assertEqual(r["arms"][arm]["direction"], a["signal"]["signal"])
            self.assertEqual(r["clock_payload_hash"], I.digest(e["payload"]))
            self.assertEqual(r["event_hash"], l.head[1])
            self.assertEqual(l.head[0], 1)
            self.assertTrue("NOT A MARKET SIGNAL" in p.message)
            self.assertNotIn("#XAUUSD", p.message)
            self.assertNotIn("BUY", p.message)
            self.assertNotIn("SELL", p.message)
            self.assertFalse(r["telegram_sent"])

    def test_uncommitted_blocked(self):
        with self.ledger() as l:
            with self.assertRaises(P.PreviewError):
                self.project(l)

    def test_duplicate_restart(self):
        with self.ledger() as l:
            l.append(self.event())
            p = self.project(l)
            self.assertEqual(self.receipt(p), "PREVIEW_QUEUED_NOT_SENT")
        with self.ledger(False) as l:
            p2 = self.project(l)
            self.assertEqual(p, p2)
            self.assertEqual(self.receipt(p2), "EXACT_DUPLICATE_NOOP")
        with P.PreviewQueue(self.queue) as q:
            self.assertEqual(q.db.execute("SELECT COUNT(*) FROM preview_receipts").fetchone()[0], 1)

    def test_conflicting_projection_rejected(self):
        with self.ledger() as l:
            l.append(self.event())
            p = self.project(l)
            self.receipt(p)
            r = p.record
            r["arms"]["ORIGINAL"]["quality"] += 1
            with self.assertRaises(P.PreviewError):
                self.receipt(P.Projection(P.canonical(r), P.render(r)))

    def test_neutral_no_preview(self):
        with self.ledger() as l:
            l.append(self.event({}))
            p = self.project(l)
            self.assertEqual("NO_ELIGIBLE_ARM", p.record["disposition"])
            self.assertIsNone(p.message)
            self.assertEqual(self.receipt(p), "SUPPRESSED")

    def test_warmup_not_neutral(self):
        with self.ledger() as l:
            l.append(self.event({"ORIGINAL": ("ELIGIBLE", .78), "RECON": ("WARMUP",)}))
            p = self.project(l)
            self.assertEqual(p.record["disposition"], "OUTSIDE_COMMON100")
            self.assertEqual(p.record["arms"]["RECON"]["status"], "WARMUP")
            self.assertIsNone(p.message)

    def test_missing_path(self):
        with self.ledger() as l:
            l.append(self.event(missing=True))
            p = self.project(l)
            self.assertEqual(p.record["disposition"], "UNVERIFIED_CLOCK")
            self.assertIsNone(p.message)

    def test_common_not_strict(self):
        with self.ledger() as l:
            l.append(self.event(omit=True))
            p = self.project(l)
            self.assertTrue(p.record["common100"])
            self.assertFalse(p.record["strict100"])
            self.assertIsNotNone(p.message)

    def test_revision_blocks_replay(self):
        with self.ledger() as l:
            l.append(self.event())
            p = self.project(l)
            self.receipt(p)
            l.append(I.revision(I.stamp(self.d), self.pair, I.stamp(self.d) + 10 * I.SEC, l.state))
            p2 = self.project(l)
            self.assertEqual(p2.record["disposition"], "QUARANTINED")
            self.assertEqual(p.record["observation_id"], p2.record["observation_id"])
            self.assertEqual(self.receipt(p2), "SUPPRESSED")

    def test_distinct_pairs(self):
        with self.ledger() as l:
            l.append(self.event())
            l.append(I.fixture_clock(self.cfg, "XAUEUR", 0, I.eligible()))
            a, b = self.project(l), self.project(l, "XAUEUR")
            self.assertNotEqual(a.record["observation_id"], b.record["observation_id"])
            self.assertEqual(self.receipt(a), "PREVIEW_QUEUED_NOT_SENT")
            self.assertEqual(self.receipt(b), "PREVIEW_QUEUED_NOT_SENT")

    def test_wrong_registration(self):
        self.cfg = I.config(I.digest("different parent"), P.EXTENSION, n=4)
        with self.ledger() as l:
            l.append(self.event())
            with self.assertRaises(P.PreviewError):
                self.project(l)

    def test_tampered_source_journal(self):
        with self.ledger() as l:
            l.append(self.event())
            l.db.execute("UPDATE meta SET head_hash=?", ("0"*64,))
            with self.assertRaises(Exception):
                self.project(l)

    def test_wrong_pair_and_clock(self):
        with self.ledger() as l:
            l.append(self.event())
            with self.assertRaises(P.PreviewError):
                self.project(l, "EURUSD")
            with self.assertRaises(P.PreviewError):
                P.project_committed(l, self.pair, self.d.replace("+00:00", "+01:00"))

    def test_live_config_rejected(self):
        c = dict(self.cfg, mode="LIVE")
        with self.assertRaises(Exception):
            I.J.Ledger(self.path, c, create=True)


class PreviewBoundaryTests(unittest.TestCase):
    def record(self):
        r = dict(mode=P.MODE, disposition="PREVIEW_READY",
                 execution_authorized=False, telegram_sent=False,
                 pair="XAUUSD", decision="2027-04-03T00:00:00+00:00",
                 common100=True, strict100=True, study="fixture",
                 event_key="fixture-clock",
                 arms={a: {"status": "ELIGIBLE", "direction": "BUY",
                           "legacy": 99., "quality": 78.,
                           "policies": ["LEGACY_75"]} for a in P.ARMS})
        r["observation_id"] = P.digest([r["study"], r["event_key"]])
        return r

    def test_live_ledger_rejected_before_access(self):
        ledger = type("Ledger", (), {"config": {"mode": "LIVE"}})()
        with self.assertRaises(P.PreviewError):
            P.project_committed(ledger, "XAUUSD", self.record()["decision"])

    def test_render_not_executable(self):
        msg = P.render(self.record())
        self.assertIn("NOT A MARKET SIGNAL", msg)
        for forbidden in ("#XAUUSD", "BUY", "SELL"):
            self.assertNotIn(forbidden, msg)

    def test_render_authorized_rejected(self):
        r = self.record()
        r["execution_authorized"] = True
        with self.assertRaises(P.PreviewError):
            P.render(r)

    def test_receipt_restart_and_conflict(self):
        r = self.record()
        p = P.Projection(P.canonical(r), P.render(r))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "fixture.sqlite3"
            with P.PreviewQueue(path) as q:
                self.assertEqual(q.enqueue(p), "PREVIEW_QUEUED_NOT_SENT")
            with P.PreviewQueue(path) as q:
                self.assertEqual(q.enqueue(p), "EXACT_DUPLICATE_NOOP")
                r["arms"]["ORIGINAL"]["quality"] = 79.
                with self.assertRaises(P.PreviewError):
                    q.enqueue(P.Projection(P.canonical(r), P.render(r)))

    def test_no_receipt_for_suppressed(self):
        r = self.record()
        r["disposition"] = "NO_ELIGIBLE_ARM"
        with tempfile.TemporaryDirectory() as root:
            with P.PreviewQueue(Path(root) / "fixture.sqlite3") as q:
                self.assertEqual(q.enqueue(P.Projection(P.canonical(r), None)), "SUPPRESSED")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--research-dir", type=Path, required=True)
    args = parser.parse_args()
    load_research(args.research_dir.resolve())
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite([loader.loadTestsFromTestCase(c) for c in (Tests, PreviewBoundaryTests)])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        return 1
    with tempfile.TemporaryDirectory(prefix="grandcom_preview_example_") as folder:
        cfg = I.config(P.PARENT, P.EXTENSION, n=4)
        with I.J.Ledger(Path(folder) / "fixture.sqlite3", cfg, create=True) as l:
            l.append(I.fixture_clock(cfg, "XAUUSD", 0, I.eligible()))
            print("\n--- SYNTHETIC TELEGRAM PREVIEW (NOT SENT) ---")
            print(P.project_committed(l, "XAUUSD", cfg["slots"][0]["closed"]).message)
    print("PREVIEW ALIGNMENT TESTS: PASS | NO LIVE FEEDS, TELEGRAM OR ORDERS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
