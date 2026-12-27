"""Private synthetic orders, HTTP employee sessions and three loopback TLS peers."""

from contextlib import ExitStack
from decimal import Decimal
import json
import time
import unittest

from central import Rejected, encode
from office_inventory_watch import route
from qa_inventory_delivery import DATES, SALES, SIGNERS, TEAM, Workshop
from qa_inventory_interop import Partner
from qa_service_recovery import count
from qa_workweek import OP


def warnings(day):
    return [x for x in day["briefing"]["items"] if x["action"] == "review_delivery"]


class ChangedProof(Partner):
    def prove(self, *args):
        result = super().prove(*args)
        data = json.loads(result.body)
        if self.fault == "missing":
            del data["delivery_sha256"]
        if self.fault == "other":
            data["delivery_sha256"] = "0" * 64
        result.body = encode(data).encode()
        return result


class Delivery(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def start(self, *, full=False, **options):
        f = self.stack.enter_context(Workshop().start(**options))
        self.stack.enter_context(f.session())
        if not full:
            f.owner.book.change(f.owner.short)
        return f

    def short(self, f):
        f.assign()
        for person in SIGNERS:
            f.consent(person)
        view = f.read()
        self.assertEqual(Decimal(view["shortfall"]), 33)
        return f.alerts(True)

    def test_bad_inventory_prerequisites_leave_no_partial_rule(self):
        f = self.start()
        a = f.a
        target = a.create(SALES, "sales", "Synthetic review", "new-target")["doc"]
        args = dict(
            doc=target,
            purpose="shipment",
            reviewers="reviewers",
            recipients="dispatch",
            inputs=[
                dict(slot=slot, topic=topic, team="calendar", source=f.dates[slot][0])
                for slot, _, topic, _ in DATES
            ],
            entities={"sales": f.item.company},
            nonce="new-rule",
        )
        link = {"doc": f.link["doc"], "inventory": "product"}
        base = dict(
            id="ship", kind="dispatch", need="promise", supply="ready", team="dispatch"
        )

        def with_inputs(links):
            return [dict(base, watch=dict(team="notify", inputs=links))]

        bad = [
            [link, link],
            [dict(link, inventory="unknown")],
            [dict(link, doc=f.doc)],
            [dict(link, doc=f.link["target"], inventory="ready")],
            [dict(link, check="product")],
            [dict(link, allow_days=1)],
            [dict(link, inventory="")],
            [dict(link, inventory=True)],
            [dict(doc=link["doc"], check="@inventory.product")],
            [dict(doc=link["doc"], check="@supply.product")],
            [dict(link, supply="product")],
            [dict(doc=link["doc"], supply="product", allow_days=1)],
            [dict(doc=link["doc"], supply="unknown")],
            [link, dict(doc=link["doc"], supply="product")],
        ]
        checkpoint = a.checkpoint()
        for idx, links in enumerate(bad):
            with self.subTest(idx=idx), self.assertRaises(Rejected):
                a.configure_release(OP, **args, checks=with_inputs(links))
        self.assertEqual(a.checkpoint(), checkpoint)
        self.assertFalse(a._plan(target))
        a.configure_release(OP, **args, checks=with_inputs([link]))
        self.assertTrue(a._plan(target))

    def test_no_precheck_can_release_even_if_the_product_is_available(self):
        f = self.start(full=True)
        f.assign()
        for person in SIGNERS:
            f.consent(person)
        view = f.read()
        self.assertTrue(view["preview_only"])
        self.assertEqual(view["comparison"], "compatible")
        self.assertIsNone(view["anchor"])
        self.assertNotIn("shortfall", view)
        f.alerts(False)
        check = f.c.call("qa", "basis.inspect", doc=f.link["doc"], slot="product")
        f.c.call(
            "qa",
            "basis.decide",
            409,
            active=True,
            expires=f.a.now() + 5,
            **{
                k: check[k]
                for k in (
                    "doc",
                    "slot",
                    "expected",
                    "source",
                    "version",
                    "event",
                    "anchor",
                )
            },
        )
        self.assertIsNone(f.a._latest_decision(f.link["doc"], "product"))

    def test_both_people_can_refuse_or_withdraw_for_one_exact_read(self):
        f = self.start()
        for first, other in (SIGNERS, SIGNERS[::-1]):
            f.assign()
            f.consent(first)
            result = f.read()
            self.assertEqual(result["required"], "42")
            self.assertEqual(Decimal(result["shortfall"]), 33)
            f.alerts(False)
            f.consent(other)
            previous = f.alerts(True)
            self.assertEqual(f.alerts(True), previous)
            f.consent(first, False)
            f.alerts(False)
            f.c.call(
                SALES,
                "workday.trace",
                409,
                revision=previous["revision"],
                ref=warnings(previous)[0]["ref"],
            )
            self.assertEqual(f.c.call("qa", "erp.check", scope=f.scope), result)
        # No automatic re-use across the next grant, even for identical input and revision.
        f.assign()
        f.read()
        f.alerts(False)
        self.assertEqual(count(f.a), 3)

    def test_not_a_directory_and_not_a_transitive_inventory_grant(self):
        f = self.start()
        desk = self.short(f)
        for who in set(TEAM) - set(SIGNERS):
            f.c.call(who, "delivery.inspect", 404, **f.link)
            f.c.call(
                who,
                "delivery.decide",
                404,
                **f.link,
                nonce="try",
                pin="0" * 64,
                active=True,
            )
        for who in set(TEAM) - {"qa"}:
            f.c.call(who, "erp.check", 404, scope=f.scope)
        for who in (SALES, "manager"):
            f.c.call(who, "read", 404, doc=f.doc)
            f.c.call(who, "flow.get", 404, doc=f.link["doc"])
            f.c.call(who, "basis.get", 404, doc=f.link["doc"])
        (signal,) = warnings(desk)
        trace = f.c.call(
            SALES, "workday.trace", revision=desk["revision"], ref=signal["ref"]
        )
        visible = encode(
            [
                trace,
                desk,
                f.c.call(SALES, "flow.get", doc=f.link["target"]),
                f.c.call(SALES, "handover"),
                f.c.call(SALES, "basis.get", doc=f.link["target"]),
            ]
        )
        for term in (
            f.doc,
            f.link["doc"],
            f.item.sku,
            "stock.required",
            "shortfall",
            "inventory_notice",
            f.run,
            f.scope,
            "member1",
            "LOT-12",
        ):
            self.assertNotIn(term, visible)
        for role in SIGNERS:
            private = f.c.call(role, "delivery.inspect", **f.link)
            self.assertNotIn("quantity", encode(private))
            self.assertNotIn(f.scope, encode(private))

    def test_a_second_cause_neither_duplicates_nor_identifies_the_warning(self):
        f = self.start(with_parts=True)
        first = self.short(f)
        event = f.materials("2029-12-29")
        self.assertEqual(f.alerts(True), first)
        f.c.call(SALES, "basis.get", 404, doc=f.parts[0])
        f.consent("planner", False)
        self.assertEqual(f.alerts(True), first)
        f.materials("2029-12-28", previous=event)
        f.alerts(False)
        f.c.call(
            SALES,
            "workday.trace",
            409,
            revision=first["revision"],
            ref=warnings(first)[0]["ref"],
        )

    def test_stale_decision_cannot_be_reused_or_moved_to_another_employee(self):
        f = self.start()
        f.assign()
        pin = f.c.call("planner", "delivery.inspect", **f.link)["pin"]
        params = dict(**f.link, active=True, pin=pin, nonce="accept1")
        f.c.call("qa", "delivery.decide", 409, **params)
        old = f.c.call("planner", "delivery.decide", **params)
        self.assertEqual(old, f.c.call("planner", "delivery.decide", **params))
        f.c.call("planner", "delivery.decide", 409, **dict(params, active=False))
        f.consent("planner", False)
        f.c.call("planner", "delivery.decide", 409, **dict(params, nonce="old"))
        self.assertEqual(old, f.c.call("planner", "delivery.decide", **params))
        f.consent("qa")
        f.read()
        f.alerts(False)
        f.assign()
        f.c.call("planner", "delivery.decide", 409, **dict(params, nonce="moved"))
        f.c.call("planner", "delivery.decide", 404, **dict(params, dispatch="other"))
        f.c.call("planner", "delivery.decide", 400, **dict(params, active=1))
        f.c.call("planner", "delivery.inspect", 400, **f.link, actor="qa")
        self.assertEqual(
            f.a.one(
                "SELECT count(*) FROM tool_audit WHERE op LIKE 'inventory_notice.%'"
            )[0],
            3,
        )

    def test_no_source_approval_no_witness_or_unbound_confirmation(self):
        f = self.start(issuer_route=False)
        f.assign()
        for who in SIGNERS:
            f.consent(who)
        f.read(status=403)
        self.assertEqual(count(f.a), 0)
        f.assign(delivery=False)
        plain = f.read()
        self.assertEqual(plain["comparison"], "conflict")
        self.assertFalse({"required", "shortfall"}.intersection(plain))
        f.alerts(False)
        for who in SIGNERS:
            f.c.call(who, "delivery.inspect", 404, **f.link)

    def test_tampered_proof_does_not_downgrade_to_an_ordinary_preview(self):
        f = self.start(partner=ChangedProof)
        for fault in ("missing", "other"):
            f.owner.fault = fault
            f.assign()
            for who in SIGNERS:
                f.consent(who)
            f.read(status=403)
            f.alerts(False)
        self.assertEqual(f.owner.book.counts()["verified"], 2)
        self.assertEqual(count(f.a), 0)

    def test_source_content_and_confirmation_are_not_interchangeable(self):
        f = self.start()
        self.short(f)
        current = f.c.call("planner", "field.get", doc=f.doc, topic="stock.required")
        f.c.call(
            "planner",
            "field.set",
            doc=f.doc,
            topic="stock.required",
            version=f.version,
            value="42",
            expected=current["event"],
        )
        f.alerts(False)
        f.c.call("qa", "erp.check", 409, scope=f.scope)

    def test_single_employee_cannot_opt_in_for_both_roles(self):
        f = self.start()
        current = f.c.call("qa", "field.get", doc=f.doc, topic="stock.required")
        f.c.call(
            "qa",
            "field.set",
            doc=f.doc,
            topic="stock.required",
            version=f.version,
            value="42",
            expected=current["event"],
        )
        f.assign()
        for who in SIGNERS:
            f.c.call(who, "delivery.inspect", 404, **f.link)
        self.assertEqual(f.read()["comparison"], "conflict")
        f.alerts(False)

    def test_date_conflict_and_new_date_decision_cannot_inherit_approvals(self):
        f = self.start()
        self.short(f)
        slot, who, topic, value = DATES[1]
        event = f.c.call(who, "field.get", doc=f.dates[slot][0], topic=topic)["event"]
        later = f.date(slot, who, topic, "2030-01-08", expected=event)
        f.alerts(False)
        f.date(slot, who, topic, value, expected=later)
        f.alerts(False)
        for who in SIGNERS:
            f.consent(who)
        f.alerts(True)

    def test_target_permission_roundtrip_requires_fresh_route(self):
        f = self.start()
        self.short(f)
        old = route(f.a, **f.link)
        for i, active in enumerate((False, True)):
            f.a.rule(
                SALES,
                f.link["target"],
                "p:manager",
                "edit",
                active,
                None,
                "acl-" + str(i),
            )
        self.assertNotEqual(route(f.a, **f.link), old)
        f.alerts(False)
        f.assign()
        f.read(status=403)
        f.alerts(False)

    def test_expiry_also_removes_prepared_alarms_and_their_old_links(self):
        now = [time.time()]
        f = self.start(clock=lambda: now[0])
        day = self.short(f)
        f.c.call(
            SALES,
            "briefing.mark",
            revision=day["briefing"]["revision"],
            return_at=now[0] + 90,
            nonce="mark",
        )
        with f.a.cv:
            f.a._day(SALES, now[0] + 90, ahead=True)
            self.assertIn(SALES, f.a._prepared)
        previous = f.c.call(SALES, "workday.get")
        # The upstream receipt starts its own lifetime after the setup calls.
        until = f.a.erp._facts[f.scope].valid_until
        self.assertGreater(until, now[0])
        now[0] = until
        f.alerts(False)
        f.c.call(
            SALES,
            "workday.trace",
            409,
            revision=previous["revision"],
            ref=warnings(previous)[0]["ref"],
        )

    def test_old_permission_cannot_authorize_a_notice_after_the_read_expires(self):
        now = [time.time()]
        f = self.start(clock=lambda: now[0])
        f.assign()
        f.consent("qa")
        f.read()
        pending = f.c.call("planner", "delivery.inspect", **f.link)
        now[0] = f.a.erp._facts[f.scope].valid_until
        self.assertLess(now[0], pending["expires"])
        f.c.call("planner", "delivery.inspect", 409, **f.link)
        f.c.call(
            "planner",
            "delivery.decide",
            409,
            **f.link,
            active=True,
            pin=pending["pin"],
            nonce="stale-preview",
        )
        f.alerts(False)

    def test_preview_only_registers_with_an_independent_revocable_port(self):
        f = self.start()
        f.assign()
        f.port.verifier = None
        f.c.call("qa", "workspace.read", 503, job=f.job)
        f.alerts(False)
        self.assertEqual(f.owner.book.counts()["issued"], 0)
