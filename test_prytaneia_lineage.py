"""Promotion of task-bound and ordinary workspace items."""

import io
import sqlite3
from unittest.mock import patch

from central import Rejected
from office_storage import backup, release_restore, restore
from test_alpha_files import Fixture, remove_release_schema


class ReviewTests(Fixture):
    def test_correction_between_review_and_publish_stops_the_derived_draft(self):
        v = self.publish(b"initial")
        task = self.app.follow_field(
            "p0", self.d, "delivery", None, 120, 5, "schedule"
        )["task"]
        event = self.app.set_field("p0", self.d, "delivery", v, "Wednesday", 0, "eta")[
            "event"
        ]
        item = self.app.workspace_put(
            "p0", "private", b"Wednesday", ttl=100, nonce="item", task=task
        )["item"]
        draft = self.app.workspace_draft("p0", item, self.d, v, "promote")["draft"]
        self.app.review("p0", self.d, draft, "review")
        self.app.set_field("p0", self.d, "delivery", v, "Friday", event, "change")
        self.assertRaises(Rejected, self.app.publish, "p0", self.d, draft, v, "final")
        self.assertEqual(self.app.read("p0", self.d), b"initial")
        self.assertRaises(Rejected, self.app.read, "p0", self.d, draft)
        self.assertNotIn(draft, [r["id"] for r in self.app.history("p0", self.d)])

    def test_unbound_manual_drafts_survive_personal_cleanup(self):
        v = self.publish()
        item = self.app.workspace_put(
            "p0", "private", b"signed", ttl=100, nonce="manual"
        )["item"]
        draft = self.app.workspace_draft("p0", item, self.d, v, "promote")["draft"]
        self.app.workspace_clear("p0", item, "clear")
        self.app.review("p0", self.d, draft, "review")
        self.app.publish("p0", self.d, draft, v, "approve")
        self.assertEqual(self.app.read("p0", self.d), b"signed")

    def make_derived(self, actor="p0", ttl=80):
        v = self.publish(b"contract")
        if actor != "p0":
            self.right("p:" + actor, "read", "edit")
        task = self.app.follow_field(actor, self.d, "delivery", None, ttl, 4, "watch")[
            "task"
        ]
        event = self.app.set_field("p0", self.d, "delivery", v, "old", 0, "eta")[
            "event"
        ]
        item = self.app.workspace_put(actor, "draft", b"old", 60, "note", task=task)[
            "item"
        ]
        draft = self.app.workspace_draft(actor, item, self.d, v, "promote")["draft"]
        return v, task, event, item, draft

    def test_edit_permission_and_digest_cannot_forge_a_workspace_reference(self):
        self.assertRaises(
            Rejected,
            self.app.draft,
            "p0",
            self.d,
            io.BytesIO(b"plain"),
            None,
            "workspace:name",
            "forged",
        )
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 0)

    def test_author_revocation_covers_reviewers_and_regrant_is_not_revival(self):
        v, _, _, item, draft = self.make_derived("p1")
        self.app.workspace_clear("p1", item, "remove")
        self.assertEqual(self.app.read("p0", self.d, draft), b"old")
        self.app.review("p0", self.d, draft, "seen")
        self.right("p:p1", "read", active=False)
        for active in (False, True):
            if active:
                self.right("p:p1", "read")
            self.assertRaises(Rejected, self.app.review, "p0", self.d, draft, "seen")
            self.assertRaises(
                Rejected, self.app.read, "p0", self.d, draft, download=True
            )
            self.assertRaises(Rejected, self.app.diff, "p0", self.d, v, draft)
            self.assertRaises(
                Rejected, self.app.publish, "p0", self.d, draft, v, "publish"
            )
            self.assertEqual(self.app.read("p0", self.d), b"contract")
            self.assertNotIn(draft, [r["id"] for r in self.app.history("p0", self.d)])

    def test_version_pinned_review_requires_reviewer_history(self):
        old = self.publish(b"old")
        head = self.publish(b"new", old)
        task = self.app.watch(
            "p0", self.d, "explain", "exact", old, [], 180, 5, "compare"
        )["task"]
        item = self.app.workspace_put(
            "p0", "historical", b"draft", 100, "n", task=task
        )["item"]
        draft = self.app.workspace_draft("p0", item, self.d, head, "promote")["draft"]
        self.right("p:p2", "read", "publish")
        self.assertRaises(Rejected, self.app.review, "p2", self.d, draft, "review")
        self.right("p:p2", "history")
        self.app.review("p2", self.d, draft, "review")
        self.right("p:p2", "history", active=False)
        self.assertRaises(Rejected, self.app.publish, "p2", self.d, draft, head, "go")

    def test_source_can_expire_after_byte_verification_or_inside_commit(self):
        v, _, _, _, draft = self.make_derived(ttl=2)
        self.app.review("p0", self.d, draft, "review")

        def expire(stage):
            if stage == "before_commit":
                self.now[0] += 2

        with patch.object(self.app, "fault", expire):
            self.assertRaises(Rejected, self.app.publish, "p0", self.d, draft, v, "go")
        self.assertEqual(self.app.read("p0", self.d), b"contract")
        self.assertRaises(Rejected, self.app.read, "p0", self.d, draft)
        self.assertIsNone(self.app.one("SELECT 1 FROM receipts WHERE nonce='go'"))

    def test_lost_receipt_after_legitimate_release_uses_the_new_formal_identity(self):
        v, task, _, _, draft = self.make_derived("p1")
        self.app.review("p0", self.d, draft, "review")

        def drop(stage):
            if stage == "after_commit":
                raise OSError("synthetic lost reply")

        def send():
            return self.app.publish("p0", self.d, draft, v, "go")

        with patch.object(self.app, "fault", drop):
            self.assertRaises(OSError, send)
        committed = self.app.one("SELECT head FROM docs WHERE id=?", (self.d,))[0]
        self.assertEqual(send(), {"version": committed})
        self.assertEqual(
            self.app.one("SELECT count(*) FROM versions WHERE source=?", (draft,))[0], 1
        )
        self.assertEqual(self.app.report("p1", task)["state"], "waiting")
        self.app.cancel("p1", task, "close")
        self.assertEqual(self.app.read("p0", self.d), b"old")
        self.assertRaises(Rejected, self.app.read, "p0", self.d, draft)
        self.assertEqual(send(), {"version": committed})

    def test_digest_checked_before_commit_does_not_pin_an_old_confirmation(self):
        v, _, event, _, draft = self.make_derived()
        self.app.review("p0", self.d, draft, "review")
        original = self.app.store.read

        def overlap(blob):
            body = original(blob)
            self.app.set_field("p0", self.d, "delivery", v, None, event, "withdraw")
            return body

        with patch.object(self.app.store, "read", overlap):
            self.assertRaises(
                Rejected, self.app.publish, "p0", self.d, draft, v, "submit"
            )
        self.assertEqual(self.app.read("p0", self.d), b"contract")

    def test_fenced_snapshot_preserves_draft_lineage(self):
        v, _, event, _, draft = self.make_derived()
        self.app.review("p0", self.d, draft, "review")
        base = self.root.parent
        copy = base / "backup"
        restored = base / "restore"
        pin = backup(self.app, copy)
        restore(copy, restored, pin)
        self.assertRaises(ValueError, type(self.app), restored)
        release_restore(restored, copy, pin)
        other = type(self.app)(restored, clock=lambda: self.now[0])
        try:
            self.assertEqual(other.read("p0", self.d, draft), b"old")
            other.set_field("p0", self.d, "delivery", v, "updated", event, "correction")
            self.assertRaises(Rejected, other.publish, "p0", self.d, draft, v, "go")
            self.assertEqual(other.one("PRAGMA integrity_check")[0], "ok")
        finally:
            other.stop()

    def test_v1_migration_keeps_matching_basis_and_parks_unresolved_references(self):
        v, _, event, _, draft = self.make_derived()

        def promote(n):
            item = self.app.workspace_put("p0", n, n.encode(), 100, n)["item"]
            result = self.app.workspace_draft("p0", item, self.d, v, n)
            return item, result["draft"]

        i, orphan = promote("gone")
        self.app.workspace_clear("p0", i, "clear")
        _, ordinary = promote("keep")
        modified, mismatch = promote("mismatch")
        self.app.stop()
        self.app = None
        path = self.root / "ledger.sqlite"
        db = sqlite3.connect(path)
        with db:
            db.execute(
                "UPDATE workspaces SET bytes=? WHERE id=?", (b"different", modified)
            )
            remove_release_schema(db)
            db.execute("DROP TABLE workspace_objects")
            db.execute("DROP TABLE draft_basis")
            db.execute("PRAGMA user_version=1")
        db.close()
        self.app = self.make()
        self.assertEqual(self.app.one("PRAGMA user_version")[0], 14)
        snap = sqlite3.connect(self.root / "ledger.pre-v2.sqlite")
        try:
            self.assertEqual(snap.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertIsNone(
                snap.execute(
                    "SELECT name FROM sqlite_master WHERE name='draft_basis'"
                ).fetchone()
            )
        finally:
            snap.close()
        self.assertEqual(self.app.read("p0", self.d, ordinary), b"keep")
        self.assertEqual(self.app.read("p0", self.d, draft), b"old")
        for bad in (orphan, mismatch):
            self.assertRaises(Rejected, self.app.read, "p0", self.d, bad)
            self.assertIsNotNone(
                self.app.one("SELECT id FROM versions WHERE id=?", (bad,))
            )
        self.app.set_field("p0", self.d, "delivery", v, None, event, "withdraw")
        self.assertRaises(Rejected, self.app.read, "p0", self.d, draft)
        self.app.stop()
        self.app = self.make()
        self.assertEqual(len(list(self.root.glob("ledger.pre-v2.sqlite*"))), 1)
        self.assertEqual(self.app.one("PRAGMA integrity_check")[0], "ok")

    def test_migration_fault_leaves_v1_durable_and_recovery_snapshot_intact(self):
        v, _, _, _, draft = self.make_derived()
        self.app.stop()
        self.app = None
        path = self.root / "ledger.sqlite"
        with sqlite3.connect(path) as db:
            remove_release_schema(db)
            db.execute("DROP TABLE workspace_objects")
            db.execute("DROP TABLE draft_basis")
            db.execute("PRAGMA user_version=1")
        db.close()
        with patch(
            "office_schema._upgrade_promotions", side_effect=OSError("synthetic crash")
        ):
            self.assertRaises(OSError, self.make)
        db = sqlite3.connect(path)
        try:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='draft_basis'"
                ).fetchone()
            )
            self.assertEqual(
                db.execute("SELECT head FROM docs WHERE id=?", (self.d,)).fetchone()[0],
                v,
            )
        finally:
            db.close()
        snap = self.root / "ledger.pre-v2.sqlite"
        old = snap.read_bytes()
        self.app = self.make()
        self.assertEqual(self.app.read("p0", self.d, draft), b"old")
        self.assertEqual(snap.read_bytes(), old)
        self.assertEqual(len(list(self.root.glob("ledger.pre-v2.sqlite*"))), 2)
