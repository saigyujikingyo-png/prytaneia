"""Synthetic scope, source and recovery checks through Office and loopback HTTP."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import http.client
import os
from threading import Event

from central import Rejected, encode
from office_authority import Office, Offline
from office_documents import Sandbox
from office_files import sha
from office_storage import backup, restore, release_restore, MAX_FILE
from office_wedrive import (
    CHUNK,
    Download,
    Folder,
    Original,
    Reply,
    page_request,
    parse_page,
)
from qa_pipeline_inputs import CSV, page, listing, entry, scan_file, content
from test_prytaneia_coordination import CoordinationFixture


class DriveCase(CoordinationFixture):
    def setUp(self):
        super().setUp()
        self.desk = self.app.drive
        self.folder = Folder(
            "qa",
            "factory",
            self.sources["product"],
            "offer",
            "member1",
            "room",
            "folder",
            1,
        )
        self.feed = self.desk.authorize(self.tokens["qa"], self.folder, 1300)

    def scan(self, raw):
        s = self.desk.scan("qa", self.feed, self.nonce())["run"]
        self.desk.step("qa", s, reader=page(raw))
        return s

    def job(self, data=CSV):
        scan, pin = scan_file(self.app, "qa", self.feed, self.nonce(), data)
        self.scan_id, self.pin = scan, pin
        return self.desk.select("qa", self.feed, scan, pin, self.nonce())["run"]

    def ready(self):
        run = self.job()
        self.desk.step("qa", run, reader=content())
        item = self.desk.step("qa", run)["item"]
        self.desk.step("qa", run, reviewer=Sandbox())
        return run, item


class Catalog(DriveCase):
    def test_two_pages_are_atomic_and_bound_to_the_grant(self):
        s = self.desk.scan("qa", self.feed, "open")["run"]
        self.assertEqual(self.desk.scan("qa", self.feed, "open"), {"run": s})
        r = self.desk.step("qa", s, reader=page(listing(entry(), next_start=1)))
        self.assertEqual((r["state"], r["progress"]), ("page", 1))
        self.assertRaises(Rejected, self.desk.catalog, "qa", self.feed, s)
        self.assertRaises(Rejected, self.desk.scan, "qa", self.feed, "new")
        args = []

        def network(q):
            args.append(json.loads(q.arguments))
            return Reply(
                q.fingerprint,
                listing(entry(fileid="doc2", file_type=3)),
                1 if len(args) == 1 else 0,
            )

        r = self.desk.step("qa", s, reader=network)
        self.assertEqual((r["progress"], r["error"]), (1, "read-interrupted"))
        self.assertEqual(self.desk.step("qa", s, reader=network)["state"], "complete")
        self.assertEqual(
            args,
            [
                dict(
                    userid="member1",
                    spaceid="room",
                    fatherid="folder",
                    start=1,
                    sort_type=1,
                    limit=100,
                )
            ]
            * 2,
        )
        data = dict(feed=self.feed, scan=s)
        self.assertEqual(self.call("drive.catalog", data, "reader")[0], 404)
        status, reply = self.call("drive.catalog", data, "qa")
        self.assertEqual(status, 200)
        self.assertEqual([r["kind"] for r in reply["entries"]], ["file", "online"])
        online = reply["entries"][1]
        self.assertRaises(
            Rejected,
            self.desk.select,
            "qa",
            self.feed,
            s,
            Original("doc2", online["edition"], 1, sha(b"x")),
            self.nonce(),
        )
        self.assertRaises(Rejected, self.desk.catalog, "qa", self.feed, "unknown")

    def test_moving_directory_cannot_be_mistaken_for_a_complete_snapshot(self):
        s = self.desk.scan("qa", self.feed, "open")["run"]
        self.desk.step("qa", s, reader=page(listing(entry(), next_start=1)))
        self.assertRaises(
            Rejected,
            self.desk.step,
            "qa",
            s,
            reader=page(listing(entry(fileid="x"), entry())),
        )
        self.assertEqual(self.desk.status("qa", s)["state"], "blocked")
        self.assertEqual(self.app.one("SELECT count(*) FROM drive_entries")[0], 1)
        self.assertRaises(Rejected, self.desk.catalog, "qa", self.feed, s)
        fresh = self.scan(listing(entry()))
        self.assertRaises(Rejected, self.desk.catalog, "qa", self.feed, s)
        self.assertEqual(
            self.desk.catalog("qa", self.feed, fresh)["entries"][0]["remote"], "doc1"
        )

    def test_cross_folder_holes_truncation_duplicate_keys_and_provider_errors_fail(
        self,
    ):
        q = page_request(self.folder, "x", "0")
        raw = listing(entry())
        for body in (
            raw + b"\n" + raw,
            raw[:-1],
            b'{"extra":1e999,' + raw[1:],
            b'{"errcode":0,"errcode":0}',
            b"\xff",
            listing(entry(spaceid="wrong")),
            listing(entry(fatherid="wrong")),
            listing(entry(), next_start=3),
            listing(entry(), errcode=1),
            listing(entry(), has_more=0),
            listing(entry(), errcode=False),
            listing(entry(file_status=True)),
            listing(entry(file_type="2")),
            listing(entry(mtime=1.5)),
            listing(entry(file_size=-1)),
            listing(entry(), entry()),
            listing(entry(file_name="a\u0000b")),
            listing(next_start=1),
            listing(entry(), has_more=None),
        ):
            with self.subTest(body=body[:100]):
                self.assertRaises(Rejected, parse_page, q, Reply(q.fingerprint, body))
        self.assertRaises(Rejected, parse_page, q, Reply("other", raw))

    def test_cli_recent_is_discovery_only_and_filters_other_folders(self):
        folder = replace(self.folder, mode="recent")
        feed = self.desk.authorize(self.tokens["qa"], folder, 1300)
        s = self.desk.scan("qa", feed, "open")["run"]
        f = dict(
            id="doc1",
            type="file",
            space_id="room",
            folder_id="folder",
            file_name="test",
            file_size=4,
            update_time="2031-03-12 15:34:12",
        )
        raw = encode(
            dict(
                files=[f, dict(f, id="other", space_id="elsewhere")],
                has_more=True,
                next_cursor="next",
            )
        ).encode()
        self.desk.step("qa", s, reader=page(raw))
        self.desk.step("qa", s, reader=page(b'{"files":[],"has_more":false}'))
        output = self.desk.catalog("qa", feed, s)
        self.assertEqual(output["coverage"], "recent")
        (row,) = output["entries"]
        self.assertRaises(
            Rejected,
            self.desk.select,
            "qa",
            feed,
            s,
            Original("doc1", row["edition"], 4, sha(b"data")),
            self.nonce(),
        )
        self.assertIsNone(
            self.app.one("SELECT 1 FROM drive_entries WHERE remote='other'")
        )
        s = self.desk.scan("qa", feed, "another")["run"]
        self.desk.step("qa", s, reader=page(raw))
        self.assertRaises(Rejected, self.desk.step, "qa", s, reader=page(raw))

    def test_changed_revoked_and_unseen_have_distinct_semantics(self):
        run, item = self.ready()
        s = self.scan(listing(entry()))
        self.assertEqual(
            self.desk.catalog("qa", self.feed, s)["entries"][0]["delta"],
            "same_metadata",
        )
        self.assertEqual(
            self.desk.select("qa", self.feed, s, self.pin, self.nonce())["run"], run
        )
        s = self.scan(listing(entry(mtime=7)))
        self.assertEqual(
            self.desk.catalog("qa", self.feed, s)["entries"][0]["delta"], "changed"
        )
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        self.assertRaises(
            Rejected, self.desk.select, "qa", self.feed, s, self.pin, self.nonce()
        )
        run, item = self.ready()
        empty = self.scan(listing())
        page = self.desk.catalog("qa", self.feed, empty)
        self.assertEqual((page["entries"], page["not_seen"]), ([], 1))
        self.assertEqual(self.app.one("SELECT delta FROM drive_entries")[0], "not_seen")
        self.assertEqual(self.desk.status("qa", run)["state"], "retired")
        again = self.scan(listing(entry()))
        page = self.desk.catalog("qa", self.feed, again)
        self.assertEqual(
            (page["entries"][0]["delta"], page["not_seen"]), ("reappeared", 0)
        )
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        run, item = self.ready()
        s = self.scan(listing(entry(file_status=2)))
        self.assertEqual(
            self.desk.catalog("qa", self.feed, s)["entries"][0]["delta"], "removed"
        )
        self.assertRaises(Rejected, self.desk.report, "qa", run)

    def test_renewal_rotation_and_withdrawn_scope_never_revive(self):
        run, item = self.ready()
        self.desk.withdraw(self.feed)
        self.desk.withdraw(self.feed)
        self.assertRaises(
            Rejected, self.desk.authorize, self.tokens["qa"], self.folder, 1300
        )
        self.assertRaises(Rejected, self.desk.status, "qa", run)
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        self.feed = self.desk.authorize(
            self.tokens["qa"], replace(self.folder, generation=2), 1300
        )
        self.assertRaises(
            Rejected, self.desk.authorize, self.tokens["qa"], self.folder, 1300
        )
        new, item = self.ready()
        self.assertNotEqual(new, run)
        self.app.rotate_token("qa")
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        self.assertEqual(self.desk.expire(), 1)
        self.assertIsNone(self.app.one("SELECT 1 FROM workspaces"))

    def test_authority_version_and_expiry(self):
        self.assertRaises(
            Rejected, self.desk.authorize, self.tokens["lead"], self.folder, 1300
        )
        self.assertRaises(
            Rejected,
            self.desk.authorize,
            self.tokens["qa"],
            replace(self.folder, company="trader"),
            1300,
        )
        self.assertRaises(
            Rejected, self.desk.authorize, self.tokens["qa"], self.folder, 1301
        )
        run, item = self.ready()
        self.issue_source("product")
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        self.assertRaises(Rejected, self.desk.report, "qa", run)
        self.assertEqual(self.desk.expire(), 1)
        self.feed = self.desk.authorize(
            self.tokens["qa"], replace(self.folder, generation=2), 1300
        )
        run, item = self.ready()
        self.now[0] = 1300
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        self.assertEqual(self.desk.expire(), 1)


class Transfers(DriveCase):
    def test_recover_exact_manifest_for_each_pending_file_only_on_trusted_port(self):
        scan = self.scan(listing(entry(), entry(fileid="other", file_name="other.csv")))
        items = self.desk.catalog("qa", self.feed, scan)["entries"]
        jobs = {}
        for obj in items:
            body = CSV if obj["remote"] == "doc1" else CSV.replace(b"42,", b"99,")
            pin = Original(obj["remote"], obj["edition"], len(body), sha(body))
            job = self.desk.select("qa", self.feed, scan, pin, self.nonce())["run"]
            jobs[job] = pin
        listing_view = self.call("drive.mine", {}, "qa")[1]["items"]
        for item in listing_view:
            self.assertEqual(item["scan"], scan)
            if item["state"] == "read":
                run = item["run"]
                self.assertIsNone(item["original_sha256"])
                self.assertEqual(
                    self.desk.expected_original(self.tokens["qa"], run), jobs[run]
                )
                self.assertRaises(
                    Rejected, self.desk.expected_original, self.tokens["editor"], run
                )
                self.assertEqual(
                    self.call("drive.expected_original", {"run": run}, "qa")[0], 404
                )
                self.desk.cancel("qa", run, self.nonce())
                self.assertRaises(
                    Rejected, self.desk.expected_original, self.tokens["qa"], run
                )
        self.assertEqual(len(listing_view), 3)

    def test_bounded_chunks_backup_reopen_and_collection(self):
        b = b"x" * CHUNK + CSV
        job = self.job(b)
        r = self.desk.step("qa", job, reader=content(b))
        self.assertEqual((r["state"], r["progress"]), ("read", CHUNK))
        self.assertEqual(self.app.workspace("qa"), [])
        for p in self.app.store.objects.iterdir():
            os.utime(p, (0, 0))
        self.assertEqual(self.app.collect_orphans(60), 0)
        source = self.root.parent / "backup"
        target = self.root.parent / "restore"
        pin = backup(self.app, source)
        restore(source, target, pin)
        release_restore(target, source, pin)
        office = Office(target, Offline(), 0, clock=lambda: self.now[0])
        try:
            self.assertRaises(Rejected, office.drive.status, "qa", job)
            self.assertRaises(
                Rejected, office.drive.expected_original, self.tokens["qa"], job
            )
            office.drive.authorize(self.tokens["qa"], self.folder, 1300)
            self.assertEqual(
                office.drive.expected_original(self.tokens["qa"], job), self.pin
            )
            offsets = []

            def tail(q):
                offsets.append(json.loads(q.arguments)["offset"])
                return content(b)(q)

            office.drive.step("qa", job, reader=tail)
            item = office.drive.step("qa", job)["item"]
            self.assertEqual(offsets, [CHUNK])
            self.assertEqual(office.workspace_get("qa", item), b)
            self.assertIsNone(office.one("SELECT 1 FROM drive_parts"))
        finally:
            office.stop()

    def test_reject_short_reads_then_limit_retries(self):
        job = self.job()
        for i in range(1, 4):
            r = self.desk.step("qa", job, reader=content(CSV[:-1]))
            self.assertEqual(r["progress"], 0)
            self.assertEqual(r["step_attempts"], i)
        self.assertEqual(r["state"], "blocked")
        self.desk.step("qa", job, reader=lambda _: self.fail("replayed failed job"))

    def test_bad_hash_same_size_no_publication(self):
        job = self.job()
        self.desk.step("qa", job, reader=content(b"!" * len(CSV)))
        self.assertRaises(Rejected, self.desk.step, "qa", job)
        self.assertEqual(self.desk.status("qa", job)["state"], "blocked")
        self.assertFalse(self.app.workspace("qa"))
        self.assertIsNone(self.app.one("SELECT 1 FROM drive_parts"))

    def test_same_hint_new_independent_hash_retires_old(self):
        old, item = self.ready()
        newer = self.desk.select(
            "qa",
            self.feed,
            self.scan_id,
            replace(self.pin, sha256=sha(b"!" * len(CSV))),
            "next",
        )
        self.assertNotEqual(old, newer["run"])
        self.assertRaises(Rejected, self.app.workspace_get, "qa", item)
        self.assertRaises(Rejected, self.desk.report, "qa", old)

    def test_scoped_download_receipt_and_restricted_file_name(self):
        source = self.root.parent / "approved"
        source.mkdir(mode=0o700)
        path = source / "order.csv"
        path.write_bytes(CSV)
        job = self.job()

        def download(name, body):
            return Download(
                self.app.store,
                self.folder,
                self.pin,
                source,
                name,
                encode(body).encode(),
                exit_code=0,
            )

        receipt = dict(file_path=str(path), size=len(CSV))
        self.assertRaises(
            Rejected, download, "order.csv", dict(receipt, file_path="/bad")
        )
        self.assertRaises(Rejected, download, "order.csv", dict(receipt, size=True))
        self.assertRaises(Rejected, download, "../order.csv", receipt)
        linked = source / "other.csv"
        linked.symlink_to(path)
        self.desk.step(
            "qa",
            job,
            reader=download("other.csv", dict(receipt, file_path=str(linked))),
        )
        self.assertFalse(self.app.workspace("qa"))
        self.desk.step("qa", job, reader=download("order.csv", receipt))
        item = self.desk.step("qa", job)["item"]
        self.assertEqual(self.app.workspace_get("qa", item), CSV)

    def test_http_scope_read_only_and_no_escape_to_draft(self):
        job, item = self.ready()
        for op, data in (
            ("drive.report", {"run": job}),
            ("drive.status", {"run": job}),
            ("space.get", {"item": item}),
        ):
            self.assertEqual(self.call(op, data, "qa")[0], 200)
            self.assertEqual(self.call(op, data, "lead")[0], 404)
        self.assertEqual(self.call("drive.select", {}, "qa")[0], 404)
        self.assertEqual(
            self.call("drive.report", dict(run=job, actor="qa"), "lead")[0], 400
        )
        self.assertEqual(self.call("drive.mine", {}, "lead")[1]["items"], [])
        self.assertRaises(
            Rejected,
            self.app.workspace_draft,
            "qa",
            item,
            self.sources["product"],
            self.heads["product"],
            "draft",
        )
        self.assertRaises(Rejected, self.desk.cancel, "lead", job, "forged")
        self.app.workspace_clear("qa", item, "clear")
        self.assertRaises(Rejected, self.desk.report, "qa", job)
        self.assertEqual(self.desk.status("qa", job)["state"], "cancelled")

    def test_withdrawal_stops_the_current_binary_reply(self):
        body = b"synthetic" * 6000
        run = self.job(body)
        item = self.desk.resume("qa", run, reader=content(body))["item"]

        def withdraw_after_first(sent):
            if sent:
                self.server.before_chunk = None
                self.desk.withdraw(self.feed)

        self.server.before_chunk = withdraw_after_first
        with self.assertRaises(http.client.IncompleteRead) as caught:
            self.call("space.get", {"item": item, "binary": True}, "qa")
        self.assertEqual(caught.exception.partial, body[:16384])
        self.assertEqual(self.call("space.get", {"item": item}, "qa")[0], 404)

    def test_one_parser_does_not_block_or_consume_other_jobs(self):
        s = self.desk.scan("qa", self.feed, "begin")["run"]
        rows = [entry(fileid=i, file_name=i + ".docx") for i in ("doc1", "doc2")]
        self.desk.step("qa", s, reader=page(listing(*rows)))
        waiting = []
        for row in self.desk.catalog("qa", self.feed, s)["entries"]:
            pin = Original(row["remote"], row["edition"], len(CSV), sha(CSV))
            run = self.desk.select("qa", self.feed, s, pin, self.nonce())["run"]
            self.desk.resume("qa", run, reader=content())
            waiting.append(run)
        start, finish = Event(), Event()

        class Blocked:
            @staticmethod
            def inspect(source):
                start.set()
                finish.wait(4)
                return dict(flags=["test_only"])

        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.desk.step, "qa", waiting[0], reviewer=Blocked())
            self.assertTrue(start.wait(3))
            try:
                with self.assertRaises(Rejected) as e:
                    self.desk.step("qa", waiting[1], reviewer=Blocked())
                self.assertEqual(e.exception.status, 429)
                self.assertEqual(self.desk.status("qa", waiting[1])["step_attempts"], 0)
                for path in self.app.store.staging.iterdir():
                    os.utime(path, (0, 0))
                self.assertEqual(self.app.collect_orphans(60), 0)
                self.desk.cancel("qa", waiting[0], "cancel-first")
            finally:
                finish.set()
            self.assertRaises(Rejected, first.result)
        self.assertFalse(list(self.app.store.staging.iterdir()))
        self.assertRaises(Rejected, self.desk.report, "qa", waiting[0])
        self.assertEqual(
            self.desk.step("qa", waiting[1], reviewer=Blocked())["state"], "complete"
        )

    def test_block_inflight_after_local_or_owner_withdrawal(self):
        task = self.job()
        a, b = Event(), Event()

        def reader(q):
            a.set()
            b.wait(4)
            return content()(q)

        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.desk.step, "qa", task, reader=reader)
            self.assertTrue(a.wait(3))
            try:
                self.assertRaises(Rejected, self.desk.step, "qa", task, reader=reader)
                self.desk.withdraw(self.feed)
                self.desk.authorize(
                    self.tokens["qa"], replace(self.folder, generation=2), 1300
                )
            finally:
                b.set()
            self.assertRaises(Rejected, future.result)
        self.assertFalse(self.app.workspace("qa"))
        self.assertIsNone(self.app.one("SELECT 1 FROM drive_parts"))

    def test_permission_error_is_terminal_and_credential_never_persisted(self):
        job = self.job()

        def reader(_):
            raise PermissionError()

        self.assertRaises(Rejected, self.desk.step, "qa", job, reader=reader)
        self.assertRaises(Rejected, self.desk.status, "qa", job)
        self.assertNotIn(self.tokens["qa"], "\n".join(self.app.db.iterdump()))

    def test_lost_after_claim_does_not_start_reader(self):
        job = self.job()

        def closed(point):
            if point == "drive-after-claim":
                self.desk.cancel("qa", job, "cancel")

        self.app.fault = closed
        self.assertRaises(
            Rejected, self.desk.step, "qa", job, reader=lambda _: self.fail("late read")
        )
        self.assertEqual(self.desk.status("qa", job)["state"], "cancelled")

    def test_already_closed_receipt_cannot_reopen_or_affect_a_fresh_selection(self):
        scan, pin = scan_file(self.app, "qa", self.feed, self.nonce())
        old = self.desk.select("qa", self.feed, scan, pin, "same")["run"]
        self.assertEqual(
            self.call("drive.cancel", dict(run=old, nonce="discard"), "qa")[0], 200
        )
        fresh = self.desk.select("qa", self.feed, scan, pin, "fresh")["run"]
        self.assertRaises(
            Rejected, self.desk.select, "qa", self.feed, scan, pin, "same"
        )
        self.assertEqual(self.desk.status("qa", fresh)["state"], "read")

    def test_expired_before_checkpoint_leaves_no_part(self):
        job = self.job()

        def changed(point):
            if point == "drive-before-checkpoint":
                self.now[0] = 1300

        self.app.fault = changed
        self.assertRaises(Rejected, self.desk.step, "qa", job, reader=content())
        self.assertIsNone(self.app.one("SELECT 1 FROM drive_parts"))

    def test_zero_and_oversize_keep_inventory_but_cannot_select(self):
        for n in (0, MAX_FILE + 1):
            s = self.scan(listing(entry(file_size=n)))
            row = self.desk.catalog("qa", self.feed, s)["entries"][0]
            self.assertRaises(
                Rejected,
                self.desk.select,
                "qa",
                self.feed,
                s,
                Original("doc1", row["edition"], n, "a" * 64),
                self.nonce(),
            )
