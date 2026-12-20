"""New synthetic requests, including permission changes at commit and response boundaries."""

import http.client
import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from central import Rejected
from office_tools import LocalFixtureSink
from office_web import Server
from test_alpha_files import Fixture


class HttpFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.server = Server(0, self.app)
        thread = threading.Thread(
            target=self.server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()

        def close():
            self.server.shutdown()
            thread.join(2)
            self.server.server_close()

        self.addCleanup(close)

    @contextmanager
    def observe_sql(self, callback):
        """Temporarily record SQLite access on this fixture's private connection."""
        # A concurrent SQLite authorizer can hold SQLite's mutex and need the
        # GIL while set_authorizer waits for that mutex. Serialize both changes
        # with the workers, but let them acquire the lock inside the test body.
        app = self.app
        with app.cv:
            app.db.set_authorizer(callback)
        try:
            yield
        finally:
            # Only Python 3.11+ accepts None to clear an authorizer. On 3.10
            # discard the observer and leave the synthetic connection usable.
            with app.cv:
                if sys.version_info >= (3, 11):
                    app.db.set_authorizer(None)
                else:
                    app.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

    def call(self, op, args, user="p0"):
        client = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=4
        )
        try:
            client.request(
                "POST",
                "/api/" + op,
                json.dumps(args),
                {
                    "Authorization": "Bearer " + self.tokens[user],
                    "Content-Type": "application/json",
                },
            )
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()


class SessionCommitTests(HttpFixture):
    def test_sql_observer_locks_both_changes_and_releases_for_worker_queries(self):
        # Probe the lock contract without blocking the test runner on a regression.
        lock = threading.Lock()
        phases = []
        db = Mock()
        db.set_authorizer.side_effect = lambda _: phases.append(lock.locked())
        fixture = SimpleNamespace(app=SimpleNamespace(db=db, cv=lock))
        with HttpFixture.observe_sql(fixture, lambda *_: sqlite3.SQLITE_OK):
            phases.append(lock.locked())
        self.assertEqual(phases, [True, False, True])

    def test_sql_observer_leaves_next_statement_unobserved_after_exception(self):
        events = []

        def observe(code, *_):
            events.append(code)
            return sqlite3.SQLITE_OK

        with self.app.cv:
            with self.assertRaisesRegex(RuntimeError, "early end"):
                with self.observe_sql(observe):
                    self.app.db.execute("SELECT 17").fetchone()
                    raise RuntimeError("early end")
            self.assertIn(sqlite3.SQLITE_SELECT, events)
            events.clear()
            self.assertEqual(self.app.db.execute("SELECT 18").fetchone()[0], 18)
            self.assertEqual(events, [])

    def test_dead_session_at_commit_does_not_create_document_or_receipt(self):
        app = self.app

        def expire(where):
            if where == "before_commit":
                self.now[0] += 28800

        before = app.checkpoint()
        body = dict(project="one", title="No owner", nonce="late")
        with patch.object(app, "fault", expire):
            self.assertEqual(self.call("create", body)[0], 401)
        self.assertEqual(app.checkpoint(), before)
        self.assertIsNone(app.one("SELECT 1 FROM docs WHERE title='No owner'"))
        self.assertIsNone(app.one("SELECT 1 FROM receipts WHERE nonce='late'"))
        self.tokens["p0"] = app.rotate_token("p0")
        self.assertEqual(self.call("create", body)[0], 200)

    def test_rotation_during_staging_cannot_commit_under_old_principal(self):
        app = self.app
        original = app.store.install
        staged, done = threading.Event(), threading.Event()

        def hold(stream):
            result = original(stream)
            staged.set()
            if not done.wait(3):
                raise TimeoutError()
            return result

        body = dict(
            doc=self.d, body="bmV3", parent=None, source="fixture", nonce="stale"
        )
        with patch.object(app.store, "install", hold), ThreadPoolExecutor(1) as pool:
            response = pool.submit(self.call, "draft", body)
            try:
                self.assertTrue(staged.wait(2))
                token = app.rotate_token("p0")
                self.assertEqual(
                    self.call(
                        "create",
                        dict(project="one", title="Unrelated", nonce="other"),
                        "p1",
                    )[0],
                    200,
                )
            finally:
                done.set()
            self.assertEqual(response.result()[0], 401)
        self.assertIsNone(app.one("SELECT 1 FROM versions WHERE doc=?", (self.d,)))
        self.tokens["p0"] = token
        self.assertEqual(self.call("draft", body)[0], 200)

    def test_commit_before_session_loss_is_durable_and_once_only(self):
        app = self.app

        def expire(where):
            if where == "after_commit":
                self.now[0] += 28800

        data = dict(project="one", title="One", nonce="once")
        with patch.object(app, "fault", expire):
            self.assertEqual(self.call("create", data)[0], 401)
        self.tokens["p0"] = app.rotate_token("p0")
        observed = self.call("create", data)
        self.assertEqual(observed[0], 200)
        self.assertEqual(
            [r[0] for r in app.db.execute("SELECT id FROM docs WHERE title='One'")],
            [observed[1]["doc"]],
        )

    def test_failed_revocation_does_not_signal_an_uncommitted_change(self):
        app = self.app
        self.publish()
        self.right("p:p1", "read")
        started, go = threading.Event(), threading.Event()
        observed = []

        class BlockedStep:
            name = "fixture"

            def generate(self, run, current):
                started.set()
                go.wait(4)
                observed.append(current())
                if not observed[-1]:
                    raise RuntimeError("obsolete")
                return "date"

        app.engine = BlockedStep()
        task = app.watch("p1", self.d, "date", "latest", None, [], 120, 2, "date")[
            "task"
        ]

        def reject(where):
            if where == "before_commit":
                raise Rejected(409, "conflict")

        try:
            self.assertTrue(started.wait(2))
            with patch.object(app, "fault", reject), self.assertRaises(Rejected):
                self.right("p:p1", "read", active=False)
            self.assertTrue(app.allowed("p1", self.d, "read"))
        finally:
            go.set()
        with app.cv:
            self.assertTrue(
                app.cv.wait_for(
                    lambda: bool(observed) and task not in app.native_claims, 2
                )
            )
        self.assertEqual(observed, [True])
        self.assertEqual(app.report("p1", task)["state"], "answered")

    def test_local_sink_settles_once_even_if_http_session_expires_after_dispatch(self):
        app = self.app
        v = self.publish()
        sink = self.server.sink = LocalFixtureSink(Path(self.tmp.name) / "sink")
        while_valid = 1000.0
        # The client expires earlier than the approved operation.
        with app.tx():
            app.db.execute(
                "UPDATE auth SET expires=? WHERE person='p0'", (while_valid + 5,)
            )
        proposal = app.propose(
            "p0", self.d, v, "fixture:inbox", "test", "new", 1100, "propose"
        )
        app.approve("p0", proposal["proposal"], proposal["digest"], "approve")
        args = {"i": proposal["proposal"], "digest": proposal["digest"]}
        submit = sink.submit

        def expire(i, packet):
            receipt = submit(i, packet)
            self.now[0] += 6
            return receipt

        with patch.object(sink, "submit", expire):
            self.assertEqual(self.call("deliver", args)[0], 401)
        self.assertEqual(app.preview("p0", args["i"])["state"], "delivered")
        self.assertEqual(len(list(sink.root.iterdir())), 1)
        self.assertEqual(
            sink.lookup(args["i"]), app.one("SELECT terminal FROM proposals")[0]
        )

    def test_overlapping_change_cannot_renew_committed_response_fence(self):
        app = self.app
        before = app.create

        def create_then_revoke(*args, **kwargs):
            out = before(*args, **kwargs)
            # Model a second command on its own request thread.
            with ThreadPoolExecutor(1) as pool:
                pool.submit(
                    app.rule,
                    "p0",
                    out["doc"],
                    "p:p0",
                    "discover",
                    False,
                    None,
                    "revoke",
                ).result()
            return out

        with patch.object(app, "create", create_then_revoke):
            status, body = self.call(
                "create", dict(project="one", title="revoked", nonce="grant")
            )
        self.assertEqual(status, 409)
        self.assertNotIn("doc", body)

    def test_effect_uncertain_after_intent_stays_unknown(self):
        v = self.publish()
        app = self.app
        sink = self.server.sink = LocalFixtureSink(Path(self.tmp.name) / "other")
        with app.tx():
            app.db.execute("UPDATE auth SET expires=1001 WHERE person='p0'")
        p = app.propose("p0", self.d, v, "fixture:inbox", "test", "body", 1100, "new")
        app.approve("p0", p["proposal"], p["digest"], "yes")

        def lost(*args):
            self.now[0] = 1003
            raise TimeoutError()

        with patch.object(sink, "submit", lost):
            self.assertIn(
                self.call("deliver", dict(i=p["proposal"], digest=p["digest"]))[0],
                (401, 503),
            )
        self.assertEqual(app.preview("p0", p["proposal"])["state"], "unknown")
        self.assertRaises(Rejected, app.deliver, "p0", p["proposal"], p["digest"], sink)
        self.assertFalse(list(sink.root.iterdir()))
