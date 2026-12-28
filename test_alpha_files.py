import io
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from central import Central, Rejected
from inference import Extractive
from office_authority import Office
from office_storage import backup, restore, release_restore


def remove_release_schema(db):
    """Construct a pre-v4 fixture. Real migrations must reject partial schemas."""
    for name in (
        "collection_baselines", "collection_checks", "collection_steps",
        "collection_sources", "collection_cuts", "collection_notes", "collection_parts",
        "collection_items", "collection_batches",
        "copy_ends", "copy_submissions", "copy_edits",
        "archive_filings", "archive_files", "archive_assets", "archive_batches",
        "inventory_heads",
        "revocation_cursor",
        "staff_sources",
        "staff",
        "drive_parts",
        "drive_pages",
        "drive_entries",
        "drive_runs",
        "drive_feeds",
        "followups",
        "contact_offers",
        "review_assignments",
        "record_checks",
        "shift_marks",
        "review_evidence",
        "attestations",
        "release_slots",
        "release_plans",
        "project_entities",
    ):
        db.execute("DROP TABLE " + name)
    db.execute("ALTER TABLE team_members DROP COLUMN joined")
    db.execute("DROP INDEX actor_changes")
    db.execute("DROP INDEX proposal_progress")
    db.execute("DROP INDEX by_change_target")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "runtime"
        self.now = [1000.0]
        self.app = self.make()
        self.addCleanup(lambda: self.app and self.app.stop())
        self.people = ["p" + str(i) for i in range(10)]
        self.tokens = self.app.seed(
            self.people,
            {"one": self.people[:8], "two": self.people[8:]},
            [("team", "one", ["p1", "p2"])],
        )
        self.n = 0
        self.d = self.app.create("p0", "one", "Budget", self.nonce())["doc"]

    def make(self):
        return Office(self.root, clock=lambda: self.now[0])

    def nonce(self):
        self.n += 1
        return "n" + str(self.n)

    def right(self, who, *actions, active=True, expires=None):
        for a in actions:
            self.app.rule("p0", self.d, who, a, active, expires, self.nonce())

    def publish(self, data=b"12", head=None):
        v = self.app.draft(
            "p0", self.d, io.BytesIO(data), head, "fixture", self.nonce()
        )["draft"]
        self.app.review("p0", self.d, v, self.nonce())
        return self.app.publish("p0", self.d, v, head, self.nonce())["version"]

    def wait(self, task, state="answered", owner="p0"):
        until = time.monotonic() + 4
        with self.app.cv:
            while time.monotonic() < until:
                r = self.app.report(owner, task)
                if r["state"] == state:
                    return r
                self.app.cv.wait(0.025)
        self.fail((state, r))


class FileTests(Fixture):
    def test_identity_discovery_and_no_receipt_leak(self):
        a = self.app
        self.assertEqual(a.identity(self.tokens["p7"]), "p7")
        self.assertRaises(Rejected, a.identity, "p0")
        self.assertEqual(a.listing("p1", "one"), [])
        self.assertRaises(Rejected, a.read, "p1", self.d)
        self.assertEqual(
            a.request_access("p9", self.d, "read", "r"),
            a.request_access("p9", "missing", "read", "r2"),
        )
        self.assertEqual(a.requests("p0", self.d), [])
        a.request_access("p1", self.d, "read", "r")
        r = a.requests("p0", self.d)[0]
        a.decide("p0", self.d, r["id"], True, "approve")
        self.assertTrue(a.allowed("p1", self.d, "read"))
        self.assertFalse(a.allowed("p1", self.d, "download"))
        self.assertRaises(
            Rejected, a.rule, "p1", self.d, "p:p2", "publish", True, None, "no"
        )
        self.right("p:p1", "edit")
        v = a.draft("p1", self.d, io.BytesIO(b"confidential"), None, "manual", "same")
        self.assertEqual(
            v,
            a.draft("p1", self.d, io.BytesIO(b"confidential"), None, "manual", "same"),
        )
        self.assertRaises(
            Rejected,
            a.draft,
            "p1",
            self.d,
            io.BytesIO(b"other"),
            None,
            "manual",
            "same",
        )
        self.right("p:p1", "edit", active=False)
        self.assertRaises(
            Rejected,
            a.draft,
            "p1",
            self.d,
            io.BytesIO(b"confidential"),
            None,
            "manual",
            "same",
        )

    def test_immutable_versions_concurrent_compare_and_swap(self):
        a = self.app
        vs = [
            a.draft("p0", self.d, io.BytesIO(x), None, "upload", self.nonce())["draft"]
            for x in (b"one", b"two")
        ]
        self.assertRaises(Rejected, a.publish, "p0", self.d, vs[0], None, "first")
        for v in vs:
            a.review("p0", self.d, v, self.nonce())
        go = threading.Barrier(2)

        def apply(v):
            go.wait()
            try:
                return a.publish("p0", self.d, v, None, v)["version"]
            except Rejected as e:
                return e.status

        with ThreadPoolExecutor(2) as t:
            results = list(t.map(apply, vs))
        self.assertEqual(results.count(409), 1)
        head = next(v for v in results if isinstance(v, str))
        new = self.publish(b"three", head)
        restored = a.publish("p0", self.d, head, new, "restore", restore=True)[
            "version"
        ]
        self.assertNotEqual(restored, head)
        self.assertEqual(a.read("p0", self.d, restored), a.read("p0", self.d, head))
        self.assertEqual(len(a.history("p0", self.d)), 6)

    def test_membership_expiry_and_randomized_policy(self):
        self.publish()
        self.right("g:team", "read", expires=1010)
        self.assertEqual(self.app.read("p2", self.d), b"12")
        self.app.membership("local-operator", "p2", "team", False)
        self.assertRaises(Rejected, self.app.read, "p2", self.d)
        self.now[0] = 1010.0
        self.assertRaises(Rejected, self.app.read, "p1", self.d)
        rng = random.Random(7401)
        granted = set()
        for _ in range(120):
            actor = rng.choice(self.people[1:8])
            active = rng.choice((True, False))
            self.right("p:" + actor, "read", active=active)
            (granted.add if active else granted.discard)(actor)
            self.assertEqual(
                {p for p in self.people[1:] if self.app.allowed(p, self.d, "read")},
                granted,
            )

    def test_integrity_quota_and_orphan_grace(self):
        a = self.app
        # The full, unscaled boundary is exercised by qa_large_files.py.
        with patch("office_storage.MAX_FILE", 65536):
            self.assertRaises(
                Rejected,
                a.draft,
                "p0",
                self.d,
                io.BytesIO(b"x" * 65537),
                None,
                "local",
                "n",
            )
        a.store.install(io.BytesIO(b"orphan"))
        self.assertEqual(a.collect_orphans(60), 0)
        p = next(a.store.objects.iterdir())
        os.utime(p, (0, 0))
        self.assertEqual(a.collect_orphans(60), 1)
        self.publish()
        p = next(a.store.objects.iterdir())
        p.write_bytes(b"bad")
        self.assertRaises(Rejected, a.read, "p0", self.d)
        p.unlink()
        p.symlink_to(Path(self.tmp.name) / "no-such")
        self.assertRaises(Rejected, a.read, "p0", self.d)

    def test_backup_integrity_and_restore_fence(self):
        base = Path(self.tmp.name)
        self.publish()
        self.right("p:p1", "read")
        a = self.app
        pin = backup(a, base / "backup")
        old = a.checkpoint()
        self.right("p:p1", "read", active=False)
        latest = backup(a, base / "latest")
        self.assertEqual(restore(base / "backup", base / "restored", pin), old)
        self.assertRaises(ValueError, Office, base / "restored")
        self.assertRaises(
            ValueError, release_restore, base / "restored", base / "latest", latest
        )
        restore(base / "latest", base / "current", latest)
        release_restore(base / "current", base / "latest", latest)
        current = Office(base / "current")
        try:
            self.assertRaises(Rejected, current.read, "p1", self.d)
        finally:
            current.stop()
        next((base / "backup" / "objects").iterdir()).unlink()
        self.assertRaises(
            (ValueError, OSError), restore, base / "backup", base / "damaged", pin
        )
        self.assertTrue((base / "damaged" / "RESTORE-FENCED").exists())

    def test_actual_process_crashes(self):
        a = self.app
        self.publish()
        a.stop()
        self.app = None
        program = """import io,os,sys
from office_authority import Office
a=Office(sys.argv[1],fault=lambda p: os._exit(37) if p==sys.argv[3] else None)
a.draft('p0',sys.argv[2],io.BytesIO(b'crash'),sys.argv[4],'s',sys.argv[3])
"""
        root = str(self.root)
        for stage in ("stage", "fsync", "install", "before_commit", "after_commit"):
            db = sqlite3.connect(self.root / "ledger.sqlite")
            head = db.execute("select head from docs").fetchone()[0]
            db.close()
            r = subprocess.run(
                [sys.executable, "-B", "-c", program, root, self.d, stage, head],
                timeout=10,
            )
            self.assertEqual(r.returncode, 37)
            chk = self.make()
            try:
                self.assertEqual(chk.read("p0", self.d), b"12")
                for (x,) in chk.db.execute("SELECT blob FROM versions"):
                    chk.store.read(x)
                self.assertEqual(
                    chk.one(
                        "SELECT count(*) FROM receipts WHERE op='draft' AND nonce=?",
                        (stage,),
                    )[0],
                    int(stage == "after_commit"),
                )
            finally:
                chk.stop()

    def test_old_migration_and_future_rejection(self):
        base = Path(self.tmp.name) / "old"
        base.mkdir(mode=0o700)
        legacy = Central(base / "ledger.sqlite", Extractive())
        legacy.command(
            "sales",
            dict(
                op="say",
                id="a",
                case="legacy",
                topic="private",
                scope="team",
                expected=0,
                text="legacy-only",
            ),
        )
        legacy.stop()
        a = Office(base)
        try:
            self.assertTrue((base / "ledger.pre-alpha.sqlite").is_file())
            self.assertEqual(a.one("SELECT count(*) FROM events")[0], 1)
            self.assertEqual(a.one("SELECT count(*) FROM docs")[0], 0)
            a.db.execute("PRAGMA user_version=999")
            a.db.commit()
        finally:
            a.stop()
        self.assertRaises(ValueError, Office, base)
