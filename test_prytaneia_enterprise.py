"""Synthetic private issuer, real HTTPS and HTTP, one local Office writer."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from central import Rejected, encode
from office_authority import Office, Offline
from office_identity import Issuer, Workspaces
from office_revocation import private_channel, receive
from office_security import Gateway
from office_storage import backup, release_restore, restore
from office_web import Server
from qa_coordination import Client
from qa_enterprise import Tenant, enroll, workplace
from qa_provider import Response, certificate
from qa_workweek import apply, role

INSPECT = "/oauth2/introspect"


class Team(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = tempfile.TemporaryDirectory()
        cls.addClassCleanup(base.cleanup)
        cls.tls = certificate(Path(base.name) / "issuer")

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.now = 1000.0
        self.app = Office(
            self.root / "service", Offline(), workers=0, clock=lambda: self.now
        )
        stack.callback(self.app.stop)
        self.local, self.source, self.version, self.target = enroll(self.app)
        self.t = stack.enter_context(
            Tenant().serve(self.tls, self.app.now, self.source)
        )
        self.tok = self.t.credential(self.app)
        self.claims = self.t.tokens[self.tok]
        self.client = Client(
            {"qa": self.tok, "lead": self.t.credential(self.app, "lead")}
        )
        self.spaces, self.port, self.server = stack.enter_context(
            workplace(self.app, self.t, self.client)
        )

    def api(self, op, status=200, **fields):
        return self.client.call("qa", op, status, **fields)

    def open(self):
        return self.api("workspace.open")["session"]

    def revoke(self):
        self.spaces.revoke(self.t.owner, self.claims["jti"])

    def count(self, kind):
        with self.app.cv:
            return self.app.one("SELECT count(*) FROM changes WHERE kind=?", (kind,))[0]


class EntryTests(Team):
    def test_opt_in_only_and_host_binding(self):
        with self.assertRaises(ValueError):
            Server(0, self.app, gateway=Gateway(b"x" * 32), workspaces=self.spaces)
        with self.assertRaises(ValueError):
            Server(0, None, workspaces=self.spaces)
        with self.assertRaises(Rejected):
            self.server.principal(self.local.tokens["qa"])
        self.api("me", 401)
        self.api("workspace.open", 400, actor="lead")
        self.api("workspace.open", 400, session="another")
        ref = self.open()
        live = self.spaces.for_host(ref)
        self.client.tokens["qa"] = self.local.tokens["qa"]
        self.api("workspace.open", 401)
        self.client.tokens["qa"] = live.token
        self.api("workspace.open", 401)
        with Server(0, self.app) as local:
            self.assertEqual(local.principal(self.local.tokens["qa"]), "qa")
            with self.assertRaises(Rejected):
                local.principal(live.token)

    def test_reads_exact_private_file(self):
        file = self.root / "config.json"
        file.write_text(encode(self.t.config()))
        file.chmod(0o600)
        self.assertEqual(Issuer.load(file).issuer, self.t.owner)
        file.chmod(0o640)
        with self.assertRaises(ValueError):
            Issuer.load(file)
        file.chmod(0o600)
        link = self.root / "alias"
        link.symlink_to(file)
        with self.assertRaises(OSError):
            Issuer.load(link)
        for override in [
            dict(issuer="http://127.0.0.1"),
            dict(issuer=self.t.owner + "/tenant"),
            dict(issuer=self.t.owner + "/oauth2/introspect?x=1"),
            dict(client_secret="short"),
            dict(application="test-server"),
            dict(subjects=dict(a="qa", b="qa")),
            dict(subjects=dict(a="local-operator")),
            dict(subjects={}),
            dict(unknown=True),
        ]:
            file.write_text(encode(self.t.config() | override))
            with self.assertRaises(ValueError) as result:
                Issuer.load(file)
            self.assertNotIn(self.t.secret, str(result.exception))
        file.write_bytes(b'{"issuer":"a","issuer":"b"}')
        with self.assertRaises(ValueError):
            Issuer.load(file)

    def test_private_supervisor_only_accepts_strict_negative_packets(self):
        with self.assertRaises(ValueError), private_channel(2):
            self.fail()
        left, right = socket.socketpair()
        with left, self.assertRaises(ValueError), private_channel(right.detach()):
            self.fail()
        self.open()
        for raw in (
            b'{"grant":true}',
            b'{"drive_feed":1}',
            b'{"inventory_scope":false}',
            b'{"issuer":"https://example.invalid","jti":"wrong"}',
            b'{"drive_feed":"x","drive_feed":"y"}',
            b'{"drive_feed":"x","inventory_scope":"y"}',
            b" " * 4097,
            b'{"issuer":',
        ):
            owner, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with owner, private_channel(child.detach()) as channel:
                self.assertEqual(owner.send(raw), len(raw))
                with self.assertRaises(ConnectionError):
                    receive(channel, self.spaces)
                owner.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    owner.recv(512)
        self.assertEqual(self.count("workspace-close"), 0)
        self.assertFalse(self.t.calls)

    def test_fenced_owner_while_waiting_for_login_response(self):
        def cut(result):
            self.spaces.fence()
            return result

        self.t.hooks[INSPECT] = cut
        self.api("workspace.open", 503)
        self.assertEqual(self.count("workspace-open"), 0)
        self.t.hooks.clear()
        self.api("workspace.open", 503)

    def test_only_json_from_the_owner_can_admit_or_retire(self):
        self.open()
        for content in ("text/plain", "application/json; charset=latin-1", None):
            h = {"Content-Type": content} if content else {}
            self.t.hooks[INSPECT] = lambda _, headers=h: Response(
                b'{"active":false}', headers=headers
            )
            self.api("me", 503)
        self.t.hooks.clear()
        self.assertEqual(self.count("workspace-close"), 0)
        self.api("me")

    def test_entire_claim_profile(self):
        original = self.claims.copy()
        for key in original:
            self.t.tokens[self.tok] = {k: v for k, v in original.items() if k != key}
            self.api("workspace.open", 401)
        for delta in [
            {"active": 1},
            {"sub": "SSO-qa"},
            {"sub": "qa", "email": "qa"},
            {"aud": ["urn:test:office", "other"]},
            {"aud": "other"},
            {"scope": "prytaneia.workspace write"},
            {"scope": "write"},
            {"staff_revision": True},
            {"staff_revision": original["staff_revision"] + 1},
            {"token_type": "ID"},
            {"client_id": "other"},
            {"iss": self.t.owner + "/"},
            {"jti": ""},
            {"jti": 17},
            {"exp": 1000},
            {"exp": 40000},
            {"iat": True},
            {"iat": 1001},
            {"exp": 1100.0},
            {"nbf": 1001},
            {"nbf": False},
        ]:
            with self.subTest(fields=list(delta)):
                self.t.tokens[self.tok] = original | delta
                self.api("workspace.open", 401)
        self.assertEqual(self.count("workspace-open"), 0)
        self.t.tokens[self.tok] = original | dict(aud=["urn:test:office"], email="lead")
        self.open()
        self.assertEqual(self.api("me")["principal"], "qa")

    def test_inactive_and_outage_differ_no_positive_cache(self):
        self.open()
        for invalid in [
            Response(b"", 503),
            Response(b"", 302, {"Location": self.t.api}),
            Response(b'{"active":true,"active":false}'),
            Response(b'{"active":true,"sub":"broken"'),
            Response(b"*" * 16385),
        ]:
            self.t.hooks[INSPECT] = lambda _, value=invalid: value
            self.api("me", 503)
        self.t.hooks.clear()
        self.api("me")
        self.assertFalse(self.t.calls)
        self.claims["active"] = False
        self.api("me", 401)
        self.claims["active"] = True
        self.api("workspace.open", 401)
        self.assertEqual(self.count("workspace-close"), 1)

    def test_idempotent_admission_and_no_subject_reassignment_under_same_jti(self):
        ref = self.open()
        self.assertEqual(self.open(), ref)
        self.assertEqual(self.count("workspace-open"), 1)
        self.claims["sub"] = "sso-lead"
        self.claims["staff_revision"] = self.app.staff.state("lead")["revision"]
        self.api("workspace.open", 409)
        self.api("me", 401)
        self.assertEqual(self.count("workspace-open"), 1)

    def test_current_backup_keeps_the_retirement_and_rejects_older_copy(self):
        self.open()
        old, current = self.root / "old", self.root / "current"
        stale, fresh = self.root / "stale-copy", self.root / "current-copy"
        old_pin = backup(self.app, old)
        self.revoke()
        new_pin = backup(self.app, current)
        restore(old, stale, old_pin)
        with self.assertRaisesRegex(ValueError, "remains fenced"):
            release_restore(stale, current, new_pin)
        self.assertTrue((stale / "RESTORE-FENCED").is_file())
        restore(current, fresh, new_pin)
        release_restore(fresh, current, new_pin)
        app = Office(fresh, Offline(), workers=0, clock=lambda: self.now)
        try:
            spaces = Workspaces(app, Issuer(**self.t.config()))
            with self.assertRaises(Rejected) as stopped:
                spaces.authenticate(self.tok, opening=True)
            self.assertEqual(stopped.exception.status, 401)
            replacement = self.t.credential(app)
            self.assertEqual(
                spaces.authenticate(replacement, opening=True).person, "qa"
            )
        finally:
            app.stop()

    def test_changed_client_secret_requires_new_identity_grant(self):
        self.open()
        self.t.secret = "B" * 64
        changed = Workspaces(self.app, Issuer(**self.t.config()))
        with self.assertRaises(Rejected) as denied:
            changed.authenticate(self.tok, opening=True)
        self.assertEqual(denied.exception.status, 409)
        replacement = self.t.credential(self.app)
        self.assertEqual(changed.authenticate(replacement, opening=True).person, "qa")

    def test_revoke_precedes_first_admission_and_is_idempotent(self):
        with self.assertRaises(Rejected):
            self.spaces.revoke(self.t.files, self.claims["jti"])
        self.revoke()
        self.revoke()
        self.api("workspace.open", 401)
        self.assertEqual(self.count("workspace-close"), 1)
        self.assertEqual(self.count("workspace-open"), 0)
        self.client.tokens["qa"] = self.t.credential(self.app)
        self.open()

    def test_close_targets_only_own_session_and_requires_empty_request(self):
        first = self.open()
        second = self.client.call("lead", "workspace.open")
        self.api("workspace.close", 400, session=second["session"])
        self.api("me")
        self.api("workspace.close")
        self.api("workspace.open", 401)
        self.client.call("lead", "me")
        with self.assertRaises(Rejected):
            self.spaces.for_host(first)

    def test_staff_changes_and_rotation_cannot_restore_old_session(self):
        self.open()
        apply(self.app, [role("qa", "new-member", keep=[self.source])], "swap-source")
        self.api("me", 401)
        self.api("workspace.open", 401)
        self.client.tokens["qa"] = self.t.credential(self.app)
        self.open()
        self.app.rotate_token("qa")
        self.api("workspace.open", 401)

    def test_restart_keeps_one_admission_and_rechecks_issuer(self):
        first = self.open()
        again = Workspaces(self.app, Issuer(**self.t.config()))
        with self.assertRaises(Rejected):
            again.authenticate(self.tok)
        self.assertEqual(again.authenticate(self.tok, opening=True).ref, first)
        self.assertEqual(self.count("workspace-open"), 1)
        self.revoke()
        with self.assertRaises(Rejected):
            again.authenticate(self.tok, opening=True)

    def test_delayed_first_positive_cannot_win_against_observed_inactive(self):
        ready = threading.Event()
        release = threading.Event()

        def wait(claims):
            if claims.get("active"):
                ready.set()
                if not release.wait(5):
                    raise TimeoutError()
            return claims

        self.t.hooks[INSPECT] = wait
        with ThreadPoolExecutor(max_workers=1) as pool:
            slow = pool.submit(self.api, "workspace.open", 401)
            try:
                self.assertTrue(ready.wait(4))
                self.claims["active"] = False
                self.api("me", 401)
            finally:
                release.set()
            slow.result()
        self.assertEqual(self.count("workspace-open"), 0)
        self.claims["active"] = True
        self.api("workspace.open", 401)

    def test_inactive_right_after_restart_is_terminal(self):
        self.open()
        again = Workspaces(self.app, Issuer(**self.t.config()))
        self.claims["active"] = False
        with self.assertRaises(Rejected):
            again.authenticate(self.tok, opening=True)
        self.claims["active"] = True
        with self.assertRaises(Rejected):
            again.authenticate(self.tok, opening=True)

    def test_owner_revocation_during_initial_introspection(self):
        def withdraw(claims):
            self.revoke()
            return claims

        self.t.hooks[INSPECT] = withdraw
        self.api("workspace.open", 401)
        self.assertEqual(self.count("workspace-open"), 0)

    def test_credential_material_never_delivered_or_logged(self):
        ref = self.open()
        private = self.spaces.for_host(ref)
        parts = [
            self.api(op) for op in ["workspace.open", "workday.get", "org.mine", "me"]
        ]
        public = encode(parts) + "\n" + "\n".join(self.app.db.iterdump())
        for sensitive in (
            self.t.secret,
            self.tok,
            private.token,
            "sso-qa",
            self.claims["jti"],
        ):
            self.assertNotIn(sensitive, public)
            self.assertNotIn(sensitive, repr(private))
        self.assertNotIn("member1", encode(parts))
        self.assertNotIn("test-server", public)

    def test_time_advance_inside_commit_rolls_back_employee_write(self):
        self.open()

        def expire(point):
            if point == "before_commit":
                self.now = self.claims["exp"]

        self.app.fault = expire
        self.api("space.put", 401, body="YQ==", nonce="item1", title="sheet", ttl=200)
        self.assertIsNone(self.app.one("SELECT 1 FROM workspaces WHERE owner='qa'"))
        self.assertIsNone(
            self.app.one("SELECT 1 FROM receipts WHERE actor='qa' AND nonce='item1'")
        )
        self.assertEqual(self.count("workspace-put"), 0)

    def test_delivery_rechecks_local_authority_without_network_per_chunk(self):
        self.open()
        body = b"Q" * 128000
        meta = dict(title="sample.bin", ttl=240, nonce="raw")
        auth = {"Authorization": "Bearer " + self.tok}

        def connection():
            return closing(HTTPConnection("127.0.0.1", self.client.port, timeout=5))

        with connection() as c:
            c.request(
                "POST",
                "/api/space.put",
                body,
                auth
                | {
                    "Content-Type": "application/octet-stream",
                    "Prytaneia-Metadata": base64.urlsafe_b64encode(
                        encode(meta).encode()
                    ).decode(),
                },
            )
            reply = c.getresponse()
            self.assertEqual(reply.status, 200)
            item = json.loads(reply.read())["item"]

        def during(pos):
            if pos:
                self.server.before_chunk = None
                self.revoke()

        self.server.before_chunk = during
        with connection() as c:
            c.request(
                "POST",
                "/api/space.get",
                encode(dict(item=item, binary=True)),
                auth | {"Content-Type": "application/json"},
            )
            reply = c.getresponse()
            self.assertEqual(reply.status, 200)
            with self.assertRaises(IncompleteRead) as error:
                reply.read()
        self.assertEqual(error.exception.partial, body[:16384])
        self.assertEqual(self.t.endpoints, [INSPECT] * 3)
        self.api("me", 401)

    def test_racing_admissions_issue_once(self):
        start = threading.Barrier(3)

        def connect():
            start.wait(timeout=5)
            return self.open()

        with ThreadPoolExecutor(max_workers=3) as pool:
            refs = list(pool.map(lambda _: connect(), range(3)))
        self.assertEqual(len(set(refs)), 1)
        self.assertEqual(self.count("workspace-open"), 1)
