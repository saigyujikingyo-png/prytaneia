"""Synthetic owner responses. No bearer or credential from the environment."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from central import Rejected
from office_authority import Office, Offline
from office_identity import Issuer, Workspaces
from office_read_port import ReadPort
from office_storage import backup, release_restore, restore
from office_web import Server
from office_withdrawals import Cursor, sync_offline
from qa_enterprise import Tenant, enroll
from qa_service_sources import Notices, PATH, STREAM
from qa_workweek import directory


class Subscribed(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.app = Office(self.root / "store", Offline(), workers=0)
        stack.callback(self.app.stop)
        _, self.doc, _, _ = enroll(self.app)
        self.t = Tenant()
        self.t.owner = "https://test.invalid"
        self.t.ca = None
        self.bearer = self.t.credential(self.app)
        self.notice = {"jti": self.t.tokens[self.bearer]["jti"]}
        self.cfg = self.t.config() | {"ca_file": None, "revocation_stream": STREAM}
        self.owner = Issuer(**self.cfg)
        self.api = Workspaces(self.app, self.owner)
        self.sync = self.api.sync
        self.notices = Notices(self.t.owner)
        self.owner._post = self.answer
        self.mutate = lambda page: page
        self.pages = []

    def answer(self, path, fields, check):
        if path == "/oauth2/introspect":
            return self.t.tokens[fields["token"]].copy()
        self.assertEqual(path, PATH)
        self.pages.append(json.loads(fields["checkpoint"]))
        return self.mutate(deepcopy(self.notices.page(fields)))

    def open(self):
        return self.api.authenticate(self.bearer, opening=True)

    def rejected(self, status, action, *args):
        with self.assertRaises(Rejected) as caught:
            action(*args)
        self.assertEqual(caught.exception.status, status)

    def changes(self):
        with self.app.cv:
            return self.app.one(
                "SELECT count(*) FROM changes WHERE kind='workspace-close'"
            )[0]

    def test_first_confirmed_authority_cannot_fall_back_to_old_listener(self):
        self.mutate = lambda row: {}
        self.rejected(503, self.open)
        self.assertIsNone(Cursor.read(self.app))
        self.mutate = lambda row: row
        self.sync.refresh()
        for override in (
            {"revocation_stream": None},
            {"revocation_stream": "different"},
            {"issuer": "https://other.invalid"},
            {"audience": "other"},
            {"application": "other"},
            {"client_id": "other"},
        ):
            with self.subTest(key=next(iter(override))), self.assertRaises(ValueError):
                Workspaces(self.app, Issuer(**(self.cfg | override)))
        with self.assertRaises(ValueError):
            Server(0, self.app)
        # Operator credential rotation does not change the event sequence.
        again = Workspaces(
            self.app, Issuer(**(self.cfg | dict(client_secret="a" * 40)))
        )
        self.assertEqual(again.sync.binding, self.sync.binding)
        self.assertEqual(len({p["challenge"] for p in self.pages}), 2)

    def test_subscribed_drive_cannot_fall_back_to_a_single_inventory_source(self):
        actor = self.open()
        port = ReadPort(
            self.api,
            downloads=["https://files.example.invalid"],
            inventory_api="https://inventory.example.invalid",
        )
        feed, scan = directory(self.app, actor.token, self.doc, "member1")
        with self.assertRaises(Rejected) as denied:
            port.offer(actor.ref, scan, scope="unverified")
        self.assertEqual(denied.exception.status, 503)
        self.assertFalse(port.jobs(actor)["jobs"])
        handle = port.offer(actor.ref, scan)
        self.assertEqual(port.jobs(actor)["jobs"][0]["job"], handle)
        self.notices.append({"drive_feed": feed})
        self.sync.refresh()
        self.assertFalse(port.jobs(actor)["jobs"])
        self.assertEqual(self.api.require(actor), "qa")

    def test_manual_catch_up_needs_the_right_stream_before_network_or_store_change(
        self,
    ):
        self.open()
        before = Cursor.read(self.app)
        cfg = self.root / "issuer.json"
        cfg.touch(mode=0o600)
        for name in (None, "unrelated"):
            cfg.write_text(json.dumps(self.cfg | dict(revocation_stream=name)))
            with patch.object(Issuer, "_post") as post:
                with self.assertRaises(ValueError):
                    sync_offline(self.app, cfg)
                post.assert_not_called()
            self.assertEqual(Cursor.read(self.app), before)

    def test_corrupt_page_does_not_apply_valid_prefix(self):
        self.notices.append(self.notice)
        self.notices.append({"drive_feed": "other"})
        corruptions = {
            "extra": 1,
            "head": True,
            "limit": True,
            "unknown": {},
            "previous": "x",
            "binding": "a" * 64,
            "after": False,
            "until": False,
            "challenge": "earlier",
            "entries": [],
            "page_sha256": "b" * 64,
            "head_sha256": "d" * 64,
        }
        for k, v in corruptions.items():
            with self.subTest(field=k):
                self.mutate = lambda reply: reply | {k: v}
                self.rejected(503, self.sync.refresh)
                self.assertEqual(self.changes(), 0)
                self.assertIsNone(Cursor.read(self.app))

        def damaged(page):
            del page["entries"][-1]["notice"]
            return page

        self.mutate = damaged
        self.rejected(503, self.open)
        for seq in (3, True, 2.0, 1, 0, 2**64):
            self.mutate = lambda row: row | {
                "entries": [row["entries"][0], dict(sequence=seq, notice=self.notice)]
            }
            self.rejected(503, self.open)
        self.assertEqual(self.changes(), 0)
        self.mutate = lambda reply: reply
        self.rejected(401, self.open)
        self.assertEqual(self.changes(), 1)
        self.assertEqual(Cursor.read(self.app).position, 2)

    def test_valid_hash_cannot_authorize_unknown_or_mixed_actions(self):
        for entry in (
            {},
            None,
            [],
            {"jti": "has space"},
            {"jti": 1},
            {"jti": "a" * 256},
            {"login": "a"},
            {"drive_feed": "a/b"},
            {"inventory_scope": None},
            {"inventory_scope": "a", "jti": "b"},
            {"jti": "a", "issuer": "other"},
        ):
            self.notices = Notices(self.t.owner)
            self.notices.append(self.notice)
            self.notices.append(entry)
            self.rejected(503, self.sync.refresh)
        self.assertEqual(self.changes(), 0)
        self.assertIsNone(Cursor.read(self.app))

    def test_first_notice_before_login_and_duplicate_local_notice(self):
        self.notices.append(self.notice)
        self.rejected(401, self.open)
        self.api.revoke(self.t.owner, self.notice["jti"])
        self.notices.append(self.notice)
        self.rejected(401, self.open)
        self.assertEqual(self.changes(), 1)
        self.assertEqual(Cursor.read(self.app).position, 2)

    def test_owner_changes_are_not_conditional_on_the_triggering_employee(self):
        session = self.open()
        self.notices.append(self.notice)

        def employee_guard(committing):
            self.fail("Owner withdrawal called employee guard")

        current = self.app._session_check.set(employee_guard)
        try:
            self.sync.refresh()
            self.assertIs(self.app._session_check.get(), employee_guard)
        finally:
            self.app._session_check.reset(current)
        self.assertEqual(self.changes(), 1)
        self.rejected(401, self.api.require, session)
        self.rejected(401, self.open)

    def test_partial_head_is_fixed_and_recovery_reads_a_fresh_tail(self):
        for i in range(17):
            self.notices.append(dict(jti=f"unused-{i}"))
        with patch("office_withdrawals.MAX_PAGES", 1):
            self.rejected(503, self.open)
        state = Cursor.read(self.app)
        self.assertEqual((state.position, state.goal), (16, 17))
        self.notices.append(self.notice)
        for change in (dict(head=16), dict(head=18), dict(head_sha256="2" * 64)):
            self.mutate = lambda row: row | change
            self.rejected(503, self.open)
            self.assertEqual(Cursor.read(self.app), state)
        self.mutate = lambda row: row
        self.rejected(401, self.open)
        self.assertEqual(
            [(r["after"], r["until"]) for r in self.pages[-2:]], [(16, 17), (17, 0)]
        )
        self.assertEqual(self.changes(), 18)

    def test_recover_pending_snapshot_and_require_later_withdrawals(self):
        self.open()
        older, latest = self.root / "old", self.root / "current"
        stale, restored = self.root / "stale", self.root / "copy"
        old_pin = backup(self.app, older)
        for i in range(17):
            self.notices.append(dict(jti=f"separate-{i}"))
        with patch("office_withdrawals.MAX_PAGES", 1):
            self.rejected(503, self.sync.refresh)
        pin = backup(self.app, latest)
        restore(older, stale, old_pin)
        with self.assertRaisesRegex(ValueError, "remains fenced"):
            release_restore(stale, latest, pin)
        self.assertTrue((stale / "RESTORE-FENCED").is_file())
        restore(latest, restored, pin)
        release_restore(restored, latest, pin)
        self.notices.append(self.notice)
        app = Office(restored, Offline(), workers=0)
        try:
            with self.assertRaises(ValueError):
                Server(0, app)
            spaces = Workspaces(app, self.owner)
            self.assertEqual(Cursor.read(app), Cursor.read(self.app))
            self.rejected(401, lambda: spaces.authenticate(self.bearer, opening=True))
            self.assertEqual(
                [(p["after"], p["until"]) for p in self.pages[-2:]], [(16, 17), (17, 0)]
            )
            self.assertEqual(Cursor.read(app).position, 18)
            self.assertEqual(Cursor.read(self.app).position, 16)
        finally:
            app.stop()

    def test_cannot_truncate_or_relabel_a_complete_head(self):
        self.notices.append({"inventory_scope": "old"})
        self.sync.refresh()
        state = Cursor.read(self.app)
        for change in ({"head": 0}, {"head_sha256": "4" * 64, "page_sha256": "4" * 64}):
            self.mutate = lambda row: row | change
            self.rejected(503, self.open)
            self.assertEqual(Cursor.read(self.app), state)

    def test_idle_service_checks_before_first_login_without_a_spurious_failure(self):
        with patch("office_withdrawals._now", return_value=50) as now:
            self.sync.refresh()
            now.return_value = 120
            self.assertEqual(self.open().person, "qa")
            self.assertEqual(len(self.pages), 2)

    def test_silence_cannot_be_hidden_by_an_intermediate_page(self):
        with patch("office_withdrawals._now", return_value=100) as now:
            old = self.open()
            for i in range(17):
                self.notices.append({"jti": f"other-{i}"})
            now.return_value = 108

            def slow(page):
                if page["until"]:
                    now.return_value = 111
                return page

            self.mutate = slow
            self.sync.refresh()
            self.rejected(401, self.api.require, old)
            self.assertNotEqual(old.epoch, self.open().epoch)

    def test_expired_snapshot_never_unlocks_old_work(self):
        with patch("office_withdrawals._now", return_value=100) as now:
            old = self.open()
            feed, _ = directory(self.app, old.token, self.doc, "member1")
            now.return_value = 109
            self.api.require(old)

            def slow(reply):
                now.return_value = 111
                return reply

            self.mutate = slow
            self.sync.refresh()
            self.assertNotIn(feed, self.app.drive.bound)
            self.rejected(401, self.api.require, old)
            new = self.open()
            self.assertGreater(new.epoch, old.epoch)
            self.rejected(401, self.api.require, old)
            now.return_value = 121
            self.rejected(503, self.api.require, new)

    def test_failure_while_admission_in_flight(self):
        blocked = threading.Event()
        resume = threading.Event()

        def hold(bearer):
            blocked.set()
            self.assertTrue(resume.wait(5))
            return Issuer.inspect(self.owner, bearer)

        with (
            patch.object(self.owner, "inspect", side_effect=hold),
            ThreadPoolExecutor(1) as pool,
        ):
            pending = pool.submit(self.open)
            try:
                self.assertTrue(blocked.wait(5))
                self.mutate = lambda row: {}
                self.rejected(503, self.sync.refresh)
                self.mutate = lambda row: row
                self.sync.refresh()
            finally:
                resume.set()
            self.rejected(503, pending.result, 5)
        self.open()

    def test_known_gap_denies_while_network_does_not_hold_writer(self):
        session = self.open()
        for i in range(17):
            self.notices.append(dict(jti=f"other-{i}"))
        waiting = threading.Event()
        resume = threading.Event()

        def delay(row):
            if row["until"]:
                waiting.set()
                self.assertTrue(resume.wait(5))
            return row

        self.mutate = delay
        with ThreadPoolExecutor(2) as pool:
            result = pool.submit(self.sync.refresh)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertEqual(pool.submit(self.changes).result(2), 16)
                self.rejected(503, self.api.require, session)
            finally:
                resume.set()
            result.result(5)
        self.assertEqual(self.api.require(session), "qa")

    def test_active_watch_applies_revocation_without_an_employee_callback(self):
        with patch("office_withdrawals.CHECK_EVERY", 0.02), self.sync.watch():
            session = self.open()
            # No other request is required to invalidate the long operation.
            self.notices.append(self.notice)
            with self.app.cv:
                self.assertTrue(
                    self.app.cv.wait_for(lambda: self.changes() == 1, timeout=4)
                )
            self.rejected(401, self.api.require, session)
        self.assertTrue(self.api._fenced)

    def test_uncertain_commit_stops_previous_context(self):
        session = self.open()
        self.notices.append(self.notice)

        def injected(point):
            if point == "after_commit":
                raise RuntimeError("lost local reply")

        self.app.fault = injected
        with self.assertRaises(RuntimeError):
            self.sync.refresh()
        self.assertEqual(self.changes(), 1)
        self.assertTrue(self.api._fenced)
        self.rejected(503, self.api.require, session)
        self.rejected(503, self.sync.refresh)
