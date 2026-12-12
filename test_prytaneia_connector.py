"""Offline fixture source under real HTTP sessions with synthetic users only."""

import http.client
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from central import Rejected
from test_prytaneia_sessions import HttpFixture


class FixtureCursor(HttpFixture):
    def setUp(self):
        super().setUp()
        self.app.fixture_source("erp", "one", 1, "draft A")

    def read(self, cursor=0, who="p1"):
        return self.call("sync", {"source": "erp", "cursor": cursor}, who)

    def status(self, who="p1"):
        return self.call("sync.status", {"source": "erp"}, who)

    def test_offline_during_response_does_not_disclose_reserved_body(self):
        for seq, mode in enumerate(("change", "offline", "gap"), 1):
            with self.subTest(mode=mode):
                owner = f"p{seq}"
                if seq > 1:
                    self.app.fixture_source("erp", "one", seq, "new")

                def interrupt(offset):
                    self.assertEqual(offset, 0)
                    self.server.before_chunk = None
                    if mode == "change":
                        self.app.fixture_source("erp", "one", seq + 1, "new")
                    else:
                        self.app.fixture_source("erp", "one", seq, "new", False)
                        if mode == "gap":
                            self.app.fixture_source("erp", "one", seq, "new", True)

                self.server.before_chunk = interrupt
                with self.assertRaises(http.client.IncompleteRead) as err:
                    self.read(who=owner)
                self.assertEqual(err.exception.partial, b"")
                if mode == "offline":
                    self.assertEqual(self.status(owner)[0], 409)
                    self.app.fixture_source("erp", "one", seq, "new", True)
                self.assertEqual(
                    self.status(owner), (200, {"source": "erp", "cursor": seq})
                )
                self.assertEqual(self.read(who=owner)[0], 409)
                self.assertEqual(self.read(seq, owner)[1]["value"], "new")

    def test_chunk_reservation_cannot_send_remaining_bytes_from_a_lost_source(self):
        body = "version-" + "\x01" * 3800 + "tail"
        self.app.fixture_source("erp", "one", 2, body)

        def pause(offset):
            if offset:
                self.server.before_chunk = None
                self.app.fixture_source("erp", "one", 2, body, False)

        self.server.before_chunk = pause
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.read()
        self.assertEqual(len(err.exception.partial), 16384)
        self.assertNotIn(b"tail", err.exception.partial)
        self.assertEqual(self.status()[0], 409)

    def test_read_after_a_commit_cannot_adopt_the_next_publishers_stamp(self):
        before, release = threading.Event(), threading.Event()
        sync = self.app.sync

        def delay(*args, **kwargs):
            row = sync(*args, **kwargs)
            before.set()
            if not release.wait(3):
                raise TimeoutError()
            return row

        with patch.object(self.app, "sync", delay), ThreadPoolExecutor(1) as threads:
            response = threads.submit(self.read)
            try:
                self.assertTrue(before.wait(2))
                self.app.fixture_source("erp", "one", 9, "revision 9")
            finally:
                release.set()
            code, reply = response.result(3)
        self.assertEqual(code, 409)
        self.assertNotIn("value", reply)
        self.assertEqual(self.status(), (200, {"source": "erp", "cursor": 1}))
        self.assertEqual(
            self.read(1), (200, {"source": "erp", "cursor": 9, "value": "revision 9"})
        )

    def test_status_is_private_read_only_and_contains_no_source_value(self):
        self.assertEqual(self.status(), (200, {"source": "erp", "cursor": 0}))
        self.assertEqual(self.app.one("SELECT count(*) FROM syncs")[0], 0)
        self.assertEqual(self.read()[0], 200)
        self.assertEqual(self.status("p2"), (200, {"source": "erp", "cursor": 0}))
        for op in ("sync.status", "sync"):
            with self.subTest(route=op):
                body = {"cursor": 0} if op == "sync" else {}
                absent = self.call(op, {"source": "absent", **body}, "p9")
                self.assertEqual(absent, self.call(op, {"source": "erp", **body}, "p9"))
                self.assertEqual(absent[0], 404)
                self.assertEqual(
                    self.call(op, {"source": "erp", "actor": "p1", **body}, "p2")[0],
                    400,
                )
        self.app.fixture_source("erp", "one", 1, "draft A", False)
        self.assertEqual(self.status()[0], 409)
        self.assertEqual(self.read(1)[0], 409)
        self.assertEqual(self.status("p9")[0], 404)

    def test_status_and_rejected_calls_never_load_connector_text(self):
        # Observe actual SQLite column reads, including preparations.
        accesses = []

        def check(op, table, column, _db, _trigger):
            if (
                op == sqlite3.SQLITE_READ
                and table == "connectors"
                and column == "value"
            ):
                accesses.append(column)
            return sqlite3.SQLITE_OK

        a = self.app
        with a.cv:
            a.db.set_authorizer(check)
            try:
                self.assertEqual(a.sync_status("p1", "erp")["cursor"], 0)
                self.assertRaises(Rejected, a.sync, "p9", "erp", 0)
                self.assertRaises(Rejected, a.sync, "p1", "erp", 2)
                self.assertEqual(accesses, [])
                self.assertEqual(a.sync("p1", "erp", 0)["value"], "draft A")
                self.assertIn("value", accesses)
            finally:
                a.db.set_authorizer(None)

    def test_racing_clients_advance_only_their_exact_cursor(self):
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: self.read()[0], range(2)))
        self.assertEqual(sorted(codes), [200, 409])
        self.assertEqual(self.status()[1]["cursor"], 1)
        self.assertEqual(self.status("p2")[1]["cursor"], 0)

    def test_expired_session_rolls_back_the_cursor(self):
        def pause(point):
            if point == "before_commit":
                self.now[0] += 28801

        with patch.object(self.app, "fault", pause):
            self.assertEqual(self.read()[0], 401)
        self.tokens["p1"] = self.app.rotate_token("p1")
        self.assertEqual(self.status()[1]["cursor"], 0)

    def test_state_changes_are_atomic_redacted_and_noop_updates_are_quiet(self):
        a = self.app
        before = a.checkpoint()
        a.fixture_source("erp", "one", 1, "draft A")
        self.assertEqual(a.checkpoint(), before)
        for state in ("false", 1, None, [], {}):
            with self.subTest(state=state), self.assertRaises(Rejected):
                a.fixture_source("erp", "one", 1, "draft A", state)
        self.assertEqual(a.checkpoint(), before)

        def fail(point):
            if point == "before_commit":
                raise OSError("synthetic")

        with patch.object(a, "fault", fail), self.assertRaises(OSError):
            a.fixture_source("erp", "one", 2, "confidential", False)
        self.assertEqual(a.checkpoint(), before)
        self.assertEqual(self.read()[1]["value"], "draft A")
        a.fixture_source("erp", "one", 2, "confidential")
        self.assertEqual(a.checkpoint(), before + 1)
        change = a.one("SELECT * FROM changes WHERE id=?", (before + 1,))
        self.assertEqual(change["target"], "erp")
        self.assertNotIn("confidential", str(dict(change)))
        self.assertEqual(self.read(1)[1]["value"], "confidential")
        for rev, project, value in [(1, "one", "A"), (2, "two", "A"), (2, "one", "B")]:
            with self.assertRaises(Rejected):
                a.fixture_source("erp", project, rev, value)
