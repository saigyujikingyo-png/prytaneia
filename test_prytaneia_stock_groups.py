"""Opt-in aggregation of independent, still-authorized inventory previews."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from central import Rejected, encode
from office_briefing import ranking_input
from qa_stock_groups import (
    ROUTE,
    VISIBLE,
    example,
    notified,
    signals,
    single_steward,
    trial,
)

from qa_service_recovery import store
from office_web import Handler
from office_files import sha
from office_availability import PREVIEW_PATH
from office_inventory_source import GroupRight, bind
from test_prytaneia_inventory_source import (
    BODY,
    CHALLENGE,
    CONTEXT,
    DENIED,
    FIELDS,
    QUESTION,
    RIGHT,
)


class ConfirmingOwner(unittest.TestCase):
    def setUp(self):
        permit = bind(RIGHT, FIELDS, now=100)
        self.ordinary = permit.observe(
            RIGHT, QUESTION, BODY, now=105, revision=17, valid_until=132
        )
        self.right = GroupRight(
            right=RIGHT.fingerprint(),
            inventory_scope=permit.inventory_scope,
            revision=17,
            group_sha256=sha(b"approved order pair and routing team"),
            balance_sha256=sha(b"same eligible unreserved stock at revision 17"),
            demand_sha256=sha(b"outstanding line 1"),
        )
        self.message = dict(CHALLENGE, group_sha256=self.right.group_sha256)
        self.fields = dict(
            FIELDS,
            prytaneia_read=encode(dict(CONTEXT, group_sha256=self.right.group_sha256)),
        )
        grouped = bind(RIGHT, self.fields, now=100, group_for=lambda handle: self.right)
        self.observation = grouped.observe(
            RIGHT,
            QUESTION,
            BODY,
            now=105,
            revision=17,
            valid_until=132,
            group=self.right,
        )

    def confirm(self, message, right):
        return self.observation.proof(
            RIGHT, message, now=106, current_revision=17, group=right
        )

    def test_only_source_supplies_the_balance_and_demand_identities(self):
        ordinary = self.ordinary.proof(RIGHT, CHALLENGE, now=106, current_revision=17)
        proof = self.confirm(self.message, self.right)
        self.assertEqual(
            proof,
            dict(
                ordinary,
                group_sha256=self.right.group_sha256,
                demand_sha256=self.right.demand_sha256,
                balance_sha256=self.right.balance_sha256,
            ),
        )
        self.assertRaises(DENIED, self.confirm, self.message, None)
        self.assertRaises(DENIED, self.confirm, CHALLENGE, self.right)
        for override in (
            dict(group_sha256=sha(b"other pair")),
            dict(demand_sha256=self.right.demand_sha256),
            dict(balance_sha256=self.right.balance_sha256),
            dict(required_quantity="0"),
        ):
            self.assertRaises(DENIED, self.confirm, self.message | override, self.right)

    def test_owner_pins_are_fixed_before_the_first_read(self):
        def resolver(handle):
            return self.right

        self.assertRaises(DENIED, bind, RIGHT, self.fields, now=100)
        self.assertRaises(DENIED, bind, RIGHT, FIELDS, now=100, group_for=resolver)
        ordinary = bind(RIGHT, FIELDS, now=100)
        self.assertRaises(
            DENIED,
            ordinary.observe,
            RIGHT,
            QUESTION,
            BODY,
            now=105,
            revision=17,
            valid_until=130,
            group=self.right,
        )
        p = self.observation.permit
        self.assertEqual(p.claims()["group_sha256"], self.right.group_sha256)
        self.assertNotIn("balance_sha256", p.claims())
        for wrong in (
            None,
            replace(self.right, balance_sha256=sha(b"other")),
            replace(self.right, demand_sha256=sha(b"other")),
        ):
            self.assertRaises(
                DENIED,
                p.question,
                RIGHT,
                "POST",
                PREVIEW_PATH,
                QUESTION,
                now=105,
                group=wrong,
            )
            self.assertRaises(DENIED, self.confirm, self.message, wrong)
        self.assertRaises(
            DENIED,
            p.observe,
            RIGHT,
            QUESTION,
            BODY,
            now=105,
            revision=18,
            valid_until=130,
            group=self.right,
        )

    def test_group_authority_is_narrower_than_the_individual_read(self):
        for override in (
            dict(right=sha(b"different employee or generation")),
            dict(inventory_scope="different-grant"),
            dict(revision=16),
            dict(revision=17.0),
            dict(group_sha256=sha(b"other audience")),
            dict(demand_sha256=""),
            dict(balance_sha256=None),
        ):
            with self.subTest(override=override):
                self.assertRaises(
                    DENIED, self.confirm, self.message, replace(self.right, **override)
                )


class DeskTests(unittest.TestCase):
    def open(self, *args, **kwargs):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        return stack.enter_context(trial(self.root, *args, **kwargs))

    def pointer(self, f, person="lead"):
        day = f.client.call(person, "workday.get")
        (cue,) = signals(day)
        return dict(ref=cue["ref"], revision=day["revision"])

    def test_ten_person_exercise(self):
        report = example()
        self.assertEqual(report["desks"], 10)
        self.assertEqual(report["changed"], list(VISIBLE))
        self.assertEqual(report["shortfall"], "8")
        self.assertEqual(
            report["source"], dict(issued=4, spent=4, verified=4, recorded=4, revoked=1)
        )

    def test_one_steward_still_confirms_each_assigned_order(self):
        result = single_steward()
        self.assertEqual(
            result["source"],
            dict(issued=16, spent=16, verified=16, recorded=16, revoked=0),
        )
        self.assertEqual(result["after_16"], list(VISIBLE))

    def test_preassigned_desk_is_not_a_wildcard_catalog(self):
        f = self.open(one_operator=True)
        a, b = f.orders
        erp = f.app.erp
        employee = f.port.workspaces.for_host(a.session)
        left = (a.source, a.target, "product", a.item)
        right = (b.source, b.target, "product", b.item)
        for entries in (
            [left],
            [left, right] * 9,
            [left, left],
            [left, (*right[:3], a.item)],
            [left, right],
        ):
            with self.assertRaises(Rejected):
                erp.stock_workspace(
                    employee.token,
                    a.item.company,
                    policy_revision="plan-1",
                    orders=entries,
                )
        args = dict(
            document=a.source,
            purpose="offer",
            view="inventory.available",
            resource=a.item.resource,
            expires=f.app.now() + 60,
            target=a.target,
            slot="product",
        )
        for override in (
            dict(target=None, slot=None),
            dict(onward={}),
            dict(target=b.target),
            dict(view="other"),
            dict(resource="other"),
            dict(purpose="other"),
        ):
            self.assertRaises(Rejected, erp.delegate, a.desk, **(args | override))
        self.assertRaises(
            Rejected, f.port.offer, a.session, a.run, scope=a.scope, item=b.item
        )
        self.assertRaises(
            Rejected,
            erp.post,
            a.item.company,
            a.item.resource,
            "inventory.available",
            1,
            scope=a.scope,
            revision=1,
            data=dict(quantity="42", unit="kg"),
            valid_until=f.app.now() + 20,
            snapshot=True,
        )
        self.assertEqual(f.provider.book.counts()["issued"], 0)
        f.pair()
        self.assertEqual(notified(f.panel()), list(VISIBLE))
        f.client.issue(a.actor, a.source, "new order", parent=a.version)
        self.assertRaises(Rejected, erp.delegate, a.desk, **args)
        self.assertFalse(notified(f.panel()))

    def test_owner_withdraws_only_one_of_a_stewards_reads(self):
        f = self.open(one_operator=True)
        f.pair()
        link = self.pointer(f)
        book = f.provider.book
        book.authorize(None, source=2)
        self.assertEqual(book.withdrawals(), [f.orders[1].scope])
        f.client.call("lead", "workday.trace", 409, **link)
        self.assertFalse(notified(f.panel()))
        self.assertEqual(f.read(0)["comparison"], "compatible")
        self.assertEqual(book.counts()["issued"], 2)

    def test_one_job_one_consent_no_silent_upgrade(self):
        f = self.open()
        group = f.plan()
        f.approve(group)
        f.offer(group)
        a, b = f.orders
        self.assertEqual(set(a.review), {"pin", "team", "discloses", "use"})
        self.assertEqual(a.review["team"], ROUTE)
        self.assertEqual(a.review["use"], "combined_shortfall")
        self.assertNotEqual(a.review["pin"], b.review["pin"])
        for private in (group.pin, b.item.order, b.scope, b.source, b.target):
            self.assertNotIn(private, encode(a.review))
        for approval in (
            {},
            dict(accept_stock=True),
            dict(accept_stock=b.review["pin"]),
            dict(accept_stock=group.pin),
        ):
            f.client.call(a.actor, "workspace.read", 409, job=a.handle, **approval)
        f.client.call(
            b.actor, "workspace.read", 404, job=a.handle, accept_stock=a.review["pin"]
        )
        f.client.call(a.actor, "workspace.read", 400, job=a.handle, group=group.pin)
        self.assertEqual(f.provider.book.counts()["issued"], 0)
        f.process(0)
        f.process(0, 404)
        self.assertEqual(f.provider.book.counts()["verified"], 1)
        self.assertFalse(notified(f.panel()))
        f.process(1)
        self.assertEqual(notified(f.panel()), list(VISIBLE))
        self.assertRaises(Rejected, f.plan)
        f.grant()
        f.offer()
        self.assertIsNone(a.review)
        f.client.call(
            a.actor, "workspace.read", 400, job=a.handle, accept_stock=group.pin
        )
        f.process(0)
        self.assertFalse(notified(f.panel()))

    def test_group_cannot_widen_individual_rights(self):
        f = self.open()
        a, b = f.orders
        build = f.port.stock_plan
        group = f.plan()
        self.assertEqual(group, build(ROUTE, [b.entry(), a.entry()]))
        for wrong in (
            [],
            [a.entry()],
            [a.entry(), a.entry()],
            [a.entry()] * 17,
            [a.entry(), b.entry()[:3]],
            [a.entry(), (*b.entry()[:3], a.item)],
        ):
            self.assertRaises(Rejected, build, ROUTE, wrong)
        for team in ("unknown", "quality"):
            self.assertRaises(Rejected, build, team, [a.entry(), b.entry()])
        self.assertRaises(Rejected, replace, group, lines=(group.lines[0],) * 2)
        for wrong in (
            replace(group, domain=sha(b"other stock")),
            replace(group, team="quality"),
        ):
            self.assertRaises(Rejected, f.offer, wrong)
        f.grant(sharing=False)
        self.assertRaises(Rejected, f.plan)
        self.assertRaises(Rejected, f.offer, group)
        f.grant()
        newer = f.plan()
        self.assertNotEqual(newer.pin, group.pin)
        self.assertRaises(Rejected, f.offer, group)
        with patch.object(f.port, "verifier", None):
            self.assertRaises(Rejected, f.plan)
        self.assertEqual(f.provider.book.counts()["issued"], 0)

    def test_result_routes_only_to_live_coordinators(self):
        f = self.open()
        group = f.pair()
        c = f.client
        days = f.panel()
        o = f.orders[0]
        lead = days["lead"]
        ptr = self.pointer(f)
        self.assertEqual(lead["first"], ptr["ref"])
        result = c.call("lead", "workday.trace", **ptr)
        self.assertEqual(
            result,
            dict(
                kind="inventory",
                operation="flow.get",
                jobs=[dict(doc=r.doc, slot="product") for r in group.lines],
                shortfall="8",
                unit="kg",
                preview_only=True,
            ),
        )
        for person in (
            "clerk",
            "editor",
            "bookkeeper",
            "buyer",
            "viewer",
            "manager",
            o.actor,
        ):
            c.call(
                person,
                "workday.trace",
                404,
                ref=ptr["ref"],
                revision=days[person]["revision"],
            )
        c.call("lead", "shared.get", 404, ref=ptr["ref"])
        public = encode([lead, result, ranking_input(lead["briefing"])])
        for hidden in (
            group.pin,
            group.team,
            "required_quantity",
            "private-A",
            "LOT-12",
            '"30"',
            '"20"',
            '"42"',
        ):
            self.assertNotIn(hidden, public)
        self.assertNotIn("combined_shortfall", encode(ranking_input(lead["briefing"])))
        for i, o in enumerate(f.orders):
            for hidden in (o.source, o.scope, o.item.order, o.subject, o.item.sku):
                self.assertNotIn(hidden, public)
            own = f.read(i)
            self.assertIsNone(own["anchor"])
            self.assertTrue(own["preview_only"])
            c.call("lead", "erp.check", 404, scope=o.scope)
            flow = c.call("lead", "flow.get", doc=o.target)
            self.assertEqual(flow["edges"][0]["contacts"], [])
            self.assertFalse(flow["nodes"][0]["inputs_ready"])
        self.assertEqual(f.app.one("SELECT count(*) FROM proposals")[0], 0)
        rows = list(
            f.app.db.execute(
                "SELECT sources FROM tool_audit WHERE op='erp.inventory.preview'"
            )
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            audit = json.loads(row[0])["stock_group"]
            self.assertEqual(set(audit), {"group", "demand", "balance", "stock"})
            self.assertEqual(audit["group"], group.pin)
            self.assertTrue(all(len(v) == 64 for v in audit.values()))

    def test_cannot_sum_twice_or_mix_balances_revisions_and_lots(self):
        for wrong in ("demand", "balance", "revision", "lots", "unconfirmed"):
            with (
                self.subTest(wrong=wrong),
                tempfile.TemporaryDirectory() as d,
                trial(Path(d)) as f,
            ):
                book = f.provider.book
                group = f.plan()
                with book.transaction() as db:
                    if wrong == "revision":
                        db.execute("UPDATE source SET revision=revision+1 WHERE id=2")
                    if wrong in ("lots", "unconfirmed"):
                        body = json.loads(
                            db.execute("SELECT body FROM source WHERE id=2").fetchone()[
                                0
                            ]
                        )
                        if wrong == "lots":
                            body["buckets"][0].update(lot_id=99, lot_no="LOT-99")
                        else:
                            body.update(
                                unknown_movement_count=1,
                                status="warning_unknown_movements",
                            )
                        db.execute(
                            "UPDATE source SET body=? WHERE id=2",
                            (encode(body).encode(),),
                        )
                f.approve(group, demand="same-demand" if wrong == "demand" else None)
                if wrong == "balance":
                    self.amend(f, 1, balance_sha256=sha(b"another balance"))
                f.offer(group)
                f.process(0)
                f.process(1)
                self.assertEqual(book.counts()["verified"], 2)
                self.assertFalse(notified(f.panel()))
                if wrong != "unconfirmed":
                    for i in (0, 1):
                        self.assertEqual(f.read(i)["comparison"], "compatible")

    @staticmethod
    def amend(f, i, **fields):
        key = (f.orders[i].scope,)
        with f.provider.book.transaction() as db:
            row = db.execute(
                "SELECT approval FROM consents WHERE handle=?", key
            ).fetchone()
            db.execute(
                "UPDATE consents SET approval=? WHERE handle=?",
                (encode(json.loads(row[0]) | fields), *key),
            )

    def test_mismatched_owner_consent_burns_only_that_job(self):
        f = self.open()
        group = f.plan()
        f.approve(group)
        self.amend(f, 1, group_sha256=sha(b"unrelated"))
        f.offer(group)
        f.process(0)
        f.process(1, 403)
        f.process(1, 404)
        self.assertEqual(
            f.provider.book.counts(),
            dict(issued=1, spent=1, recorded=1, verified=1, revoked=0),
        )
        self.assertEqual(f.read(0)["comparison"], "compatible")
        self.assertFalse(notified(f.panel()))

    def test_no_subset_or_implicit_recovery(self):
        f = self.open(("30", "20", "15"))
        group = f.plan()
        f.approve(group)
        f.offer(group)
        f.process(1)
        f.process(0)
        # Already over the balance, but not the approved calculation.
        self.assertFalse(notified(f.panel()))
        f.process(2)
        ptr = self.pointer(f)
        current = f.client.call("lead", "workday.trace", **ptr)
        self.assertEqual(current["shortfall"], "23")
        self.assertEqual(len(current["jobs"]), 3)
        f.provider.book.revoke(f.orders[2].scope)
        self.assertFalse(notified(f.panel()))
        f.client.call("lead", "workday.trace", 409, **ptr)
        f.grant()
        self.assertFalse(notified(f.panel()))
        f.pair()
        self.assertEqual(notified(f.panel()), list(VISIBLE))
        f.client.call("lead", "workday.trace", 409, **ptr)

    def test_equal_requirements_different_orders_and_fractional_units(self):
        for quantity, gap in (
            (("21", "21"), None),
            (("22", "22"), "2"),
            (("20", "22.000001"), "0.000001"),
        ):
            with (
                self.subTest(quantity=quantity),
                tempfile.TemporaryDirectory() as d,
                trial(Path(d), quantity) as f,
            ):
                f.pair()
                if gap:
                    self.assertEqual(
                        f.client.call("lead", "workday.trace", **self.pointer(f))[
                            "shortfall"
                        ],
                        gap,
                    )
                else:
                    self.assertFalse(notified(f.panel()))

    def test_replaced_original_in_flight_is_not_sent(self):
        old = Handler.send_parts
        for op in ("workday.trace", "workday.get", "briefing"):
            with (
                self.subTest(op=op),
                tempfile.TemporaryDirectory() as d,
                trial(Path(d)) as f,
            ):
                group = f.pair()
                ptr = self.pointer(f)
                file = f.app.store.path(group.lines[-1].original)
                interrupted = []

                def replace_before_headers(handler, status, parts, length, mime, guard):
                    if status == 200 and handler.path == "/api/" + op and guard:
                        interrupted.append(True)
                        file.unlink()
                    return old(handler, status, parts, length, mime, guard)

                with patch.object(Handler, "send_parts", replace_before_headers):
                    f.client.call(
                        "lead", op, 409, **(ptr if op == "workday.trace" else {})
                    )
                self.assertEqual(interrupted, [True])
                self.assertFalse(notified(f.panel()))

    def test_before_return_accounts_for_this_coordinators_first_lost_route(self):
        f = self.open()
        app = f.app
        end = app.now() + 12
        app.rule("lead", f.orders[-1].target, "p:clerk", "edit", True, end, "shift-end")
        f.grant()
        f.pair()
        self.assertLess(end + 1, min(f.read(i)["valid_until"] for i in (0, 1)))
        for person in ("editor", "clerk"):
            day = app.workday(person, return_at=end + 1)
            (alert,) = signals(day)
            self.assertEqual(alert["ref"] in day["before_return"], person == "clerk")
        with app.cv, patch.object(app, "now", return_value=end):
            self.assertFalse(signals(app.workday("clerk")))
            self.assertTrue(signals(app.workday("editor")))

    def test_before_return_is_a_live_deadline_not_a_saved_grant(self):
        f = self.open()
        f.pair()
        a = f.app
        now = a.now()
        until = min(f.read(i)["valid_until"] for i in range(2))
        early = a.workday("lead", return_at=now + 1)
        late = a.workday("lead", return_at=until + 1)
        (item,) = signals(late)
        self.assertNotIn(item["ref"], early["before_return"])
        self.assertIn(item["ref"], late["before_return"])
        self.assertNotIn("expires", item)
        with a.cv:
            a._day("lead", until + 1, ahead=True)
            self.assertIn("lead", a._prepared)
            self.assertNotIn("shortfall", a._prepared["lead"][1])
            with patch.object(a, "now", return_value=until):
                self.assertFalse(signals(a.workday("lead", return_at=until + 1)))
                self.assertRaises(
                    Rejected,
                    a.workday_trace,
                    "lead",
                    late["revision"],
                    item["ref"],
                    return_at=until + 1,
                )

    def test_owner_withdraws_at_proof_and_during_live_wait(self):
        f = self.open()
        group = f.plan()
        f.approve(group)
        f.offer(group)
        f.process(0)
        p = f.provider
        p.handle = f.orders[1].scope
        p.fault = "withdraw_after_proof"
        f.process(1, 403)
        self.assertFalse(notified(f.panel()))
        p.fault = None
        f.grant()
        f.pair()
        c = f.client
        ptr = self.pointer(f)
        since = c.call("lead", "briefing")["revision"]
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(c.call, "lead", "briefing", since=since, wait_ms=3000)
            deadline = time.monotonic() + 2
            while True:
                with f.app.cv:
                    if "lead" in f.app._waiting:
                        break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.005)
            p.book.revoke(f.orders[0].scope)
            f.port.workspaces.sync.refresh()
            after = pending.result(timeout=2)
        self.assertNotEqual(since, after["revision"])
        self.assertNotIn("combined_shortfall", encode(after))
        c.call("lead", "workday.trace", 409, **ptr)

    def test_reconfirmation_and_published_replacement_fence_old_group(self):
        f = self.open()
        f.pair()
        c = f.client
        ptr = self.pointer(f)
        o = f.orders[0]
        live = f.read(0)

        def set_field(topic, value, expected=0):
            return c.call(
                o.actor,
                "field.set",
                doc=o.source,
                version=o.version,
                topic=topic,
                value=value,
                expected=expected,
            )

        set_field("other.note", "unrelated correction")
        self.assertEqual(self.pointer(f), ptr)
        set_field("stock.required", o.quantity, live["event"])
        self.assertFalse(notified(f.panel()))
        c.call("lead", "workday.trace", 409, **ptr)
        f.grant()
        f.pair()
        ptr = self.pointer(f)
        c.issue(o.actor, o.source, "Superseding order", parent=o.version)
        self.assertFalse(notified(f.panel()))
        c.call("lead", "workday.trace", 409, **ptr)

    def test_contact_remains_separate_and_personal_grant_is_rechecked(self):
        f = self.open()
        f.pair()
        c = f.client
        o = f.orders[0]
        ptr = self.pointer(f)
        data = dict(
            doc=o.target, role="source", slot="product", expires=f.app.now() + 90
        )
        view = c.call(o.actor, "contact.preview", **data)
        proof = c.call(
            o.actor, "contact.offer", nonce="introduce", pin=view["pin"], **data
        )

        def contacts(doc):
            return c.call("lead", "flow.get", doc=doc)["edges"][0]["contacts"]

        self.assertEqual([r["person"] for r in contacts(o.target)], [o.actor])
        self.assertFalse(contacts(f.orders[1].target))
        self.assertNotIn(o.actor, encode(c.call("lead", "workday.trace", **ptr)))
        c.call(o.actor, "contact.withdraw", offer=proof["offer"], nonce="stop-contact")
        self.assertFalse(contacts(o.target))
        self.assertEqual(self.pointer(f), ptr)
        old = self.pointer(f, "clerk")
        f.app.rule(
            "lead", o.target, "p:clerk", "discover", False, None, "remove-discovery"
        )
        self.assertFalse(signals(c.call("clerk", "workday.get")))
        c.call("clerk", "workday.trace", 409, **old)

    def test_restart_keeps_audit_without_restoring_authority(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with trial(root) as f:
                f.pair()
                ptr = self.pointer(f)
                counts = f.provider.book.counts()
            with store(root) as reopened:
                self.assertFalse(signals(reopened.workday("lead")))
                self.assertRaises(Rejected, reopened.workday_trace, "lead", **ptr)
                self.assertEqual(
                    reopened.one(
                        "SELECT count(*) FROM tool_audit WHERE op='erp.inventory.preview'"
                    )[0],
                    2,
                )
            self.assertEqual(f.provider.book.counts(), counts)

    def test_atomic_offer_preserves_a_prior_job_on_other_session(self):
        f = self.open()
        plan = f.plan()
        a, b = f.orders
        single = f.port.offer(b.session, b.run, scope=b.scope, item=b.item)
        self.assertRaises(Rejected, f.offer, plan)
        self.assertEqual(f.client.call(a.actor, "workspace.jobs"), {"jobs": []})
        (view,) = f.client.call(b.actor, "workspace.jobs")["jobs"]
        self.assertEqual(view["job"], single)
        self.assertNotIn("stock_review", view)
        self.assertFalse(f.provider.book.counts()["issued"])
        f.client.call(b.actor, "workspace.read", job=single)

    def test_idempotent_batch_and_interleaved_claims(self):
        f = self.open()
        plan = f.plan()
        f.approve(plan)
        f.offer(plan)
        keys = [o.handle for o in f.orders]
        f.offer(plan)
        self.assertEqual(keys, [o.handle for o in f.orders])
        with ThreadPoolExecutor(2) as pool:
            left = pool.submit(f.process, 0)
            right = pool.submit(f.process, 1)
            for future in (left, right):
                future.result(timeout=7)
        self.assertEqual(notified(f.panel()), list(VISIBLE))
        self.assertRaises(Rejected, f.offer, plan)
        self.assertEqual(f.provider.book.counts()["issued"], 2)

    def test_one_agenda_item_retains_a_matching_individual_conflict(self):
        f = self.open(available="22")
        f.pair()
        days = f.panel()
        individual = days["buyer"]
        self.assertFalse(signals(individual))
        self.assertEqual(individual["agenda"][0]["action"], "coordinate")
        day = days["lead"]
        (shared,) = signals(day)
        (single,) = [
            i
            for i in day["briefing"]["items"]
            if i.get("affected") == ["product"] and i["action"] == "coordinate"
        ]
        jobs = [j for j in day["agenda"] if j["action"] == "coordinate"]
        self.assertEqual([j["refs"] for j in jobs], [[shared["ref"], single["ref"]]])
        for item, kind in ((shared, "inventory"), (single, "work")):
            trace = f.client.call(
                "lead", "workday.trace", revision=day["revision"], ref=item["ref"]
            )
            self.assertEqual(trace["kind"], kind)
            if kind == "inventory":
                self.assertEqual(trace["shortfall"], "28")
        f.provider.book.revoke(f.orders[1].scope)
        after = f.panel()
        self.assertFalse(notified(after))
        self.assertEqual(individual, after["buyer"])
        self.assertEqual(after["lead"]["agenda"][0]["refs"], [single["ref"]])

    def test_review_required_stops_the_other_unclaimed_job(self):
        f = self.open()
        group = f.plan()
        book = f.provider.book
        with book.transaction() as db:
            raw = db.execute("SELECT body FROM source WHERE id=1").fetchone()[0]
            body = json.loads(raw)
            body.update(unknown_movement_count=1, status="warning_unknown_movements")
            db.execute("UPDATE source SET body=? WHERE id=1", (encode(body).encode(),))
        f.approve(group)
        f.offer(group)
        f.process(0)
        first = f.read(0)
        self.assertEqual(first["status"], "review_required")
        f.process(1, 409)
        self.assertEqual(book.counts()["issued"], 1)
        self.assertEqual(f.read(0), first)
        self.assertFalse(notified(f.panel()))

    def test_missing_or_replaced_peer_original_prevents_any_claim(self):
        for replace_file in (False, True):
            with (
                self.subTest(replace_file=replace_file),
                tempfile.TemporaryDirectory() as d,
                trial(Path(d)) as f,
            ):
                group = f.plan()
                f.approve(group)
                f.offer(group)
                a, b = f.orders
                line = next(line for line in group.lines if line.scope == a.scope)
                file = f.app.store.path(line.original)
                size = file.stat().st_size
                file.unlink()
                if replace_file:
                    file.write_bytes(b"x" * size)
                # Claim the unaffected order directly, without refreshing jobs.
                f.process(1, 409)
                f.process(1, 404)
                self.assertEqual(f.client.call(a.actor, "workspace.jobs")["jobs"], [])
                self.assertEqual(f.provider.book.counts()["issued"], 0)
                self.assertFalse(notified(f.panel()))

    def test_sibling_withdrawal_stops_unclaimed_reads_before_exchange(self):
        f = self.open()
        group = f.plan()
        f.approve(group)
        f.offer(group)
        f.process(0)
        f.provider.book.revoke(f.orders[0].scope)
        f.process(1, 409)
        f.process(1, 404)
        self.assertEqual(
            f.provider.book.counts(),
            dict(issued=1, spent=1, recorded=1, verified=1, revoked=1),
        )
        self.assertFalse(notified(f.panel()))

    def test_sibling_field_edit_or_logout_drops_whole_pending_set(self):
        for action in ("edit", "close"):
            with (
                self.subTest(action=action),
                tempfile.TemporaryDirectory() as d,
                trial(Path(d)) as f,
            ):
                group = f.plan()
                f.approve(group)
                f.offer(group)
                first, second = f.orders
                if action == "edit":
                    line = next(r for r in group.lines if r.scope == first.scope)
                    f.client.call(
                        first.actor,
                        "field.set",
                        doc=first.source,
                        version=first.version,
                        topic="stock.required",
                        value="29",
                        expected=line.evidence.event,
                    )
                else:
                    f.client.call(first.actor, "workspace.close")
                self.assertEqual(
                    f.client.call(second.actor, "workspace.jobs"), {"jobs": []}
                )
                self.assertEqual(f.provider.book.counts()["issued"], 0)
