"""Check preflight semantics and prove that the resulting alert loses authority."""

from dataclasses import replace
import json
import unittest

from central import Rejected, encode
from office_availability import check, project, Preview, Snapshot
from office_documents import inspect_original, Sandbox
from office_files import sha
from office_wedrive import Folder
from qa_pipeline_inputs import ITEM, CSV, VALUES, preview, receipt, content, scan_file
from test_prytaneia_coordination import CoordinationFixture


class Original(unittest.TestCase):
    def run_file(self, body):
        return inspect_original(
            Sandbox(), "order.csv", sha(body), len(body), [body[:45], body[45:]]
        )

    def test_typed_text_and_inert_formula(self):
        self.assertEqual(tuple(self.run_file(CSV)["order"].values()), VALUES)
        for row in (
            CSV[:-8],
            CSV + CSV,
            b"\xff",
            CSV.replace(b"42,", b"=40+2,"),
            CSV.replace(b"kg", b" kg"),
            CSV.replace(b"CNY", b"CN!"),
            CSV.replace(b"2030-01", b"2030-14"),
            CSV.replace(b"42,", b"0,"),
            CSV.replace(b"420,", b"4E2,"),
            CSV.replace(b"001257", b"=001257"),
            CSV.replace(b"kg", b"kg\x00"),
            CSV.replace(b"42,", b"042,"),
        ):
            r = self.run_file(row)
            self.assertEqual(r["disposition"], "review")
            self.assertIsNone(r["order"])
        self.assertRaises(
            Rejected,
            inspect_original,
            Sandbox(),
            "a.csv",
            sha(CSV),
            len(CSV),
            [CSV[:-1]],
        )
        self.assertRaises(
            Rejected, inspect_original, Sandbox(), "a.csv", "f" * 64, len(CSV), [CSV]
        )

    def test_preview_is_exactly_scoped(self):
        q = Preview(
            encode(
                dict(
                    company_code="factory",
                    sku_code="P-01",
                    warehouse_code="C2",
                    unit="kg",
                    required_quantity="42",
                )
            ),
            "issued",
        )
        good = receipt(q, 1010)
        self.assertEqual(project(q, good)["quantity"], "9")
        self.assertRaises(Rejected, project, q, replace(good, request_sha256="x"))
        self.assertRaises(
            Rejected,
            project,
            q,
            replace(good, body=good.body.replace(b'"unit":', b'"unit":"kg","unit":')),
        )
        b = preview()["buckets"][0]
        split = preview(
            available="18", matched_bucket_count=2, buckets=[b, b | dict(location="B")]
        )
        self.assertEqual(
            project(q, replace(good, body=encode(split).encode()))["quantity"], "18"
        )
        for updates in (
            split | dict(buckets=[b, b | dict(location="B", lot_no="other")]),
            split | dict(buckets=[b, b | dict(location="B", warehouse_id=4)]),
            dict(buckets=[{k: v for k, v in b.items() if k != "lot_no"}]),
            dict(company_code="other"),
            dict(can_fulfill=0),
            dict(required_quantity="42.001"),
            dict(status="ready"),
            dict(extra="x"),
            dict(available_quantity=9.0),
            dict(shortage_quantity="0"),
            dict(unit="l"),
            dict(matched_lot_count=False),
            dict(unknown_movement_count=-1),
            dict(matched_lot_count=0),
            dict(
                matched_bucket_count=2,
                buckets=[b, b],
                available_quantity="18",
                shortage_quantity="24",
            ),
            *(
                dict(buckets=[b | {k: v}])
                for k, v in [
                    ("warehouse_code", "C3"),
                    ("sku_code", "X"),
                    ("unit", "g"),
                    ("quantity", "10"),
                    ("warehouse_id", False),
                    ("lot_id", 0),
                    ("location", []),
                    ("production_date", "2030-18-01"),
                    ("product_id", True),
                    ("lot_no", ""),
                ]
            ),
        ):
            with self.subTest(update=updates):
                bad = Snapshot(
                    q.fingerprint, 1, 1010, encode(preview() | updates).encode()
                )
                self.assertRaises(Rejected, project, q, bad)
        for update in (
            dict(unit_mismatch_count=1),
            dict(unknown_movement_count=8),
            dict(
                status="blocked_no_matching_lot",
                matched_lot_count=0,
                available="0",
                matched_bucket_count=0,
                buckets=[],
            ),
        ):
            self.assertIsNone(project(q, receipt(q, 1020, **update)))


class PreviewCase(CoordinationFixture):
    def configure(self):
        self.inputs[0].update(
            topic="stock.required",
            erp=dict(
                view="inventory.available", resource=ITEM.resource, unit=ITEM.unit
            ),
        )
        return super().configure()

    def setUp(self):
        super().setUp()
        self.doc = self.sources["product"]
        self.login = self.tokens["qa"]
        self.folder = Folder(
            "qa", "factory", self.doc, "offer", "external", "room", "folder", 1
        )
        self.desk = self.app.drive
        self.feed = self.desk.authorize(self.login, self.folder, 1300)
        self.run_id = self.ingest(CSV)
        self.set_quantity("42")
        self.personal = self.app.erp.workspace(
            self.login, "factory", policy_revision="plan-1", catalog=ITEM.catalog
        )
        self.scope = self.grant()

    def ingest(self, data):
        s, pin = scan_file(self.app, "qa", self.feed, self.nonce(), data)
        run = self.desk.select("qa", self.feed, s, pin, self.nonce())["run"]
        self.desk.step("qa", run, reader=content(data))
        self.desk.step("qa", run)
        self.desk.step("qa", run, reviewer=Sandbox())
        return run

    def set_quantity(self, value):
        live = self.app.get_field("qa", self.doc, "stock.required")
        self.events["product"] = self.app.set_field(
            "qa",
            self.doc,
            "stock.required",
            self.heads["product"],
            value,
            live["event"],
            self.nonce(),
        )["event"]

    def grant(self, share=True):
        return self.app.erp.delegate(
            self.personal,
            document=self.doc,
            purpose="offer",
            view="inventory.available",
            resource=ITEM.resource,
            expires=1250,
            target=self.dest,
            slot="product",
            share_conflict=share,
        )

    def verify(self, reader=None):
        return check(
            self.app,
            self.login,
            self.scope,
            self.run_id,
            ITEM,
            reader or (lambda q: receipt(q, 1200)),
        )

    def brief(self, actor="lead"):
        status, view = self.call("briefing", {}, actor)
        self.assertEqual(status, 200)
        return view["items"]

    def test_sends_only_exact_preview_and_minimal_alert(self):
        seen = []

        def read(q):
            self.assertEqual(q.operation, "inventory/availability/preview")
            seen.append(json.loads(q.body))
            return receipt(q, 1200)

        result = self.verify(read)
        self.assertEqual(
            seen,
            [
                dict(
                    company_code="factory",
                    sku_code="P-01",
                    warehouse_code="C2",
                    unit="kg",
                    required_quantity="42",
                )
            ],
        )
        self.assertEqual(result["comparison"], "conflict")
        self.assertIsNone(result["anchor"])
        self.assertTrue(result["preview_only"])
        self.assertEqual(result["data"]["quantity"], "9")
        self.assertRaises(Rejected, self.verify, lambda _: self.fail("reused grant"))
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scope), "qa")[1]["comparison"],
            "conflict",
        )
        self.assertNotEqual(
            self.call("erp.check", dict(scope=self.scope), "lead")[0], 200
        )
        for who in ("lead", "editor"):
            (row,) = self.brief(who)
            self.assertEqual(
                (row["action"], row["affected"]), ("coordinate", ["product"])
            )
            for private in (
                "001257",
                "P-01",
                "factory",
                "LOT-12",
                "private-A",
                self.scope,
                self.run_id,
            ):
                self.assertNotIn(private, encode(row))
        self.assertEqual(self.brief("reader"), [])
        self.assertIn("coordinate", [x["action"] for x in self.brief("qa")])
        self.assertNotIn("LOT-12", "\n".join(self.app.db.iterdump()))
        self.desk.withdraw(self.feed)
        self.assertNotEqual(
            self.call("erp.check", dict(scope=self.scope), "qa")[0], 200
        )
        self.assertNotIn("coordinate", [x["action"] for x in self.brief()])

    def test_preflight_alone_cannot_approve_outbound(self):
        result = self.verify(lambda q: receipt(q, 1200, available="42.000001"))
        self.assertEqual(result["comparison"], "compatible")
        self.assertIsNone(result["anchor"])
        self.assertEqual(
            self.call(
                "basis.decide",
                self.request(expires=1100, anchor={"erp": "a" * 64}),
                "qa",
            )[0],
            409,
        )
        self.assertRaises(
            Rejected,
            self.app.erp.post,
            "factory",
            ITEM.resource,
            "inventory.available",
            2,
            scope=self.scope,
            revision=12,
            valid_until=1200,
            data=result["data"],
        )

    def test_private_conflict_not_visible_to_recipient(self):
        self.scope = self.grant(share=False)
        self.assertEqual(self.verify()["comparison"], "conflict")
        self.assertNotIn("coordinate", [x["action"] for x in self.brief()])

    def test_disputed_units_dont_become_zero(self):
        r = self.verify(lambda q: receipt(q, 1200, unit_mismatch_count=2))
        self.assertIsNone(r["data"])
        self.assertEqual(r["status"], "review_required")
        self.assertEqual(r["comparison"], "unverified")
        self.assertNotIn("coordinate", [x["action"] for x in self.brief()])

    def test_other_sku_or_unconfirmed_row_never_queries(self):
        def forbidden(q):
            self.fail("Sent before local validation")

        self.assertRaises(
            Rejected,
            check,
            self.app,
            self.login,
            self.scope,
            self.run_id,
            replace(ITEM, sku="B"),
            forbidden,
        )
        self.assertRaises(
            Rejected,
            check,
            self.app,
            self.tokens["lead"],
            self.scope,
            self.run_id,
            ITEM,
            forbidden,
        )
        self.set_quantity("43")
        self.assertRaises(Rejected, self.verify, forbidden)
        self.set_quantity("42")
        for bad in (CSV.replace(b"C2", b"C4"), CSV.replace(b"42,", b"=40+2,")):
            self.run_id = self.ingest(bad)
            self.assertRaises(Rejected, self.verify, forbidden)

    def test_revalidate_every_output_against_the_same_confirmed_event(self):
        self.verify()
        self.set_quantity("43")
        self.set_quantity("42")
        self.assertNotEqual(
            self.call("erp.check", dict(scope=self.scope), "qa")[0], 200
        )
        self.assertNotIn("coordinate", [x["action"] for x in self.brief()])

    def test_denial_while_reading_or_after_file_removal(self):
        for cut in (
            lambda: self.app.erp.revoke(self.scope),
            lambda: self.app.erp.invalidate(
                "factory", ITEM.resource, "inventory.available"
            ),
            lambda: self.desk.withdraw(self.feed),
        ):
            self.scope = self.grant()

            def read(q):
                cut()
                return receipt(q, 1200)

            self.assertRaises(Rejected, self.verify, read)
            self.assertNotEqual(
                self.call("erp.check", dict(scope=self.scope), "qa")[0], 200
            )

    def test_changed_on_disk_before_read_is_never_sent(self):
        path = self.app.store.path(sha(CSV))
        path.write_bytes(CSV.replace(b"42,", b"52,"))
        self.assertRaises(
            Rejected, self.verify, lambda _: self.fail("unverified query")
        )
        self.assertNotIn("coordinate", [r["action"] for r in self.brief()])

    def test_replacement_after_stock_reply_invalidates_the_warning(self):
        self.verify()
        path = self.app.store.path(sha(CSV))
        path.unlink()
        self.assertEqual(self.call("erp.check", dict(scope=self.scope), "qa")[0], 409)
        self.assertNotIn("coordinate", [r["action"] for r in self.brief()])

    def test_expiry_and_no_silent_retry_on_network_error(self):
        for read in (
            lambda q: receipt(q, 1251),
            lambda q: receipt(q, 1000),
            lambda q: replace(receipt(q, 1200), request_sha256="earlier"),
        ):
            self.scope = self.grant()
            self.assertRaises(Rejected, self.verify, read)
        self.scope = self.grant()

        def timeout(q):
            raise TimeoutError()

        self.assertRaises(Rejected, self.verify, timeout)
        self.assertRaises(
            Rejected, self.verify, lambda _: self.fail("read under cancelled scope")
        )
        self.scope = self.grant()
        self.verify()
        self.now[0] = 1200
        self.assertNotIn("coordinate", [x["action"] for x in self.brief()])
