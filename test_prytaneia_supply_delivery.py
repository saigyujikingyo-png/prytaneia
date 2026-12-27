"""Joint plans must not widen a stock-only authorization or onward view."""

from contextlib import ExitStack
from dataclasses import replace
import json
import time
import unittest

from central import encode
from office_supply import HEADER
from qa_inventory_delivery import DATES, SALES, SIGNERS, TEAM, Workshop
from qa_service_recovery import count
from qa_supply_delivery import SupplyPartner, example, sign


class Mismatch(SupplyPartner):
    def prove(self, *args):
        reply = super().prove(*args)
        data = json.loads(reply.body)
        if self.fault == "omit":
            del data["supply"]
        if self.fault == "swap":
            data["supply"]["works"][0]["priority"] = 2
        reply.body = encode(data).encode()
        return reply

    def read(self, *args, **kwargs):
        response = super().read(*args, **kwargs)
        if self.fault == "extra":
            response.headers[HEADER] = "1" * 64
        return response


class SupplyDelivery(unittest.TestCase):
    def start(self, *, case="late", partner=SupplyPartner, **options):
        stack = ExitStack()
        self.addCleanup(stack.close)
        f = stack.enter_context(
            Workshop().start(partner=partner, joint=True, **options)
        )
        stack.enter_context(f.session())
        f.owner.advance(case)
        return f

    def test_reference_matrix_ten_desks(self):
        output = example()
        self.assertEqual(output["desks"], 10)
        self.assertEqual(
            output["source"], dict(issued=7, spent=7, verified=7, recorded=7, revoked=6)
        )
        self.assertEqual(
            [r["review_delivery"] for r in output["cases"]], [1, 1, 1, 1, 1, 0, 0]
        )
        self.assertEqual(
            [r["days_late"] for r in output["cases"]], [None, None, None, 1, 0, 0, 0]
        )

    def test_the_joint_issuer_cannot_grant_a_plain_job_or_vice_versa(self):
        f = self.start()
        f.assign(delivery=False)
        f.read(status=403)
        self.assertEqual(f.owner.book.counts()["issued"], 0)
        f.owner.book.authorize(replace(f.owner.authority, joint=False))
        sign(f)
        f.read(status=403)
        f.alerts(False)
        self.assertEqual(f.owner.book.counts()["issued"], 0)

    def test_plan_sha_required_on_both_edges_and_no_replay(self):
        f = self.start(partner=Mismatch)
        for fault, status in (
            ("omit", 403),
            ("missing_plan", 502),
            ("changed_plan", 502),
            ("swap", 502),
        ):
            with self.subTest(fault=fault):
                f.owner.fault = fault
                sign(f)
                f.read(status=status)
                f.c.call("qa", "workspace.read", 404, job=f.job)
                f.alerts(False)
        self.assertEqual(count(f.a), 0)
        self.assertEqual(f.owner.book.counts()["spent"], 4)

    def test_ordinary_preview_rejects_unrequested_evidence(self):
        with Workshop().start(partner=Mismatch) as f, f.session():
            f.owner.fault = "extra"
            sign(f)
            f.read(status=502)
            f.alerts(False)

    def test_same_revision_different_plan_quarantines_both(self):
        f = self.start()
        sign(f)
        f.read()
        f.alerts(True)
        f.owner.cases[-1] = "covered"
        sign(f)
        f.read(status=409)
        f.alerts(False)
        f.owner.cases[-1] = "late"
        sign(f)
        f.read(status=409)
        f.alerts(False)
        f.owner.advance("late")
        sign(f)
        f.read()
        f.alerts(True)

    def test_grants_are_ephemeral_and_audits_do_not_persist_the_plan(self):
        with Workshop().start(partner=SupplyPartner, joint=True) as f:
            f.owner.advance("late")
            with f.session():
                sign(f)
                result = f.read()
                f.alerts(True)
                prior = f.scope
                self.assertFalse(
                    {
                        "supply",
                        "supply_digest",
                        "works",
                        "loads",
                        "due",
                        "days_late",
                        "promised",
                    }.intersection(result)
                )
                self.assertEqual(
                    set(result["supply_review"]),
                    {"state", "planned_on", "reasons", "advisory_only"},
                )
                self.assertTrue(result["supply_review"]["advisory_only"])
                self.assertIsNone(result["anchor"])
                entry = f.a.one(
                    "SELECT sources FROM tool_audit WHERE op='erp.inventory.preview'"
                )[0]
                self.assertEqual(len(json.loads(entry)["supply_digest"]), 64)
                for value in (
                    "carrier-42",
                    "load_received",
                    "line-1",
                    "raw-1",
                    "swap-42",
                    "2030-01-03",
                ):
                    self.assertNotIn(value, entry)
            with f.session(first=False):
                f.c.call("qa", "erp.check", 404, scope=prior)
                f.c.call("qa", "workspace.read", 404, job=f.job)
                f.alerts(False)
                self.assertEqual(count(f.a), 1)

    def test_sales_never_sees_supply_quantities_or_schedules(self):
        f = self.start()
        f.assign()
        f.consent("qa")
        result = f.read()
        f.alerts(False)
        for who in TEAM:
            if who != "qa":
                f.c.call(who, "erp.check", 404, scope=f.scope)
        f.consent("planner")
        sales = f.alerts(True)
        self.assertEqual(result["supply_review"]["planned_on"], "2030-01-03")
        for value in (
            "supply_review",
            "stock.required",
            "raw-1",
            "carrier-42",
            "job-42",
            "shift-2",
            "2030-01-03",
            "later_slot",
            "transit",
            "production",
            "substitution",
            "shortfall",
        ):
            self.assertNotIn(value, encode(sales))
        for who in SIGNERS:
            f.consent(who, False)
            f.alerts(False)
            f.consent(who)
            f.alerts(True)
        f.owner.withdraw()
        f.alerts(False)
        f.c.call("qa", "erp.check", 404, scope=f.scope)

    def test_no_secondary_cause_leak_or_double_notification(self):
        f = self.start(with_parts=True)
        sign(f)
        f.read()
        single = f.alerts(True)
        event = f.materials("2029-12-29")
        self.assertEqual(single, f.alerts(True))
        f.consent("planner", False)
        self.assertEqual(single, f.alerts(True))
        f.materials("2029-12-28", previous=event)
        f.alerts(False)

    def test_changed_schedule_preserves_stock_shortage_but_not_consent(self):
        f = self.start()
        sign(f)
        result = f.read()
        f.alerts(True)
        f.owner.advance("covered")
        f.c.call("qa", "erp.check", 404, scope=f.scope)
        f.assign()
        current = f.read()
        self.assertEqual(result["data"], current["data"])
        self.assertNotEqual(result["supply_review"], current["supply_review"])
        for person in SIGNERS:
            offer = f.c.call(person, "delivery.inspect", **f.link)
            self.assertEqual(offer["use"], "supply_delivery_v1")
            self.assertFalse(offer["active"])
            f.consent(person)
        f.alerts(False)

    def test_promised_date_is_local_and_requires_consent_again(self):
        f = self.start()
        sign(f)
        f.read()
        f.alerts(True)
        slot, who, topic, _ = DATES[0]
        event = f.c.call(who, "field.get", doc=f.dates[slot][0], topic=topic)["event"]
        other = f.date(slot, who, topic, "2030-01-04", expected=event)
        f.alerts(False)
        for person in SIGNERS:
            f.consent(person)
        f.alerts(False)
        f.date(slot, who, topic, "2030-01-02", expected=other)
        f.alerts(False)
        for person in SIGNERS:
            f.consent(person)
        f.alerts(True)
        self.assertEqual(f.owner.book.counts()["issued"], 1)

    def test_expired_estimate_cannot_be_reused(self):
        now = [time.time()]
        f = self.start(clock=lambda: now[0])
        sign(f)
        f.read()
        day = f.alerts(True)
        notice = next(
            x for x in day["briefing"]["items"] if x["action"] == "review_delivery"
        )
        # The upstream receipt starts its own lifetime after the setup calls.
        until = f.a.erp._facts[f.scope].valid_until
        self.assertGreater(until, now[0])
        now[0] = until
        f.alerts(False)
        f.c.call(
            SALES, "workday.trace", 409, revision=day["revision"], ref=notice["ref"]
        )
        f.c.call("qa", "erp.check", 409, scope=f.scope)
