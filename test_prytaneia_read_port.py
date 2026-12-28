"""Exercise the employee and host protocols against synthetic HTTPS services."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
import socket
import threading
from unittest.mock import patch

from central import Rejected, encode
from office_connectors import WeDrive
from office_revocation import private_channel, receive
from office_read_port import ReadPort
from office_files import sha
from office_identity import Workspaces
from office_wedrive import CHUNK
from qa_pipeline_inputs import CSV, ITEM, entry, listing, page
from qa_provider import Response
from qa_workweek import apply, delegate, directory, role, select
from test_prytaneia_enterprise import Team

EXCHANGE = "/oauth2/token"
EVIDENCE = "/prytaneia/evidence"


@contextmanager
def supervisor():
    owner, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with owner, private_channel(child.detach()) as channel:
        owner.settimeout(2)

        def deliver(spaces, notice):
            raw = encode(notice).encode()
            if owner.send(raw) != len(raw):
                raise AssertionError("notice truncated")
            receive(channel, spaces)
            if json.loads(owner.recv(512)) != {
                "processed": True,
                "notice_sha256": sha(raw),
            }:
                raise AssertionError("unbound receipt")

        yield deliver


class ReadTests(Team):
    def setUp(self):
        super().setUp()
        self.ref = self.open()
        self.host = self.spaces.for_host(self.ref)
        self.feed, self.scan = self.directory()

    def directory(self, generation=1):
        return directory(self.app, self.host.token, self.source, "member1", generation)

    def file(self):
        handle = self.port.offer(self.ref, self.scan)
        self.api("workspace.read", job=handle)
        return select(self.app, "qa", self.feed, self.scan, self.t.data)

    def preview(self):
        run = self.file()
        handle = self.port.offer(self.ref, run)
        self.api("workspace.read", job=handle)
        self.api(
            "field.set",
            doc=self.source,
            topic="stock.required",
            version=self.version,
            value="42",
            expected=0,
        )
        scope = delegate(self.app, self.host.token, self.source, self.target)
        return run, scope

    def test_closed_by_default_and_no_origin_aliases(self):
        with self.assertRaises(ValueError):
            ReadPort(self.spaces, downloads=[self.t.files], inventory_api=self.t.erp)
        for target in (self.t.owner, self.t.files, self.t.api):
            other = Workspaces(self.app, self.spaces.issuer)
            with self.assertRaises(ValueError):
                ReadPort(
                    other,
                    downloads=[self.t.files],
                    inventory_api=target,
                    drive_api=self.t.api,
                )
            self.assertIsNone(other.reads)
        self.assertEqual(self.api("workspace.jobs"), dict(jobs=[]))
        self.api("workspace.read", 404, job=self.scan)
        self.assertEqual(self.t.exchanges, [])

    def test_revoked_pending_login_leaves_no_new_owner_work(self):
        handle = self.port.offer(self.ref, self.scan)
        self.assertIn(handle, self.port._pending)
        self.revoke()
        self.assertFalse(self.port._pending)
        self.client.tokens["qa"] = self.t.credential(self.app)
        self.open()
        self.api("workspace.read", 404, job=handle)
        self.assertFalse(self.t.exchanges)

    def test_fresh_offer_after_trusted_host_advanced_scan(self):
        first = self.port.offer(self.ref, self.scan)
        self.app.drive.step(
            "qa",
            self.scan,
            reader=page(listing(entry(fileid="sub", file_type=1), next_start=1)),
        )
        current = self.port.offer(self.ref, self.scan)
        self.assertNotEqual(first, current)
        self.assertEqual(
            [s["job"] for s in self.api("workspace.jobs")["jobs"]], [current]
        )
        self.api("workspace.read", 404, job=first)
        self.assertFalse(self.t.exchanges)

    def test_no_success_ack_after_owner_cancels_completed_read(self):
        run = self.file()
        handle = self.port.offer(self.ref, run)
        saved = self.port.guard

        def cancel(session, result):
            self.app.drive.cancel(session.person, run, "stop-completed")
            return saved(session, result)

        with patch.object(self.port, "guard", side_effect=cancel):
            self.api("workspace.read", 409, job=handle)
        self.assertEqual(self.api("drive.status", run=run)["state"], "cancelled")
        self.assertFalse(self.app.one("SELECT 1 FROM workspaces WHERE owner='qa'"))

    def test_scoped_control_notices_are_idempotent_and_cannot_issue(self):
        run, scope = self.preview()
        with self.assertRaises(Rejected):
            self.port.offer(self.ref, run, scope=scope, item=ITEM, steps=2)
        handle = self.port.offer(self.ref, run, scope=scope, item=ITEM)
        self.assertEqual(self.api("workspace.read", job=handle)["steps"], 1)
        with supervisor() as retire:
            for _ in range(2):
                retire(self.spaces, dict(inventory_scope=scope))
            self.api("erp.check", 404, scope=scope)
            self.assertEqual(
                self.api("drive.report", run=run)["original_sha256"], sha(CSV)
            )
            for _ in range(2):
                retire(self.spaces, dict(drive_feed=self.feed))
            self.api("drive.report", 404, run=run)
            self.api("me")
            retire(self.spaces, dict(issuer=self.t.owner, jti=self.claims["jti"]))
            self.api("me", 401)
        self.assertEqual(self.count("workspace-close"), 1)
        self.assertEqual(self.count("drive-revoke"), 1)
        self.assertEqual(self.t.calls, ["catalog", "download", "bytes", "inventory"])

    def test_partial_offer_can_finish_review_without_another_network_read(self):
        for budget in (True, 0, 257, 1.5):
            with self.assertRaises(Rejected):
                self.port.offer(self.ref, self.scan, steps=budget)
        run = self.file()
        handle = self.port.offer(self.ref, run, steps=2)
        self.api("workspace.read", job=handle)
        self.assertEqual(self.api("drive.status", run=run)["state"], "inspect")
        job = self.port.offer(self.ref, run)
        self.assertEqual(self.api("workspace.jobs")["jobs"][0]["steps"], 1)
        result = self.api("workspace.read", job=job)
        self.assertEqual(result["steps"], 1)
        self.assertEqual(self.api("drive.status", run=run)["state"], "complete")
        self.assertEqual(self.t.calls, ["catalog", "download", "bytes"])
        self.assertEqual(len(self.t.exchanges), 2)

    def test_withdraw_during_checkpointed_resume(self):
        self.t.data = b"a" * CHUNK + b"next"
        run = self.file()
        self.api("workspace.read", job=self.port.offer(self.ref, run, steps=1))
        state = self.api("drive.status", run=run)
        self.assertEqual(state["progress"], CHUNK)
        self.assertIsNone(state["item"])
        self.assertEqual(
            self.app.one("SELECT bytes FROM drive_parts WHERE run=?", (run,))[0], CHUNK
        )
        with supervisor() as retire:

            def resume():
                retire(self.spaces, dict(drive_feed=self.feed))
                return Response(self.t.data)

            self.t.overrides["bytes"] = resume
            self.api("workspace.read", 403, job=self.port.offer(self.ref, run))
        self.assertFalse(self.app.one("SELECT 1 FROM drive_parts WHERE run=?", (run,)))
        self.assertFalse(self.app.one("SELECT 1 FROM workspaces WHERE owner='qa'"))
        self.assertEqual(
            self.t.calls, ["catalog", "download", "bytes", "download", "bytes"]
        )

    def test_only_original_session_and_simple_handle_accepted(self):
        handle = self.port.offer(self.ref, self.scan)
        self.assertEqual(handle, self.port.offer(self.ref, self.scan))
        for fields in (
            {"operation": "drive.scan"},
            {"subject": "member1"},
            {"actor": "qa"},
            {"company": "factory"},
            {"url": self.t.api},
            {"scope": "read"},
            {"api": self.t.api},
            {"run": self.scan},
            {"limit": 64},
        ):
            self.api("workspace.read", 400, job=handle, **fields)
        self.client.tokens["qa"] = self.t.credential(self.app)
        alt = self.open()
        self.assertNotEqual(alt, self.ref)
        self.assertFalse(self.api("workspace.jobs")["jobs"])
        with self.assertRaises(Rejected):
            self.port.offer(alt, self.scan)
        self.api("workspace.read", 404, job=handle)
        self.api("drive.status", 404, run=self.scan)
        self.assertEqual(self.t.exchanges, [])
        self.client.tokens["qa"] = self.tok
        self.api("workspace.read", job=handle)
        self.api("workspace.read", 404, job=handle)
        self.assertEqual(self.t.calls, ["catalog"])

    def test_scope_lost_while_issuer_replies_prevents_business_call(self):
        def withdraw(reply):
            self.app.drive.withdraw(self.feed)
            return reply

        self.t.hooks[EXCHANGE] = withdraw
        self.api("workspace.read", 403, job=self.port.offer(self.ref, self.scan))
        self.assertEqual(self.t.calls, [])
        self.api("drive.status", 404, run=self.scan)
        self.assertFalse(self.app.drive.busy)

    def test_client_credential_is_never_used_after_staff_transfer(self):
        def transfer(reply):
            apply(self.app, [role("qa", "replacement", keep=[self.source])], "change")
            return reply

        self.t.hooks[EXCHANGE] = transfer
        self.api("workspace.read", 401, job=self.port.offer(self.ref, self.scan))
        self.assertEqual(self.t.calls, [])
        self.api("me", 401)
        self.assertEqual(self.count("drive-complete"), 0)
        self.assertEqual(self.count("drive-revoke"), 1)

    def test_cancelled_and_expired_offers_never_start(self):
        handle = self.port.offer(self.ref, self.scan)
        self.app.drive.withdraw(self.feed)
        self.assertFalse(self.api("workspace.jobs")["jobs"])
        self.api("workspace.read", 404, job=handle)
        _, scan = self.directory(2)
        handle = self.port.offer(self.ref, scan)
        self.now += 900
        self.api("workspace.read", 404, job=handle)
        self.assertFalse(self.t.exchanges)

    def test_only_one_caller_can_claim_pending_job(self):
        entered = threading.Event()
        resume = threading.Event()

        def wait(reply):
            entered.set()
            if not resume.wait(timeout=4):
                raise TimeoutError
            return reply

        self.t.hooks[EXCHANGE] = wait
        handle = self.port.offer(self.ref, self.scan)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.api, "workspace.read", job=handle)
            try:
                self.assertTrue(entered.wait(3))
                self.api("workspace.read", 404, job=handle)
                self.assertFalse(self.api("workspace.jobs")["jobs"])
            finally:
                resume.set()
            self.assertEqual(first.result()["job"], handle)
        self.assertEqual(self.t.calls, ["catalog"])

    def test_offer_cannot_switch_to_a_different_page_after_validation(self):
        def newer(*args, **kwargs):
            self.app.drive.step(
                "qa",
                self.scan,
                reader=page(listing(entry(fileid="sub", file_type=1), next_start=1)),
            )
            return WeDrive(*args, **kwargs)

        handle = self.port.offer(self.ref, self.scan)
        with patch("office_read_port.WeDrive", side_effect=newer):
            self.api("workspace.read", 409, job=handle)
        self.assertFalse(self.t.exchanges)
        self.assertEqual(self.api("drive.status", run=self.scan)["progress"], 1)

    def test_exchange_shape_and_resource_checked_before_transfer(self):
        for i, wrong in enumerate(
            (
                {"access_token": self.tok},
                {"access_token": "blank space"},
                {"scope": "drive.all"},
                {"token_type": "other"},
                {"issued_token_type": "refresh"},
                {"resource": self.t.erp},
                {"expires_in": 0},
                {"expires_in": 61},
                {"expires_in": True},
                {"attempt": "prior"},
                {"request_sha256": "0" * 64},
                {"session": "other"},
                {"refresh_token": "disallowed"},
            ),
            start=2,
        ):
            with self.subTest(wrong=list(wrong)):
                self.t.hooks[EXCHANGE] = lambda reply, x=wrong: reply | x
                _, scan = self.directory(i)
                handle = self.port.offer(self.ref, scan)
                result = self.api("workspace.read", 403, job=handle)
                self.assertNotIn(self.tok, str(result))
                self.assertFalse(self.t.calls)
        self.assertEqual(len(self.t.exchanges), 13)
        self.assertEqual(self.count("drive-complete"), 0)

    def test_decline_and_temporary_loss_have_different_recovery(self):
        handle = self.port.offer(self.ref, self.scan)
        self.t.hooks[EXCHANGE] = lambda _: Response(b"busy", 503)
        self.api("workspace.read", 503, job=handle)
        self.api("workspace.read", 404, job=handle)
        self.assertEqual(
            self.api("drive.status", run=self.scan)["error"], "read-interrupted"
        )
        self.assertFalse(self.t.calls)
        self.t.hooks.clear()
        second = self.port.offer(self.ref, self.scan)
        self.assertNotEqual(second, handle)
        self.api("workspace.read", job=second)
        self.assertEqual(self.t.calls, ["catalog"])

    def test_catalogue_must_still_have_lease_at_commit(self):
        def expire(point):
            if point == "drive-before-checkpoint":
                self.now += 31

        self.app.fault = expire
        self.api("workspace.read", 403, job=self.port.offer(self.ref, self.scan))
        self.assertFalse(self.app.one("SELECT 1 FROM drive_pages"))
        self.assertEqual(self.count("drive-complete"), 0)
        self.assertEqual(self.count("drive-revoke"), 1)

    def test_lost_right_during_stream_retires_entire_feed(self):
        self.t.data = b"a" * CHUNK + b"next"
        run = self.file()
        handle = self.port.offer(self.ref, run)

        def stream():
            yield self.t.data[: CHUNK // 2]
            self.app.drive.withdraw(self.feed)
            yield self.t.data[CHUNK // 2 :]

        self.t.overrides["bytes"] = lambda: Response(
            b"", stream=(len(self.t.data), stream())
        )
        self.api("workspace.read", 403, job=handle)
        self.assertFalse(self.app.one("SELECT 1 FROM drive_parts WHERE run=?", (run,)))
        self.assertFalse(self.app.one("SELECT 1 FROM workspaces WHERE owner='qa'"))
        self.assertEqual(self.t.calls, ["catalog", "download", "bytes"])

    def test_source_withdrawal_between_lease_and_current_read(self):
        from office_connectors import _DriveRead

        run = self.file()
        handle = self.port.offer(self.ref, run)
        current = _DriveRead._current
        triggered = []

        def after_lease(reader):
            if reader.lease is not None and reader.stream is not None and not triggered:
                triggered.append(True)
                self.app.drive.withdraw(self.feed)
            return current(reader)

        with patch.object(_DriveRead, "_current", after_lease):
            self.api("workspace.read", 403, job=handle)
        self.assertEqual(triggered, [True])
        self.assertFalse(self.app.one("SELECT 1 FROM drive_parts WHERE run=?", (run,)))
        self.assertFalse(self.app.one("SELECT 1 FROM workspaces WHERE owner='qa'"))
        self.api("workspace.read", 404, job=handle)
        self.assertEqual(self.t.calls, ["catalog", "download", "bytes"])

    def test_inventory_proof_and_source_lease_both_required(self):
        run, first = self.preview()
        desk = self.app.erp._grants[first].workspace
        for i, delta in enumerate(
            (
                {"attempt": "previous"},
                {"session": "other"},
                {"response_sha256": "9" * 64},
                {"request_sha256": "9" * 64},
                {"valid_until": self.now + 60},
                {"valid_until": self.now},
                {"revision": False},
                {"revision": 0},
                {"unexpected": True},
            )
        ):
            with self.subTest(delta=list(delta)):
                self.t.hooks[EVIDENCE] = lambda reply, d=delta: reply | d
                scope = (
                    first
                    if i == 0
                    else delegate(
                        self.app, self.host.token, self.source, self.target, desk=desk
                    )
                )
                handle = self.port.offer(self.ref, run, scope=scope, item=ITEM)
                self.api(
                    "workspace.read", 502 if "valid_until" in delta else 403, job=handle
                )
                self.api("erp.check", 404, scope=scope)
                self.assertNotIn(scope, self.app.erp._grants)
        self.assertFalse(
            self.app.one("SELECT 1 FROM tool_audit WHERE op='erp.inventory.preview'")
        )
        self.assertEqual(self.t.endpoints.count(EVIDENCE), 9)

    def test_source_withdrawal_during_inventory_evidence(self):
        run, scope = self.preview()

        def withdraw(observation):
            self.app.erp.revoke(scope)
            return observation

        self.t.hooks[EVIDENCE] = withdraw
        self.api(
            "workspace.read",
            403,
            job=self.port.offer(self.ref, run, scope=scope, item=ITEM),
        )
        self.api("erp.check", 404, scope=scope)
        self.assertFalse(
            self.app.one("SELECT 1 FROM tool_audit WHERE op='erp.inventory.preview'")
        )
        self.assertEqual(self.t.calls, ["catalog", "download", "bytes", "inventory"])

    def test_wrong_catalog_and_explicit_owner_revoke(self):
        run, scope = self.preview()
        with self.assertRaises(Rejected):
            self.port.offer(
                self.ref, run, scope=scope, item=replace(ITEM, warehouse="another")
            )
        job = self.port.offer(self.ref, run, scope=scope, item=ITEM)
        self.api("workspace.read", job=job)
        self.assertEqual(self.api("erp.check", scope=scope)["comparison"], "conflict")
        self.app.erp.revoke(scope)
        self.api("erp.check", 404, scope=scope)
        self.assertEqual(self.api("drive.report", run=run)["original_sha256"], sha(CSV))
        self.revoke()
        self.assertFalse(self.app.one("SELECT 1 FROM workspaces WHERE owner='qa'"))
        self.assertNotIn(self.feed, self.app.drive.bound)
        self.assertFalse(self.app.erp._workspaces)
        self.client.tokens["qa"] = self.t.credential(self.app)
        self.open()
        self.api("drive.report", 404, run=run)
