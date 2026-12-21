"""Authenticated single-file transfers against private synthetic stores."""

import base64

from test_alpha_files import remove_release_schema
import http.client
import io
import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from central import Rejected
from office_authority import Office, Offline
from office_storage import MAX_FILE, backup, release_restore, restore
from test_prytaneia_sessions import HttpFixture


def metadata(params):
    return base64.urlsafe_b64encode(json.dumps(params).encode()).decode()


class TransferTests(HttpFixture):
    def make(self):
        return Office(self.root, engine=Offline(), workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.body = (b"sample\x00x" * 262144) + b"!"
        self.params = dict(doc=self.d, parent=None, source="订单.bin", nonce="v1")
        self.personal = dict(title="budget", ttl=240, nonce="m1")

    def connection(self):
        return http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=12
        )

    def start(self, op, fields, length, person="p0", meta=None):
        conn = self.connection()
        conn.putrequest("POST", "/api/" + op)
        conn.putheader("Authorization", "Bearer " + self.tokens[person])
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(length))
        for encoded in [metadata(fields)] if meta is None else meta:
            conn.putheader("Prytaneia-Metadata", encoded)
        conn.endheaders()
        return conn

    def upload(self, op, fields, person="p0", body=None):
        body = self.body if body is None else body
        with closing(self.start(op, fields, len(body), person)) as c:
            try:
                c.send(body)
            except BrokenPipeError:
                # A header rejection can precede the rest of the upload.
                pass
            response = c.getresponse()
            return response.status, json.loads(response.read())

    def fetch(self, op, fields, person="p0"):
        with closing(self.connection()) as c:
            c.request(
                "POST",
                "/api/" + op,
                json.dumps(fields),
                {
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self.tokens[person],
                },
            )
            r = c.getresponse()
            return r.status, r.getheader("Content-Type"), r.read()

    def test_limit_and_existing_json_contract(self):
        self.assertEqual(MAX_FILE, 250 * 1024 * 1024)
        status, one = self.upload("draft", self.params, body=b"same")
        self.assertEqual(status, 200, one)
        self.assertEqual(
            self.call("draft", dict(self.params, body="c2FtZQ==")), (200, one)
        )
        self.assertEqual(self.upload("draft", self.params, body=b"other")[0], 409)

    def test_both_planes_transfer_without_whole_file_materialization(self):
        with patch.object(
            self.app.store, "read", side_effect=AssertionError("buffered")
        ):
            status, receipt = self.upload("draft", self.params)
            self.assertEqual(status, 200, receipt)
            v = receipt["draft"]
            self.app.review("p0", self.d, v, "ok")
            formal = self.app.publish("p0", self.d, v, None, "go")["version"]
            self.assertEqual(
                self.fetch("download", {"doc": self.d}),
                (200, "application/octet-stream", self.body),
            )
            self.assertEqual(self.call("read", {"doc": self.d})[0], 413)
            status, result = self.upload("space.put", self.personal)
            self.assertEqual(status, 200, result)
            item = result["item"]
            self.assertEqual(self.app.workspace("p0")[0]["size"], len(self.body))
            self.assertEqual(self.call("space.get", {"item": item})[0], 413)
            self.assertEqual(
                self.fetch("space.get", {"item": item, "binary": True}),
                (200, "application/octet-stream", self.body),
            )
            self.assertEqual(
                self.fetch("space.get", {"item": item, "binary": True}, "p1")[0], 404
            )
            copy = self.app.workspace_draft("p0", item, self.d, formal, "copy")["draft"]
            self.app.workspace_clear("p0", item, "clear")
            self.assertEqual(
                self.fetch("download", {"doc": self.d, "v": copy})[2], self.body
            )
        self.assertEqual(len(list(self.app.store.objects.iterdir())), 1)

    def test_prebody_limits_and_metadata(self):
        for op, params, length, meta, status in [
            ("draft", self.params, 262144001, None, 413),
            ("space.put", self.personal, 262144001, None, 413),
            ("draft", self.params, 10, [], 400),
            ("draft", self.params, 10, ["?"], 400),
            ("draft", self.params, 10, [metadata(self.params)] * 2, 400),
            ("draft", dict(self.params, actor="p1"), 10, None, 400),
            ("draft", dict(self.params, body="eA=="), 10, None, 400),
            ("health", {}, 10, None, 415),
        ]:
            with (
                self.subTest(op=op, status=status),
                closing(self.start(op, params, length, meta=meta)) as c,
            ):
                self.assertEqual(c.getresponse().status, status)
        self.assertFalse(list(self.app.store.staging.iterdir()))
        self.assertIsNone(self.app.one("SELECT 1 FROM versions"))

    def test_damage_on_disk_is_rejected_before_headers_and_between_blocks(self):
        v = self.publish(self.body)
        path = self.app.store.path(self.app.version("p0", self.d, v)["blob"])

        def change(pos):
            if pos == 0:
                self.server.before_chunk = None
                with open(path, "r+b") as f:
                    f.seek(512 * 1024)
                    f.write(b"X")

        self.server.before_chunk = change
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.fetch("download", {"doc": self.d})
        self.assertEqual(err.exception.partial, self.body[: 512 * 1024])
        self.assertEqual(self.call("download", {"doc": self.d})[0], 503)

    def test_own_download_ignores_unrelated_write_but_not_a_regrant(self):
        self.publish(self.body)
        self.right("g:team", "download")

        def other(pos):
            if pos:
                self.server.before_chunk = None
                self.app.create("p2", "one", "Unrelated", "other")

        self.server.before_chunk = other
        self.assertEqual(self.fetch("download", {"doc": self.d}, "p1")[2], self.body)

        def regrant(pos):
            if pos:
                self.server.before_chunk = None
                for active in (False, True):
                    self.app.membership("local-operator", "p1", "team", active)

        self.server.before_chunk = regrant
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.fetch("download", {"doc": self.d}, "p1")
        self.assertEqual(err.exception.partial, self.body[:16384])
        self.assertEqual(self.fetch("download", {"doc": self.d}, "p1")[2], self.body)

    def test_owner_expiry_and_cleanup_mid_transfer_stop_remaining_bytes(self):
        item = self.upload("space.put", self.personal)[1]["item"]

        def expire(pos):
            if pos:
                self.server.before_chunk = None
                self.now[0] += self.personal["ttl"]
                self.app.clean_workspace()

        self.server.before_chunk = expire
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.fetch("space.get", {"item": item, "binary": True})
        self.assertEqual(err.exception.partial, self.body[:16384])
        self.assertIsNone(self.app.one("SELECT 1 FROM workspace_objects"))
        self.assertEqual(self.app.workspace("p0"), [])

    def test_formal_download_stops_at_expiry_without_a_database_change(self):
        self.publish(self.body)
        self.right("p:p1", "download", expires=self.now[0] + 1)

        def expire(pos):
            if pos:
                self.server.before_chunk = None
                self.now[0] += 1

        self.server.before_chunk = expire
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.fetch("download", {"doc": self.d}, "p1")
        self.assertEqual(err.exception.partial, self.body[:16384])

    def test_same_bytes_published_as_new_head_do_not_rebind_an_open_download(self):
        version = self.publish(self.body)

        def publish_again(pos):
            if pos:
                self.server.before_chunk = None
                self.publish(self.body, version)

        self.server.before_chunk = publish_again
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.fetch("download", {"doc": self.d})
        self.assertEqual(err.exception.partial, self.body[:16384])

    def test_binary_stream_unchanged_object_does_not_repeat_full_acl_per_chunk(self):
        self.publish(self.body)
        with patch.object(self.app, "attachment", wraps=self.app.attachment) as check:
            self.assertEqual(self.fetch("download", {"doc": self.d})[2], self.body)
        self.assertEqual(check.call_count, 1)

    def test_incomplete_upload_keeps_no_reference_or_staging(self):
        import socket

        for op, params in (("space.put", self.personal), ("draft", self.params)):
            with closing(self.start(op, params, len(self.body))) as conn:
                conn.send(self.body[:-7])
                conn.sock.shutdown(socket.SHUT_WR)
                self.assertEqual(conn.getresponse().status, 400)
            self.assertFalse(list(self.app.store.staging.iterdir()))
        self.assertFalse(list(self.app.store.objects.iterdir()))
        self.assertIsNone(self.app.one("SELECT 1 FROM workspaces"))
        self.assertIsNone(self.app.one("SELECT 1 FROM versions"))
        self.assertIsNone(self.app.one("SELECT 1 FROM receipts WHERE nonce='m1'"))

    def test_a_slow_upload_cannot_hold_the_object_writer_or_lose_its_staging(self):
        app = self.app
        ready, finish = threading.Event(), threading.Event()

        class Slow(io.BytesIO):
            def read(stream, n):
                if not stream.tell():
                    ready.set()
                    if not finish.wait(5):
                        raise TimeoutError("staging interrupted")
                return super().read(n)

        with ThreadPoolExecutor(2) as pool:
            job = pool.submit(
                app.draft, "p0", self.d, Slow(self.body), None, "s", "slow"
            )
            try:
                self.assertTrue(ready.wait(3))
                active = next(app.store.staging.iterdir())
                os.utime(active, (0, 0))
                self.assertEqual(pool.submit(app.collect_orphans, 60).result(2), 0)
                self.assertTrue(active.exists())
                self.assertTrue(
                    pool.submit(
                        app.draft, "p0", self.d, io.BytesIO(b"first"), None, "s", "fast"
                    ).result(2)["draft"]
                )
            finally:
                finish.set()
            self.assertTrue(job.result(3)["draft"])
        self.assertFalse(app.store.active_staging)

    def test_authority_change_during_personal_upload_prevents_rebinding(self):
        v = self.publish()
        task = self.app.follow_field("p0", self.d, "ship", None, 120, 3, "notice")[
            "task"
        ]
        event = self.app.set_field("p0", self.d, "ship", v, "Mon", 0, "mon")["event"]
        original = self.app.store.install

        def change(upload):
            stored = original(upload)
            self.app.set_field("p0", self.d, "ship", v, "Tue", event, "tue")
            return stored

        with patch.object(self.app.store, "install", change):
            self.assertEqual(
                self.upload("space.put", dict(self.personal, task=task))[0], 409
            )
        self.assertEqual(self.app.workspace("p0"), [])
        self.assertIsNone(self.app.one("SELECT 1 FROM workspace_objects"))

    def test_private_object_retention_backup_and_collection(self):
        app = self.app
        item = self.upload("space.put", self.personal)[1]["item"]
        path = next(app.store.objects.iterdir())
        os.utime(path, (0, 0))
        self.assertEqual(app.collect_orphans(60), 0)
        with patch.object(app.store, "read", side_effect=AssertionError("buffered")):
            pin = backup(app, self.root.parent / "backup")
        restored = self.root.parent / "copy"
        restore(self.root.parent / "backup", restored, pin)
        release_restore(restored, self.root.parent / "backup", pin)
        reader = Office(
            restored, engine=Offline(), workers=0, clock=lambda: self.now[0]
        )
        try:
            self.assertEqual(reader.workspace_get("p0", item), self.body)
            self.assertRaises(Rejected, reader.workspace_get, "p1", item)
        finally:
            reader.stop()
        self.app.workspace_clear("p0", item, self.nonce())
        self.assertEqual(app.collect_orphans(60), 1)

    def test_v2_ledger_migrates_without_rewriting_old_item(self):
        base = self.root.parent / "legacy"
        legacy = Office(base, engine=Offline(), workers=0)
        try:
            legacy.seed(["user"], {"test": ["user"]})
            item = legacy.workspace_put("user", "sample", b"previous", 600, "v2")[
                "item"
            ]
        finally:
            legacy.stop()
        with closing(sqlite3.connect(base / "ledger.sqlite")) as db, db:
            remove_release_schema(db)
            db.execute("DROP TABLE workspace_objects")
            db.execute("PRAGMA user_version=2")
        migrated = Office(base, engine=Offline(), workers=0)
        try:
            self.assertEqual(migrated.one("PRAGMA user_version")[0], 13)
            self.assertEqual(migrated.workspace_get("user", item), b"previous")
            self.assertEqual(migrated.workspace("user")[0]["size"], 8)
        finally:
            migrated.stop()
        with closing(sqlite3.connect(base / "ledger.pre-v3.sqlite")) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(
                old.execute(
                    "SELECT name FROM sqlite_master WHERE name='workspace_objects'"
                ).fetchone()
            )

    def test_workspace_quota_counts_repeated_content_and_inline_bytes(self):
        with patch("office_tools.MAX_WORKSPACE", len(self.body) + 4):
            saved = self.upload("space.put", self.personal)[1]
            self.assertEqual(self.upload("space.put", self.personal), (200, saved))
            self.assertEqual(
                self.upload("space.put", dict(self.personal, nonce="m2"))[0], 429
            )
            self.app.workspace_put("p0", "inline", b"four", 120, "tiny")
            self.assertRaises(
                Rejected, self.app.workspace_put, "p0", "over", b"x", 60, "other"
            )
            self.assertEqual(len(self.app.workspace("p0")), 2)
            self.assertEqual(len(list(self.app.store.objects.iterdir())), 1)

    def test_rejected_large_objects_do_not_consume_shared_capacity(self):
        with patch("office_tools.MAX_WORKSPACE", len(self.body) - 1):
            self.assertEqual(self.upload("space.put", self.personal)[0], 429)
        self.assertFalse(list(self.app.store.objects.iterdir()))
        self.publish(b"head")
        self.assertEqual(self.upload("draft", self.params)[0], 409)
        self.assertEqual(
            [p.read_bytes() for p in self.app.store.objects.iterdir()], [b"head"]
        )

    def test_lost_commit_reply_does_not_discard_a_live_object(self):
        def lost(point):
            if point == "after_commit":
                raise RuntimeError("response lost")

        with patch.object(self.app, "fault", lost):
            self.assertEqual(self.upload("space.put", self.personal)[0], 503)
        self.assertEqual(len(list(self.app.store.objects.iterdir())), 1)
        item = self.upload("space.put", self.personal)[1]["item"]
        self.assertEqual(self.app.workspace_get("p0", item), self.body)
        self.assertEqual(len(self.app.workspace("p0")), 1)

    def test_workspace_retry_after_clear_cannot_restore_deleted_bytes(self):
        receipt = self.upload("space.put", self.personal)[1]
        self.app.workspace_clear("p0", receipt["item"], "clear")
        for path in self.app.store.objects.iterdir():
            os.utime(path, (0, 0))
        self.assertEqual(self.app.collect_orphans(60), 1)
        self.assertEqual(self.upload("space.put", self.personal), (200, receipt))
        self.assertEqual(self.app.workspace("p0"), [])
        self.assertFalse(list(self.app.store.objects.iterdir()))

    def test_concurrent_teammates_do_not_break_upload_receipts(self):
        def unrelated(pos):
            self.server.before_chunk = None
            self.app.create("p2", "one", "Other", self.nonce())

        for op, fields in (("draft", self.params), ("space.put", self.personal)):
            with self.subTest(op=op):
                self.server.before_chunk = unrelated
                self.assertEqual(self.upload(op, fields)[0], 200)

    def test_large_content_keeps_separate_tool_and_effect_budgets(self):
        v = self.publish(self.body)
        t = self.app.watch("p0", self.d, "summary", "latest", None, [], 100, 2, "w")[
            "task"
        ]
        with patch.object(
            self.app.store, "read", side_effect=AssertionError("buffered")
        ):
            self.assertEqual(
                self.call(
                    "batch",
                    {
                        "task": t,
                        "intent": "read",
                        "expires": self.now[0] + 50,
                        "calls": [{"tool": "read", "args": {"doc": self.d}}],
                    },
                )[0],
                413,
            )
            self.assertEqual(
                self.call("search", {"project": "one", "query": "sample"}), (200, [])
            )
            self.assertEqual(
                self.call("search", {"project": "one", "query": "Budget"})[1][0]["id"],
                self.d,
            )
            self.assertEqual(
                self.call(
                    "propose",
                    {
                        "doc": self.d,
                        "v": v,
                        "dest": "fixture:inbox",
                        "body": "hello",
                        "purpose": "synthetic",
                        "expiry": self.now[0] + 50,
                        "nonce": "preview",
                    },
                )[0],
                413,
            )
        self.assertIsNone(self.app.one("SELECT 1 FROM proposals"))
        self.assertIsNone(self.app.one("SELECT 1 FROM tool_audit"))

    def test_selected_import_checks_bytes_of_staged_large_file(self):
        root = self.root.parent / "approved"
        root.mkdir(mode=0o700)
        path = root / "selected.bin"
        path.write_bytes(self.body)
        manifest = self.app.inventory(root, path.name)
        path.write_bytes(self.body[:-1] + b"?")
        self.assertRaises(
            Rejected, self.app.import_fixture, "p0", root, path.name, "i", manifest
        )
        self.assertFalse(list(self.app.store.objects.iterdir()))
        path.write_bytes(self.body)
        item = self.app.import_fixture("p0", root, path.name, "i", manifest)["item"]
        self.assertEqual(self.app.workspace_get("p0", item), self.body)

    def test_unsupported_workspace_flag_and_invalid_inline_budget(self):
        for flag in ("true", 1, None):
            self.assertEqual(
                self.call("space.get", {"item": "dummy", "binary": flag})[0], 400
            )
        over = base64.b64encode(self.body).decode()
        self.assertEqual(self.call("draft", dict(self.params, body=over))[0], 413)
        self.assertEqual(self.call("space.put", dict(self.personal, body=over))[0], 413)
        self.assertFalse(list(self.app.store.objects.iterdir()))

    def test_inflight_draft_cannot_cross_edit_regrant(self):
        self.right("p:p1", "edit")
        install = self.app.store.install

        grants = []

        def revoke_and_restore(staged):
            result = install(staged)
            # Use the grantor's own HTTP request and commit guard.
            for active in (False, True):
                status, _ = self.call(
                    "grant",
                    dict(
                        doc=self.d,
                        whom="p:p1",
                        action="edit",
                        active=active,
                        expires=None,
                        nonce=self.nonce(),
                    ),
                )
                grants.append(status)
            return result

        with patch.object(self.app.store, "install", revoke_and_restore):
            self.assertEqual(self.upload("draft", self.params, "p1")[0], 409)
        self.assertEqual(grants, [200, 200])
        self.assertFalse(list(self.app.store.objects.iterdir()))
        self.assertIsNone(self.app.one("SELECT 1 FROM versions"))
        self.assertEqual(self.upload("draft", self.params, "p1")[0], 200)

    def test_large_workspace_draft_keeps_the_task_basis_after_private_cleanup(self):
        a = self.app
        v = self.publish()
        task = a.follow_field("p0", self.d, "eta", None, 60, 2, "t")["task"]
        event = a.set_field("p0", self.d, "eta", v, "Wed", 0, "e")["event"]
        item = self.upload("space.put", dict(self.personal, task=task))[1]["item"]
        draft = a.workspace_draft("p0", item, self.d, v, "promote")["draft"]
        a.workspace_clear("p0", item, "erase")
        a.review("p0", self.d, draft, "review")
        params = {"doc": self.d, "v": draft}
        self.assertEqual(self.fetch("download", params)[2], self.body)
        a.set_field("p0", self.d, "eta", v, "Fri", event, "revise")
        self.assertEqual(self.call("download", params)[0], 404)
        self.assertRaises(Rejected, a.publish, "p0", self.d, draft, v, "publish")
        self.assertEqual(a.one("SELECT head FROM docs WHERE id=?", (self.d,))[0], v)

    def test_short_raw_upload_and_json_replay_use_the_same_workspace_nonce(self):
        for i, body in enumerate((b"", b"hello", self.body[: 2 << 20])):
            personal = dict(self.personal, nonce="inline" + str(i))
            status, saved = self.upload("space.put", personal, body=body)
            self.assertEqual(status, 200)
            args = dict(personal, body=base64.b64encode(body).decode())
            self.assertEqual(self.call("space.put", args), (200, saved))
            self.assertEqual(self.fetch("space.get", dict(saved, binary=True))[2], body)
            self.assertEqual(self.call("space.get", saved)[1]["base64"], args["body"])

    def test_v2_upgrade_refuses_an_incomplete_basis_before_schema_bump(self):
        base = self.root.parent / "damaged"
        legacy = Office(base, engine=Offline(), workers=0)
        legacy.stop()
        path = base / "ledger.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            remove_release_schema(db)
            db.execute("DROP TABLE workspace_objects")
            db.execute("DROP TABLE draft_basis")
            db.execute("PRAGMA user_version=2")
        with self.assertRaises(sqlite3.OperationalError):
            Office(base, engine=Offline(), workers=0)
        with closing(sqlite3.connect(path)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(
                old.execute(
                    "SELECT name FROM sqlite_master WHERE name='workspace_objects'"
                ).fetchone()
            )
