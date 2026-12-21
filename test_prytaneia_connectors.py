"""Real TLS loopback only. No account, external service, GPU or credentials."""

from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import unittest

from central import Rejected, encode
from office_authority import Office, Offline
from office_connectors import Inventory, WeDrive
from office_documents import Sandbox
from office_https import MAX_JSON, destination, origin
from office_wedrive import CHUNK
from qa_pipeline_inputs import ITEM, CSV, entry, listing, preview
from qa_provider import Providers, Response, certificate
from qa_workweek import apply, initialize, directory, select, delegate, role


class ConnectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = tempfile.TemporaryDirectory()
        cls.addClassCleanup(base.cleanup)
        cls.tls = certificate(Path(base.name) / "tls")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1000.0
        self.a = Office(
            self.root / "data", Offline(), workers=0, clock=lambda: self.now
        )
        self.addCleanup(self.a.stop)
        self.client, self.source, self.version, self.target = initialize(self.a)
        self.token = self.client.tokens["qa"]
        self.feed, self.scan = directory(self.a, self.token, self.source, "member1")
        self.p = Providers()
        self.services = self.p.serve(self.tls)
        self.services.__enter__()
        self.addCleanup(self.services.__exit__, None, None, None)

    def advance(self, run, **kwargs):
        return self.p.drive.resume(self.a, self.token, run, **kwargs)

    def file(self, content=CSV):
        self.p.data = content
        self.advance(self.scan)
        return select(self.a, "qa", self.feed, self.scan, content)

    def available(self):
        job = self.file()
        self.advance(job, reviewer=Sandbox())
        self.a.set_field(
            "qa", self.source, "stock.required", self.version, "42", 0, "confirmed"
        )
        scope = delegate(self.a, self.token, self.source, self.target)
        return self.a, self.token, scope, job, ITEM

    def test_joint_authorization_and_inventory(self):
        args = self.available()
        report = self.p.inventory.check(*args)
        self.assertEqual(report["comparison"], "conflict")
        self.assertIsNone(report["anchor"])
        self.assertEqual(report["data"]["quantity"], "9")
        self.assertEqual(self.p.calls, ["catalog", "download", "bytes", "inventory"])
        self.assertEqual(
            [x.operation for x in self.p.issues],
            [
                "wedrive/file_list",
                "wedrive/file_download",
                "inventory/availability/preview",
            ],
        )
        self.assertTrue(
            all(
                x.team == "quality"
                and x.person == "qa"
                and x.subject == "member1"
                and x.audience == self.p.api
                and x.revision > 0
                for x in self.p.issues
            )
        )
        with self.assertRaises(Rejected):
            self.p.inventory.check(*args)
        self.assertEqual(len(self.p.calls), 4)
        dump = "\n".join(self.a.db.iterdump())
        for value in (
            *self.p.grants,
            "synthetic-only",
            "once=synthetic",
            "private-A",
            "LOT-12",
        ):
            self.assertNotIn(value, dump)

    def test_paging_and_chunked_transfer(self):
        calls = []

        def pages():
            calls.append(len(calls))
            if len(calls) == 1:
                return Response(
                    listing(entry(file_type=1, fileid="dir"), next_start=1),
                    chunked=True,
                )
            return Response(listing(entry()), chunked=True)

        self.p.overrides = {
            "catalog": pages,
            "bytes": lambda: Response(CSV, chunked=True),
        }
        job = self.file()
        state = self.advance(job, reviewer=Sandbox())
        self.assertEqual(state["state"], "complete")
        self.assertEqual(self.a.workspace_get("qa", state["item"]), CSV)
        self.assertEqual(self.p.calls, ["catalog", "catalog", "download", "bytes"])

    def test_changed_data_cannot_resume_partial_download(self):
        data = b"ab" * CHUNK + b"+"
        job = self.file(data)
        self.assertEqual(self.advance(job, limit=1)["progress"], CHUNK)
        self.p.data = b"z" + data[1:]
        with self.assertRaises(Rejected):
            self.advance(job)
        self.assertEqual(self.a.drive.status("qa", job)["state"], "blocked")
        self.assertIsNone(self.a.one("SELECT 1 FROM drive_parts WHERE run=?", (job,)))

    def test_continue_after_connection_lost_no_automatic_retry(self):
        data = b"ab" * CHUNK + b"end"
        job = self.file(data)
        self.p.overrides["bytes"] = lambda: Response(data, truncate=CHUNK)
        partial = self.advance(job)
        self.assertEqual(partial["progress"], CHUNK)
        self.assertEqual(partial["error"], "read-interrupted")
        self.assertEqual(self.p.calls.count("bytes"), 1)
        self.p.overrides.clear()
        result = self.advance(job)
        self.assertEqual(result["state"], "inspect")
        self.assertEqual(self.p.calls.count("bytes"), 2)
        self.assertEqual(self.a.workspace_get("qa", result["item"]), data)

    def test_reject_implicit_or_misdirected_endpoints(self):
        for server in (
            "http://files.invalid",
            "https://files.invalid/",
            "https://a:b@files.invalid",
            "https://files.invalid:0",
            "https://files.invalid:80808",
            "https://FILES.invalid",
            "https://files..invalid",
            "https://files.invalid/?room=abc",
            "https://..",
            None,
        ):
            with self.subTest(server=server), self.assertRaises(Rejected):
                origin(server)
        approved = ("https://files.invalid",)
        for url in (
            "https://files.invalid",
            "https://files.invalid:444/file",
            "https://files.invalid@attacker.invalid/file",
            "https://files.invalid.example/a",
            "https://files.invalid//a",
            "https://files.invalid/a#x",
            "https://files.invalid/a\n",
            "https://files.invalid/a\\z",
            "https://files.invalid/x ü",
            None,
        ):
            with self.subTest(url=url), self.assertRaises(Rejected):
                destination(url, approved)
        for downloads in ([], [self.p.api], ["https://files.invalid"]):
            with self.assertRaises(Rejected):
                WeDrive(self.p.issue, downloads=downloads, api=self.p.api)
        with self.assertRaises(Rejected):
            WeDrive(self.p.issue, downloads=approved, api="https://arbitrary.invalid")
        self.assertEqual(self.p.calls, [])

    def test_bad_download_metadata_does_not_contact_file_service(self):
        for field, value in (
            ("download_url", self.p.api + "/hidden"),
            ("cookie_value", "secret; second=other"),
            ("cookie_name", "c\r\nX-Other: A"),
            ("cookie_value", None),
            ("download_url", self.p.files + ".example/foo"),
        ):
            with self.subTest(field=field):
                self.p.reset_calls()
                job = self.file()
                old = self.p.payload[field]
                self.p.payload[field] = value
                with self.assertRaises(Rejected):
                    self.advance(job)
                self.p.payload[field] = old
                self.assertEqual(self.p.calls, ["catalog", "download"])
                self.assertEqual(self.a.drive.status("qa", job)["state"], "blocked")
                self.feed, self.scan = directory(
                    self.a,
                    self.token,
                    self.source,
                    "member1",
                    generation=self.a.checkpoint() + 1,
                )

    def test_refuse_untrusted_certificate(self):
        outsider = certificate(self.root / "wrong")[0]
        client = WeDrive(
            self.p.issue, api=self.p.api, downloads=[self.p.files], ca_file=outsider
        )
        self.assertEqual(
            client.resume(self.a, self.token, self.scan)["error"], "read-interrupted"
        )
        self.assertFalse(self.p.calls)

    def test_bounded_pages_and_fail_closed_http(self):
        for bad in (
            Response(listing(), 307, {"Location": self.p.files + "/forbidden"}),
            Response(listing(), headers={"Content-Length": str(len(listing()))}),
            Response(listing(), headers={"Transfer-Encoding": "chunked"}),
            Response(listing(), headers={"Content-Encoding": "gzip"}),
            Response(listing(), headers={"Content-Range": "bytes 1-2/3"}),
            Response(listing(), status=206),
            Response(b"x" * (MAX_JSON + 1)),
            Response(b"y" * (MAX_JSON + 1), chunked=True),
            Response(b'{"errcode":0,"errcode":0}'),
            Response(listing(errcode=True)),
        ):
            with self.subTest(case=bad.status, size=len(bad.body)):
                self.p.overrides["catalog"] = lambda: bad
                self.p.reset_calls()
                with self.assertRaises(Rejected):
                    self.advance(self.scan)
                self.assertEqual(self.p.calls, ["catalog"])
                self.assertEqual(
                    self.a.drive.status("qa", self.scan)["state"], "blocked"
                )
                self.feed, self.scan = directory(
                    self.a,
                    self.token,
                    self.source,
                    "member1",
                    generation=self.a.checkpoint() + 1,
                )

    def test_owner_denies_after_permission_or_session_change(self):
        with self.assertRaises(Rejected):
            directory(self.a, self.token, self.source, "other", 2)
        self.p.overrides["catalog"] = lambda: Response(b"redacted", 403)
        with self.assertRaises(Rejected) as denied:
            self.advance(self.scan)
        self.assertEqual(denied.exception.status, 403)
        self.assertNotIn("redacted", str(denied.exception))
        self.assertEqual(self.p.calls, ["catalog"])
        self.p.overrides.clear()
        with self.assertRaises(Rejected):
            self.advance(self.scan)
        self.feed, self.scan = directory(self.a, self.token, self.source, "member1", 2)
        self.a.rotate_token("qa")
        with self.assertRaises(Rejected):
            self.advance(self.scan)
        self.assertEqual(self.p.calls, ["catalog"])

    def test_grant_must_match_actor_and_read(self):
        for change in (
            dict(expires=999),
            dict(expires=9999),
            dict(live=lambda: False),
            dict(fingerprint="0" * 64),
            dict(credential="secret\r\nMore"),
            dict(credential=None),
        ):
            with self.subTest(change=list(change)):
                self.p.drive.issue = lambda req: replace(self.p.issue(req), **change)
                with self.assertRaises(Rejected) as denied:
                    self.advance(self.scan)
                self.assertEqual(denied.exception.status, 403)
                self.assertFalse(self.p.calls)
                self.assertNotIn("secret", str(denied.exception))
                self.feed, self.scan = directory(
                    self.a,
                    self.token,
                    self.source,
                    "member1",
                    generation=self.a.checkpoint() + 1,
                )

    def test_redirect_and_oversize_binary_publish_nothing(self):
        for bad in (
            Response(CSV + b"x"),
            Response(CSV + b"x", chunked=True),
            Response(b"", 302, {"Location": self.p.api}),
            Response(b"!" * len(CSV)),
        ):
            with self.subTest(size=len(bad.body)):
                self.p.reset_calls()
                job = self.file()
                self.p.overrides["bytes"] = lambda: bad
                with self.assertRaises(Rejected):
                    self.advance(job)
                self.assertEqual(self.p.calls, ["catalog", "download", "bytes"])
                self.assertIsNone(self.a.drive.status("qa", job)["item"])
                self.feed, self.scan = directory(
                    self.a,
                    self.token,
                    self.source,
                    "member1",
                    generation=self.a.checkpoint() + 1,
                )

    def test_provider_lease_revoked_during_download(self):
        job = self.file()

        def lose():
            self.p.live = False
            return Response(CSV)

        self.p.overrides["bytes"] = lose
        with self.assertRaises(Rejected) as denied:
            self.advance(job)
        self.assertEqual(denied.exception.status, 403)
        self.assertIsNotNone(
            self.a.one("SELECT revoked FROM drive_feeds WHERE id=?", (self.feed,))[0]
        )
        self.assertFalse(self.a.one("SELECT 1 FROM drive_parts"))
        self.assertFalse(self.a.one("SELECT 1 FROM workspaces"))

    def _handover_during(self, operation, read):
        arrived, resume = threading.Event(), threading.Event()

        def delayed():
            arrived.set()
            if not resume.wait(8):
                raise AssertionError("Office writer blocked by TLS client")
            return Response(CSV if operation == "bytes" else encode(preview()).encode())

        self.p.overrides[operation] = delayed
        outcomes = []

        def worker():
            try:
                outcomes.append(read())
            except Exception as exc:
                outcomes.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(arrived.wait(5))
            apply(
                self.a,
                [
                    dict(
                        person="qa",
                        active=False,
                        projects=[],
                        teams=[],
                        sources=[],
                        retain=[],
                    ),
                    role("planner", "member2"),
                ],
                "transition",
            )
        finally:
            resume.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], Rejected)
        self.assertFalse(self.a.one("SELECT 1 FROM drive_parts"))
        self.assertFalse(self.a.one("SELECT 1 FROM workspaces"))
        self.assertFalse(
            self.a.one("SELECT 1 FROM tool_audit WHERE op='erp.inventory.preview'")
        )
        self.assertFalse(self.a.erp._facts)

    def test_transfer_during_download(self):
        job = self.file()
        self._handover_during("bytes", lambda: self.advance(job))
        self.assertEqual(
            self.a.one("SELECT state FROM drive_runs WHERE id=?", (job,))[0], "retired"
        )

    def test_transfer_during_inventory(self):
        args = self.available()
        self._handover_during("inventory", lambda: self.p.inventory.check(*args))

    def test_unproven_preview_consumes_once_without_fact(self):
        args = self.available()

        def read(witness, scope):
            client = Inventory(self.p.issue, witness, api=self.p.api, ca_file=self.p.ca)
            with self.assertRaises(Rejected):
                client.check(self.a, self.token, scope, args[3], ITEM)
            self.assertNotIn(scope, self.a.erp._grants)
            self.assertNotIn(scope, self.a.erp._facts)

        desk = self.a.erp._grants[args[2]].workspace
        read(lambda *_: None, args[2])
        for change in (
            dict(response_sha256="0" * 64),
            dict(revision=0),
            dict(fingerprint="1" * 64),
            dict(valid_until=999),
            dict(valid_until=9999),
        ):
            scope = delegate(self.a, self.token, self.source, self.target, desk=desk)
            read(lambda r, h: replace(self.p.witness(r, h), **change), scope)
        self.assertFalse(
            self.a.one("SELECT 1 FROM tool_audit WHERE op='erp.inventory.preview'")
        )

    def test_erp_role_missing_zero_upstream_reads(self):
        apply(
            self.a,
            [
                dict(
                    role("qa", "member1", keep=[self.source]),
                    sources=[
                        dict(team="quality", provider="wedrive", subject="member1")
                    ],
                )
            ],
            "drive-only",
        )
        self.token = self.a.rotate_token("qa")
        self.feed, self.scan = directory(self.a, self.token, self.source, "member1", 2)
        args = self.available()
        with self.assertRaises(Rejected):
            self.p.inventory.check(*args)
        self.assertNotIn("inventory", self.p.calls)
        self.assertNotIn(args[2], self.a.erp._grants)

    def test_credential_failure_stays_private(self):
        def issuer(_):
            raise RuntimeError("synthetic-private-token")

        self.p.drive.issue = issuer
        with self.assertRaises(Rejected) as failure:
            self.advance(self.scan)
        self.assertNotIn("synthetic-private-token", str(failure.exception))
        self.assertNotIn("synthetic-private-token", "\n".join(self.a.db.iterdump()))
        self.assertFalse(self.p.calls)

    def test_recheck_after_credential_lookup_and_before_delivery(self):
        def issuer(read):
            lease = self.p.issue(read)
            self.a.rotate_token("qa")
            return lease

        self.p.drive.issue = issuer
        with self.assertRaises(Rejected):
            self.advance(self.scan)
        self.assertFalse(self.p.calls)

    def test_inventory_cannot_return_after_owner_revocation(self):
        args = self.available()

        def witness(req, digest):
            self.p.live = False
            return self.p.witness(req, digest)

        self.p.inventory.witness = witness
        with self.assertRaises(Rejected) as denied:
            self.p.inventory.check(*args)
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(self.p.calls.count("inventory"), 1)
        self.assertNotIn(args[2], self.a.erp._grants)
        self.assertFalse(
            self.a.one("SELECT 1 FROM tool_audit WHERE op='erp.inventory.preview'")
        )
