"""Joint checks must not merge identities or grant new visibility."""

import http.client
import io
from decimal import localcontext
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office, Offline
from office_briefing import ranking_input
from qa_order_signals import units
from qa_shared_work import Shop
from test_prytaneia_sessions import HttpFixture


class SharedFixture(HttpFixture):
    def make(self):
        return Office(self.root, Offline(), workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.a = self.app
        self.shop = Shop(self.a)
        self.tokens.update(self.shop.tokens)

    def pair(self, *, quantity="6", share=True):
        s = self.shop
        self.stock = s.supply()
        self.left = s.order(self.stock, quantity)
        self.right = s.order(self.stock, quantity, seller="sales-b")
        for order in (self.left, self.right):
            s.release(order, share=share)

    def record_pair(self):
        a, s = self.a, self.shop
        doc = a.create("warehouse", "inputs", "stock", self.nonce())["doc"]
        topic = "stock.available"
        policy = dict(id="lot", watch=[topic, "location"], ignore=["notes"])
        value = units("10", review_required=False)

        def publish(previous, location, note):
            fields = {topic: value, "location": location, "notes": note}
            body = encode(
                {"format": "prytaneia.record.v1", "id": "lot", "fields": fields}
            ).encode()
            v = a.draft(
                "warehouse", doc, io.BytesIO(body), previous, "manual", self.nonce()
            )["draft"]
            a.review("warehouse", doc, v, self.nonce())
            return a.publish("warehouse", doc, v, previous, self.nonce())["version"]

        head = publish(None, "dock-a", "test")
        supply = dict(
            source=doc,
            actor="warehouse",
            version=head,
            topic=topic,
            record=policy,
            event=0,
        )
        s.update(supply, value)
        first = s.order(supply)
        second = s.order(supply, seller="sales-b")
        s.release(first)
        s.release(second)
        return first, second, publish, head

    def alerts(self, user="lead"):
        return [i for i in self.a.briefing(user)["items"] if "shared" in i]

    def alert(self, user="lead"):
        (alert,) = self.alerts(user)
        return alert

    def read(self, user="lead"):
        return self.a.shared_alert(user, self.alert(user)["ref"])


class CurrentView(SharedFixture):
    def test_valid_single_orders_collide_and_only_jointly_authorized_desks_see_them(
        self,
    ):
        self.pair()
        checkpoint = self.a.checkpoint()
        for order in (self.left, self.right):
            (row,) = self.a.basis("lead", order["doc"])["checks"]
            self.assertEqual(row["state"], "aligned")
        for who in ("lead", "alternate", "warehouse"):
            alert = self.alert(who)
            self.assertEqual(
                set(alert),
                {
                    "doc",
                    "action",
                    "purpose",
                    "shared",
                    "orders",
                    "change",
                    "priority",
                    "ref",
                },
            )
            self.assertEqual(
                (alert["orders"], alert["action"], alert["shared"]),
                (2, "coordinate", "stock"),
            )
            status, detail = self.call("shared.get", {"ref": alert["ref"]}, who)
            self.assertEqual(status, 200)
            self.assertEqual(detail["scope"], "visible_releases")
            self.assertEqual(
                (detail["requested"], detail["available"], detail["shortfall"]),
                ("12", "10", "2"),
            )
            self.assertEqual(
                {x["doc"] for d in detail["demands"] for x in d["orders"]},
                {self.left["doc"], self.right["doc"]},
            )
            self.assertNotIn(self.stock["source"], encode(detail))
            self.assertNotIn("batch-7", encode(detail))
            self.assertNotIn("shared", encode(ranking_input(self.a.briefing(who))))
        ref = self.alert()["ref"]
        for who in (
            "sales-a",
            "sales-b",
            "finance",
            "maker",
            "buyer",
            "export",
            "observer",
            "p0",
        ):
            self.assertFalse(self.alerts(who))
            self.assertEqual(self.call("shared.get", dict(ref=ref), who)[0], 404)
        self.assertEqual(self.call("shared.get", dict(ref=ref), "alternate")[0], 404)
        self.assertEqual(
            self.call("shared.get", dict(actor="lead", ref=ref), "lead")[0], 400
        )
        self.assertEqual(self.call("shared.get", dict(ref="bad"), "lead")[0], 400)
        self.assertEqual(self.a.checkpoint(), checkpoint)
        self.assertFalse(self.a.one("SELECT 1 FROM attempts"))
        self.assertFalse(self.a.one("SELECT 1 FROM proposals"))

    def test_one_sided_permission_is_not_shared_and_wrong_echo_rejected(self):
        self.pair(share=False)
        self.assertFalse(self.alerts())
        s = self.shop
        s.release(self.left)
        s.release(self.right, "need")
        self.assertFalse(self.alerts())
        self.assertIsNotNone(s.basis(self.right))
        args = s.grant(self.right, "supply")
        self.assertEqual(args["shared"]["pool"], "batch-7")
        self.assertEqual(args["shared"]["side"], "supply")
        for key in args["shared"]:
            with self.subTest(key):
                bad = dict(args, shared=dict(args["shared"], **{key: "foreign"}))
                self.assertEqual(self.call("basis.decide", bad, "warehouse")[0], 409)
        self.assertEqual(self.call("basis.decide", args, "warehouse")[0], 200)
        self.assertEqual(self.call("basis.decide", args, "warehouse")[0], 200)
        self.assertEqual(
            self.call("basis.decide", dict(args, shared=None), "warehouse")[0], 409
        )
        info = self.a.inspect_basis("warehouse", self.right["doc"], "supply")
        self.assertTrue(info["shared_approved"])
        self.assertTrue(self.alerts())
        s.release(self.right, "supply", share=False)
        self.assertFalse(self.alerts())
        self.assertFalse(
            self.a.inspect_basis("warehouse", self.right["doc"], "supply")[
                "shared_approved"
            ]
        )
        self.assertIsNotNone(s.basis(self.right))

    def test_same_sku_text_or_pool_does_not_create_a_common_fact(self):
        s = self.shop
        stock = s.supply()
        for target in [
            s.order(stock),
            s.order(s.supply()),
            s.order(stock, pool="yesterday"),
            s.order(stock, purpose="estimate"),
        ]:
            s.release(target)
        regular = s.order(stock, pool=None)
        s.release(regular, share=False)
        self.assertFalse(self.alerts())
        args = dict(s.grant(regular, "need", share=False), shared={"pool": "batch-7"})
        self.assertRaises(Rejected, self.a.attest, "maker", **args)
        self.assertNotIn(
            "shared_offer", self.a.inspect_basis("maker", regular["doc"], "need")
        )

    def test_same_demand_in_multiple_quotes_counts_once(self):
        s = self.shop
        stock = s.supply()
        left = s.order(stock)
        alias = s.order(stock, need=left["need"])
        for order in (left, alias):
            s.release(order)
        self.assertFalse(self.alerts())
        third = s.order(stock, "5")
        s.release(third)
        detail = self.read()
        self.assertEqual(
            (detail["orders"], detail["distinct_demands"], detail["shortfall"]),
            (3, 2, "1"),
        )
        self.assertEqual(sorted(len(r["orders"]) for r in detail["demands"]), [1, 2])
        s.release(alias, "need", active=False)
        self.assertEqual(self.read()["requested"], "11")

    def test_hidden_order_never_affects_visible_aggregate_or_its_reference(self):
        self.pair()
        s = self.shop
        before = self.a.briefing("lead")
        old = self.read()
        hidden = s.order(self.stock, "900", full_staff=False)
        s.allow(
            hidden, "lead", "discover read edit publish history download", active=False
        )
        s.release(hidden)
        self.assertEqual(before, self.a.briefing("lead"))
        self.assertEqual(old, self.read())
        self.assertEqual(self.read("alternate")["requested"], "912")
        self.assertEqual(self.read("warehouse")["orders"], 2)
        s.allow(hidden, "lead", "read edit")
        self.assertEqual(self.read(), old)
        s.allow(hidden, "lead", "discover")
        self.assertEqual(self.read()["orders"], 3)

    def test_other_desk_route_changes_do_not_signal_a_business_change(self):
        self.pair()
        self.a.mark_briefing("lead", self.a.briefing("lead")["revision"], self.nonce())
        initial = self.a.workday("lead")
        ref = self.alert()["ref"]
        value = self.a.shared_alert("lead", ref)
        for active in (False, True):
            self.a.membership("local-operator", "finance", "routing", active)
            self.assertEqual(self.a.workday("lead"), initial)
            self.assertEqual(self.a.shared_alert("lead", ref), value)
            self.assertEqual(self.alert()["change"], "ongoing")

    def test_removal_and_renewal_fence_refs_even_when_numbers_match(self):
        self.pair()
        s = self.shop
        ref = self.alert()["ref"]
        for active in (False, True):
            self.a.membership("local-operator", "lead", "routing", active)
            self.assertEqual(self.call("shared.get", {"ref": ref}, "lead")[0], 404)
        self.assertTrue(self.alerts())
        ref = self.alert()["ref"]
        s.release(self.left, "supply", ttl=1)
        self.assertEqual(self.call("shared.get", {"ref": ref}, "lead")[0], 404)
        ref = self.alert()["ref"]
        self.now[0] += 1
        self.assertFalse(self.alerts())
        s.release(self.left, "supply")
        self.assertNotEqual(self.alert()["ref"], ref)
        s.update(self.stock, units("10", review_required=False))
        self.assertFalse(self.alerts())
        s.release(self.left, "supply")
        self.assertFalse(self.alerts())
        s.release(self.right, "supply")
        self.assertTrue(self.alerts())

    def test_malformed_stock_or_dispute_never_implies_reservation(self):
        self.pair()
        s = self.shop
        for value in [
            units("1", review_required=True),
            units("1", unit="kg", review_required=False),
            units("1", sku="M8", review_required=False),
            "unknown",
        ]:
            s.update(self.stock, value)
            for target in self.left, self.right:
                s.release(target, "supply")
            self.assertFalse(self.alerts())
            self.assertEqual(
                [
                    t["action"]
                    for t in self.a.briefing("lead")["items"]
                    if "comparison" in t
                ],
                ["check_inputs", "check_inputs"],
            )

    def test_irrelevant_office_git_version_keeps_the_same_alert_and_handoff(self):
        a, s = self.a, self.shop
        first, _, publish, head = self.record_pair()
        w = a.workspace_put("sales-a", "notes", b"submitted", 300, self.nonce())["item"]
        draft = a.workspace_draft("sales-a", w, first["doc"], None, self.nonce())[
            "draft"
        ]
        invite = a.invite_review(
            "sales-a",
            first["doc"],
            draft,
            "lead",
            s.basis(first),
            self.now[0] + 180,
            self.nonce(),
        )
        a.mark_briefing(
            "lead",
            a.briefing("lead")["revision"],
            self.nonce(),
            return_at=self.now[0] + 200,
        )
        ref = self.alert()["ref"]
        view = a.workday("lead")
        request = a.space_reviews("lead", **invite)
        head = publish(head, "dock-a", "no impact")
        self.assertEqual(a.workday("lead"), view)
        self.assertEqual(a.space_reviews("lead", **invite), request)
        self.assertEqual(a.shared_alert("lead", ref)["shortfall"], "2")
        self.assertEqual(
            a.inspect_basis("warehouse", first["doc"], "supply")["state"], "retained"
        )
        head = publish(head, "dock-b", "transfer")
        self.assertFalse(self.alerts())
        self.assertFalse(a.space_reviews("lead")["items"])
        publish(head, "dock-a", "restored")
        self.assertRaises(Rejected, a.shared_alert, "lead", ref)
        self.assertRaises(Rejected, a.space_reviews, "lead", **invite)

    def test_calendar_checks_show_only_late_members_of_one_delay(self):
        s = self.shop
        for kind, topic in [
            ("materials", "purchase.expected_on"),
            ("dispatch", "ship.earliest"),
        ]:
            supply = s.source("buyer", topic, "2032-04-10")
            for day in ("06", "09", "10", "11"):
                target = s.order(supply, "2032-04-" + day, kind=kind, pool="same")
                s.release(target)
            (alert,) = [r for r in self.alerts() if r["shared"] == kind]
            detail = self.a.shared_alert("lead", alert["ref"])
            self.assertEqual(detail["orders"], 2)
            self.assertEqual(sorted(u["days_late"] for u in detail["demands"]), [1, 4])

    def test_marks_and_fractional_inputs(self):
        s = self.shop
        supply = s.supply("1.999999")
        with localcontext() as ctx:
            ctx.prec = 2
            for _ in range(2):
                s.release(s.order(supply, "1"))
            self.assertEqual(self.read()["shortfall"], "0.000001")
        initial = self.alert()
        view = self.a.briefing("lead")
        self.a.mark_briefing("lead", view["revision"], "first")
        self.assertEqual(self.alert()["change"], "ongoing")
        self.assertNotEqual(self.alert()["ref"], initial["ref"])
        s.release(s.order(supply, "1"))
        self.assertEqual(self.alert()["change"], "changed")
        self.assertEqual(self.read()["shortfall"], "1.000001")

    def test_order_does_not_duplicate_at_handover_page_boundary(self):
        stock = self.shop.supply("33")
        for _ in range(34):
            self.shop.release(self.shop.order(stock, "1", full_staff=False))
        data = self.read()
        self.assertEqual(
            (data["requested"], data["orders"], data["shortfall"]), ("34", 34, "1")
        )

    def test_revoked_between_selection_and_response(self):
        self.pair()
        ref = self.alert()["ref"]

        def close(_):
            self.server.before_chunk = None
            self.shop.release(self.left, "need", active=False)

        self.server.before_chunk = close
        with self.assertRaises(http.client.IncompleteRead) as e:
            self.call("shared.get", dict(ref=ref), "lead")
        self.assertEqual(e.exception.partial, b"")
        self.assertFalse(self.alerts())

    def test_rollback_cannot_make_an_order_visible(self):
        self.pair(share=False)
        s = self.shop
        s.release(self.left)
        s.release(self.right, "need")
        with patch.object(self.a, "fault", side_effect=OSError("interrupted")):
            self.assertRaises(OSError, s.release, self.right, "supply")
        self.assertFalse(self.alerts())
        self.assertIsNotNone(s.basis(self.right))
