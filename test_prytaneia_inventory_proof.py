"""Only synthetic credentials, local HTTPS peers and private temporary stores."""

from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office, Offline
from office_connectors import Inventory
from office_documents import Sandbox
from office_files import sha
from office_read_port import InventoryVerifier, ReadPort
from office_schema import _verify_services
from qa_pipeline_inputs import CSV, ITEM, preview
from qa_provider import Providers, Response, certificate
from qa_service_recovery import execute
from qa_workweek import delegate, directory, initialize, select

API = "https://inventory.example.invalid"
VERIFIER = dict(
    issuer="https://verify.example.invalid",
    resource=API,
    client_id="secondary",
    client_secret="s" * 40,
)
HEADER = "X-Prytaneia-Inventory-Revision"


class VerifierTests(unittest.TestCase):
    def test_verify_the_question_without_suggesting_an_answer(self):
        client = InventoryVerifier(**VERIFIER)
        read = SimpleNamespace(
            audience=API, arguments=encode({"amount": "42"}), fingerprint="1" * 64
        )
        binding = dict(
            session="a" * 64, attempt="receipt", request_sha256=read.fingerprint
        )
        seen = []

        def post(path, form, check):
            self.assertEqual(path, "/prytaneia/inventory-proof")
            self.assertEqual(
                set(form), set(binding) | {"challenge", "resource", "arguments_sha256"}
            )
            self.assertEqual(form["arguments_sha256"], sha(read.arguments.encode()))
            self.assertNotIn("amount", encode(form))
            reply = dict(**form, response_sha256="2" * 64, revision=8, valid_until=1100)
            seen.append(reply)
            return reply

        with patch.object(client, "_post", side_effect=post):
            result = client.confirm(read, binding, lambda: None)
            self.assertEqual(result.response_sha256, "2" * 64)
            self.assertEqual(result.revision, 8)
            for field in ("amount", "response_sha256", "valid_until", "revision"):
                with self.assertRaises(PermissionError):
                    client.confirm(read, binding | {field: "x"}, lambda: None)
            self.assertEqual(len(seen), 1)
        with (
            patch.object(client, "_post", return_value=seen[0]),
            self.assertRaises(PermissionError),
        ):
            client.confirm(read, binding, lambda: None)
        for k, v in (
            ("session", "b" * 64),
            ("attempt", "other"),
            ("request_sha256", "z" * 64),
            ("arguments_sha256", "different"),
            ("resource", "https://other.invalid"),
            ("extra", 1),
            ("response_sha256", "invalid"),
            ("revision", True),
            ("revision", 0),
            ("revision", 1.5),
            ("revision", 2**63),
            ("valid_until", False),
        ):

            def respond(*args):
                return post(*args) | {k: v}

            with (
                self.subTest(field=k),
                patch.object(client, "_post", side_effect=respond),
                self.assertRaises((PermissionError, Rejected)),
            ):
                client.confirm(read, binding, lambda: None)

    def test_distinct_origin_and_credential(self):
        owner = InventoryVerifier(
            **(
                VERIFIER
                | dict(
                    issuer="https://login.example.invalid",
                    client_id="owner",
                    client_secret="t" * 40,
                )
            )
        )
        ws = SimpleNamespace(issuer=owner, reads=None, app=None, sync=object())

        def install(**change):
            return ReadPort(
                ws,
                downloads=["https://files.example.invalid"],
                inventory_api=API,
                verifier=InventoryVerifier(**(VERIFIER | change)),
            )

        for field, value in (
            ("issuer", API + ":443"),
            ("issuer", owner.issuer),
            ("issuer", "https://files.example.invalid"),
            ("issuer", "https://qyapi.weixin.qq.com"),
            ("client_id", owner.client_id),
            ("client_secret", "t" * 40),
            ("resource", owner.issuer),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                install(**{field: value})
            self.assertIsNone(ws.reads)
        ws.sync = None
        with self.assertRaises(ValueError):
            install()
        ws.sync = object()
        self.assertIsNotNone(install().verifier)

    def test_unprotected_configuration_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verifier.json"
            path.write_text(encode(VERIFIER))
            path.chmod(0o640)
            with self.assertRaises(ValueError):
                InventoryVerifier.load(path)
            path.chmod(0o600)
            self.assertEqual(InventoryVerifier.load(path).resource, API)
            path.write_text(encode(VERIFIER | dict(skip_verification=True)))
            with self.assertRaises(ValueError):
                InventoryVerifier.load(path)


class StockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tls = certificate(Path(tmp.name) / "tls")

    def setUp(self):
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        a = self.a = Office(root / "office", Offline(), workers=0)
        cleanup.callback(a.stop)
        client, self.doc, version, self.target = initialize(a)
        self.token = client.tokens["qa"]
        feed, scan = directory(a, self.token, self.doc, "member1")
        p = self.p = cleanup.enter_context(Providers().serve(self.tls))
        p.drive.resume(a, self.token, scan)
        self.run_id = select(a, "qa", feed, scan, CSV)
        p.drive.resume(a, self.token, self.run_id, reviewer=Sandbox())
        a.set_field("qa", self.doc, "stock.required", version, "42", 0, "confirmed")
        self.desk = a.erp.workspace(
            self.token, "factory", policy_revision="plan-1", catalog=ITEM.catalog
        )
        self.inv = Inventory(
            p.issue, p.witness, api=p.api, ca_file=p.ca, independent=True
        )
        self.header = {HEADER: "1"}
        p.overrides["inventory"] = lambda: Response(
            encode(preview(p.available)).encode(), headers=self.header
        )

    def read(self):
        self.scope = delegate(self.a, self.token, self.doc, self.target, desk=self.desk)
        return self.inv.check(self.a, self.token, self.scope, self.run_id, ITEM)

    def head(self):
        return self.a.one("SELECT receipt FROM inventory_heads")

    def test_missing_or_ambiguous_revision_never_gets_a_confirmation(self):
        for headers in (
            {},
            {HEADER: "1", HEADER.lower(): "1"},
            {HEADER: "1,1"},
            {HEADER: "0"},
            {HEADER: "+1"},
            {HEADER: "01"},
            {HEADER: "1 "},
            {HEADER: str(2**63)},
            {HEADER: "9" * 20},
        ):
            self.header = headers
            with (
                self.subTest(headers=headers),
                patch.object(self.inv, "witness") as oracle,
            ):
                with self.assertRaises(Rejected):
                    self.read()
                oracle.assert_not_called()
                self.assertNotIn(self.scope, self.a.erp._grants)
        self.assertIsNone(self.head())

    def test_mismatched_body_revision_question_or_duration_cannot_advance(self):
        for edit in (
            {"revision": 2},
            {"revision": True},
            {"fingerprint": "0" * 64},
            {"response_sha256": "3" * 64},
            {"valid_until": 1},
            {"valid_until": 2**60},
        ):

            def edited(read, digest):
                return replace(self.p.witness(read, digest), **edit)

            with (
                self.subTest(edit=edit),
                patch.object(self.inv, "witness", side_effect=edited),
            ):
                with self.assertRaises(Rejected):
                    self.read()
                self.assertNotIn(self.scope, self.a.erp._grants)
                self.assertIsNone(self.head())

    def another_offer(self):
        self.target = self.a.create("lead", "sales", "Second offer", "second-offer")[
            "doc"
        ]
        self.a.configure_release(
            "local-operator",
            self.target,
            "offer",
            "approval",
            "desk",
            [
                dict(
                    slot="product",
                    team="quality",
                    source=self.doc,
                    topic="stock.required",
                    erp=dict(
                        view="inventory.available",
                        resource=ITEM.resource,
                        unit=ITEM.unit,
                    ),
                )
            ],
            {"works": "factory", "sales": "trader"},
            "other-plan",
        )

    def test_two_proposals_reusing_one_stock_answer_share_its_dispute(self):
        self.read()
        scope = self.scope
        login = sha(self.token.encode())
        self.another_offer()
        self.read()
        self.assertEqual(
            self.a.erp.read("qa", scope, login).body["comparison"], "conflict"
        )
        # A mismatched proof fails this request alone.
        self.p.revision = 2
        with self.assertRaises(Rejected):
            self.read()
        self.assertEqual(
            self.a.erp.read("qa", scope, login).body["comparison"], "conflict"
        )
        # Now both sources agree on contradictory bytes for version 1.
        self.p.revision = 1
        self.p.available = "10"
        with self.assertRaisesRegex(Rejected, "changed under same revision"):
            self.read()
        _verify_services(self.a.db)
        disputed = self.head()[0]
        with self.assertRaisesRegex(Rejected, "superseded"):
            self.a.erp.read("qa", scope, login)
        for value in ("9", "10", "11"):
            self.p.available = value
            with self.assertRaisesRegex(Rejected, "newer inventory revision"):
                self.read()
            self.assertEqual(self.head()[0], disputed)
        self.header[HEADER] = "2"
        self.p.revision = 2
        self.assertEqual(self.read()["data"]["quantity"], "11")
        self.assertGreater(self.head()[0], disputed)
        with self.assertRaisesRegex(Rejected, "superseded"):
            self.a.erp.read("qa", scope, login)
        _verify_services(self.a.db)

    def test_equal_digest_preserves_head_new_revision_supersedes_it(self):
        self.read()
        original = self.head()[0]
        self.read()
        self.assertEqual(self.head()[0], original)
        self.assertEqual(self.a.erp._grants[self.scope].inventory_receipt, original)
        self.p.revision = 2
        self.header[HEADER] = "2"
        self.read()
        new = self.head()[0]
        self.assertGreater(new, original)
        self.assertEqual(self.a.erp._grants[self.scope].inventory_receipt, new)
        _verify_services(self.a.db)
        # Both the old and new receipts are internally well-formed. Only the
        # latest is allowed to be the current comparison after a restore.
        for row in (original, None):
            with self.a.db:
                if row is None:
                    self.a.db.execute("DELETE FROM inventory_heads")
                else:
                    self.a.db.execute("UPDATE inventory_heads SET receipt=?", (row,))
                with self.assertRaisesRegex(ValueError, "Inconsistent inventory"):
                    _verify_services(self.a.db)

    def test_unfinished_update_keeps_old_audit_and_never_reuses_offer(self):
        self.read()
        first = self.head()[0]
        self.p.revision = 2
        self.header[HEADER] = "2"

        def stop(point):
            if point == "before_commit" and self.head()[0] != first:
                raise RuntimeError("interrupt")

        with (
            patch.object(self.a, "fault", side_effect=stop),
            self.assertRaisesRegex(RuntimeError, "interrupt"),
        ):
            self.read()
        self.assertNotIn(self.scope, self.a.erp._grants)
        self.assertEqual(self.head()[0], first)
        self.assertEqual(
            self.a.one(
                "SELECT count(*) FROM tool_audit WHERE op='erp.inventory.preview'"
            )[0],
            1,
        )
        _verify_services(self.a.db)
        self.read()
        self.assertGreater(self.head()[0], first)

    def test_newer_inventory_floor_wins_in_opposite_arrival_order(self):
        self.read()
        old = self.head()[0]
        self.header[HEADER] = "2"
        self.p.revision = 2
        self.read()
        new = self.head()[0]
        self.header[HEADER] = "1"
        self.p.revision = 1
        with self.assertRaises(Rejected) as error:
            self.read()
        self.assertEqual(error.exception.status, 409)
        self.assertGreater(new, old)
        self.assertEqual(self.head()[0], new)
        self.assertNotIn(self.scope, self.a.erp._grants)
        # Corrupting the sequence must still fail even when the pointer exists.
        with self.a.db:
            raw = json.loads(
                self.a.one("SELECT sources FROM tool_audit WHERE id=?", (old,))[0]
            )
            raw["revision"] = 3
            self.a.db.execute(
                "UPDATE tool_audit SET sources=? WHERE id=?", (encode(raw), old)
            )
        with self.assertRaisesRegex(ValueError, "Inconsistent inventory history"):
            _verify_services(self.a.db)


class RecoveryTests(unittest.TestCase):
    def test_order_and_interrupted_owner_in_separate_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = execute(Path(tmp))
        self.assertEqual(result["approved_reads"], result["redeemed"])
        self.assertEqual(result["recovery"]["after"]["position"], 22)
        inventory = result["inventory"]
        self.assertEqual(
            inventory["reads"],
            sum(inventory["blocked"].values()) + inventory["accepted"],
        )
