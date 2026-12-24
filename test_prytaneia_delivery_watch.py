"""Approval, privacy and interruption boundaries of the delivery review signal."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from central import Rejected, encode
from office_briefing import ranking_input
from office_web import Handler
from qa_coordination import Client
from qa_delivery_watch import LATE, SHORT, VALUES, Workshop, run, warnings
from qa_order_signals import RULES, STAFF, units


def reviews(day):
    return warnings(day["briefing"]["items"])


class DeliveryReview(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def start(
        self, *, arrival=LATE, stock=VALUES["available"], record=False, watch=True
    ):
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        f = self.stack.enter_context(
            Workshop(root, record=record, watch=watch).session()
        )
        f.initial(arrival=arrival, stock=stock)
        return f

    def test_ten_real_desks_keep_existing_actions_across_restarts(self):
        off, on = run(False), run(True)
        self.assertEqual(off["people"], 10)
        self.assertEqual(on["people"], 10)
        self.assertEqual(len(on["samples"]), 12)
        for old, new in zip(off["samples"], on["samples"], strict=True):
            self.assertEqual(old, dict(new, review=[]))
        self.assertEqual(on["changed_on_permission"], ["buyer", "production", "sales"])
        self.assertEqual(off["changed_on_permission"], ["buyer", "production"])
        self.assertEqual(
            [s["stage"] for s in on["samples"] if s["review"]],
            [
                "two_days_late",
                "both_risks",
                "only_stock",
                "back_at_desk",
                "aligned_again",
                "current_shortage",
            ],
        )

    def test_every_issuer_must_approve_and_can_stop_just_this_use(self):
        f = self.start()
        for slot in ("start", "arrival", "demand", "available"):
            with self.subTest(slot=slot):
                if slot == "demand":
                    f.update("arrival", VALUES["arrival"])
                    f.update("available", SHORT)
                self.assertTrue(f.inspect(slot)["shared_approved"])
                self.assertEqual(len(reviews(f.day())), 1)
                f.release(slot, share=False)
                self.assertFalse(f.inspect(slot)["shared_approved"])
                self.assertEqual(reviews(f.day()), [])
                # The original conflict remains visible to its own coordinator.
                self.assertIn(
                    f.steps[slot],
                    [
                        x.get("comparison")
                        for x in f.day("production")["briefing"]["items"]
                    ],
                )
                f.release(slot)
                self.assertTrue(f.inspect(slot)["shared_approved"])
                self.assertEqual(len(reviews(f.day())), 1)

    def test_no_plaintext_join_on_one_sided_approval_or_wrong_audience(self):
        f = self.start()
        a = f.app
        f.release("arrival", share=False)
        f.release("demand", share=False)
        protected = {f.events[k] for k in ("arrival", "start", "available", "demand")}
        calls = []
        original = a._confirmed_value

        def spy(event, digest):
            calls.append(event)
            return original(event, digest)

        with patch.object(a, "_confirmed_value", spy):
            self.assertEqual(reviews(f.day()), [])
            self.assertTrue(calls)
            self.assertTrue(protected.isdisjoint(calls))
        f.release("arrival")
        calls.clear()
        with patch.object(a, "_confirmed_value", spy):
            for actor in (
                "manager",
                "finance1",
                "export",
                "quality",
                "finance2",
                "admin",
            ):
                self.assertFalse(reviews(f.day(actor)))
            self.assertTrue(protected.isdisjoint(calls))
            self.assertTrue(reviews(f.day()))
            self.assertTrue({f.events["arrival"], f.events["start"]} <= set(calls))

    def test_sales_cannot_walk_prerequisites_or_turn_the_signal_into_a_command(self):
        f = self.start(stock=SHORT)
        desk = f.day()
        (signal,) = reviews(desk)
        ref = signal["ref"]
        trace = f.trace(desk)
        self.assertEqual(trace["contacts"], [])
        self.assertEqual(
            set(trace),
            {"kind", "doc", "dispatch", "slot", "operation", "state", "contacts"},
        )
        self.assertFalse(reviews(f.day("production")))
        body = [desk, trace]
        for op in ("flow.get", "basis.get"):
            for target in ("parts", "balance"):
                f.call("sales", op, 404, doc=f.jobs[target])
            body.append(f.call("sales", op, doc=f.jobs["shipment"]))
        body.append(f.call("sales", "handover"))
        for k in ("parts", "balance", "arrival", "available", "start", "demand"):
            value = f.jobs.get(k) or f.rows[k]["source"]
            self.assertNotIn(value, encode(body))
        for secret in (
            "buyer",
            "warehouse",
            "M7",
            LATE,
            "17.00",
            "purchase.expected_on",
            "allow_days",
            "shortfall",
        ):
            self.assertNotIn(secret, encode(body))
        for actor in set(STAFF) - {"sales"}:
            f.trace(desk, actor, 409)
        f.call("sales", "followup.preview", 404, ref=ref)
        f.call("sales", "shared.get", 404, ref=ref)
        f.call(
            "sales",
            "comparison.get",
            409,
            doc=f.jobs["shipment"],
            comparison="shipment",
            ref=ref,
        )
        f.call(
            "sales",
            "workday.trace",
            400,
            ref=ref,
            revision=desk["revision"],
            actor="production",
        )
        advisory = ranking_input(desk["briefing"])
        self.assertNotIn("shipment", encode(advisory))
        self.assertNotIn(f.jobs["shipment"], encode(advisory))
        f.call(
            "sales",
            "briefing",
            400,
            advice=dict(revision=advisory["revision"], order=[]),
        )

    def test_offer_is_exact_under_each_field_mutation(self):
        f = self.start()
        a = f.app
        req = f.decision("arrival")
        scope = req["shared"]
        self.assertEqual(scope["target"], f.jobs["shipment"])
        self.assertEqual(scope["allow_days"], "1")
        self.assertEqual(scope["audience"], "notices")
        self.assertEqual(scope["disclosure"], "review_delivery_only")
        before = a.checkpoint()
        variants = [dict(scope, extra="foreign"), dict(scope, approval=True)]
        for key in scope:
            variants.extend(
                [
                    dict(scope, **{key: "foreign"}),
                    {k: v for k, v in scope.items() if k != key},
                ]
            )
        for n, wrong in enumerate(variants):
            with self.subTest(n=n):
                with self.assertRaises(Rejected):
                    a.attest("buyer", **dict(req, shared=wrong), nonce="bad-" + str(n))
        self.assertEqual(a.checkpoint(), before)
        # Both issuing roles have independent approvals.
        self.assertNotEqual(
            f.decision("start")["shared"]["approval"], scope["approval"]
        )
        f.call(
            "production", "basis.decide", 409, **dict(f.decision("start"), shared=scope)
        )
        self.assertEqual(a.checkpoint(), before)

    def test_scope_lookups_require_a_real_issuer_and_the_exact_three_keys(self):
        f = self.start()
        req = dict(doc=f.jobs["parts"], slot="arrival")
        self.assertNotIn("shared_offer", f.call("buyer", "basis.inspect", **req))
        selector = dict(target=f.jobs["shipment"], dispatch="shipment", check="parts")
        for wrong in (
            [],
            {},
            dict(selector, team="notices"),
            dict(selector, target=False),
        ):
            f.call("buyer", "basis.inspect", 400, **req, delivery=wrong)
        for key in selector:
            f.call(
                "buyer",
                "basis.inspect",
                404,
                **req,
                delivery=dict(selector, **{key: "unknown"}),
            )
        for who in ("manager", "quality", "sales", "admin"):
            f.call(who, "basis.inspect", 404, **req, delivery=selector)
        f.call(
            "warehouse",
            "basis.inspect",
            404,
            doc=f.jobs["balance"],
            slot="available",
            delivery=selector,
        )
        self.assertTrue(
            f.call("buyer", "basis.inspect", **req, delivery=selector)[
                "shared_approved"
            ]
        )

    def test_no_stale_consent_after_withdrawal_even_with_fresh_expected(self):
        f = self.start()
        old = f.decision("arrival")
        f.release("arrival", ttl=0)
        current = f.decision("arrival")
        self.assertNotEqual(old["shared"]["approval"], current["shared"]["approval"])
        f.call("buyer", "basis.decide", 409, **dict(current, shared=old["shared"]))
        self.assertEqual(reviews(f.day()), [])
        new = f.call("buyer", "basis.decide", nonce="accept", **current)
        f.release("arrival", ttl=0)
        # A repeated command can retrieve its receipt, never revive its authority.
        self.assertEqual(
            f.call("buyer", "basis.decide", nonce="accept", **current), new
        )
        self.assertEqual(reviews(f.day()), [])

    def test_preview_cannot_move_to_another_fact_or_issuer(self):
        f = self.start()
        old = f.decision("arrival")
        f.confirm("arrival", "2032-04-08")
        f.call(
            "buyer",
            "basis.decide",
            409,
            **dict(f.decision("arrival"), shared=old["shared"]),
        )
        source = f.rows["arrival"]["source"]
        for cap in ("read", "publish"):
            f.app.rule("buyer", source, "p:production", cap, True, None, "allow-" + cap)
        fresh = f.decision("arrival")
        f.call("production", "basis.decide", 409, **fresh)
        self.assertEqual(reviews(f.day()), [])
        f.call("buyer", "basis.decide", **fresh)
        self.assertTrue(reviews(f.day()))

    def test_no_renewal_via_destination_grant_roundtrip(self):
        f = self.start()
        old = f.day()
        held = f.decision("arrival")
        for i, active in enumerate((False, True)):
            f.app.rule(
                "sales",
                f.jobs["shipment"],
                "p:export",
                "edit",
                active,
                None,
                "policy-" + str(i),
            )
            self.assertEqual(reviews(f.day()), [])
        f.trace(old, status=409)
        f.call("buyer", "basis.decide", 409, **held)
        self.assertFalse(f.inspect("start")["shared_approved"])
        f.release("arrival")
        self.assertEqual(reviews(f.day()), [])
        f.release("start")
        self.assertTrue(reviews(f.day()))

    def test_role_loss_rejoin_never_restores_a_personal_link(self):
        f = self.start()
        for team in ("shipping", "notices"):
            old = f.day()
            f.app.membership("local-operator", "sales", team, False)
            self.assertFalse(reviews(f.day()))
            f.trace(old, status=409)
            f.app.membership("local-operator", "sales", team, True)
            self.assertNotEqual(reviews(f.day())[0]["ref"], reviews(old)[0]["ref"])
            f.trace(old, status=409)

    def test_loss_of_issuer_right_invalidates_use_until_another_approval(self):
        f = self.start()
        source = f.rows["arrival"]["source"]
        for cap in ("grant", "publish"):
            f.app.rule("buyer", source, "p:production", cap, True, None, "grant-" + cap)
        f.release("arrival")
        self.assertTrue(reviews(f.day()))
        for i, active in enumerate((False, True)):
            f.app.rule(
                "production",
                source,
                "p:buyer",
                "publish",
                active,
                None,
                "issuer-" + str(i),
            )
            self.assertFalse(reviews(f.day()))
        f.release("arrival")
        self.assertTrue(reviews(f.day()))

    def test_no_discover_no_warning_or_continuation(self):
        f = self.start()
        old = f.day()
        f.app.rule(
            "sales",
            f.jobs["shipment"],
            "p:sales",
            "discover",
            False,
            None,
            "stop-sales",
        )
        f.release("start")
        f.release("arrival")
        self.assertEqual(reviews(f.day()), [])
        f.trace(old, status=409)
        f.call("sales", "flow.get", 404, doc=f.jobs["shipment"])

    def test_bad_stock_or_waiting_or_a_calendar_boundary_cannot_become_risk(self):
        f = self.start(arrival="2032-04-06")
        for bad in (
            units("0", review_required=True),
            units("20", review_required=False),
            "{}",
            "unknown",
            SHORT.replace("pcs", "kg"),
            SHORT.replace("M7", "M8"),
        ):
            f.update("available", bad)
            self.assertEqual(reviews(f.day()), [])
        f.update("available", units("19.999999", review_required=False))
        self.assertTrue(reviews(f.day()))
        f.confirm("available", None)
        self.assertFalse(reviews(f.day()))
        f.update("arrival", "2032-02-31")
        self.assertFalse(reviews(f.day()))
        f.update("start", "2032-02-28")
        f.update("arrival", "2032-02-29")
        self.assertFalse(reviews(f.day()))
        f.update("arrival", "2032-03-01")
        self.assertTrue(reviews(f.day()))

    def test_direct_check_has_precedence_even_during_a_shortage(self):
        f = self.start()
        f.update("ready", "2032-04-12")
        items = f.day()["briefing"]["items"]
        self.assertFalse(warnings(items))
        (item,) = [i for i in items if i.get("comparison") == "shipment"]
        self.assertEqual(item["action"], "coordinate")
        detail = f.call(
            "sales",
            "comparison.get",
            ref=item["ref"],
            doc=f.jobs["shipment"],
            comparison="shipment",
        )
        self.assertEqual(detail["days_late"], 2)
        self.assertEqual(set(detail["values"]), {"promise", "ready"})
        f.update("ready", "not-a-date")
        items = f.day()["briefing"]["items"]
        self.assertFalse(warnings(items))
        self.assertIn("check_inputs", {i["action"] for i in items})
        f.release("ready", ttl=0)
        self.assertFalse(reviews(f.day()))

    def test_alert_changes_neither_approval_basis_nor_permission_to_send(self):
        f = self.start()
        key = f.jobs["shipment"]
        first = f.call("sales", "basis.get", doc=key)
        for k in ("start", "available", "arrival"):
            f.release(k, ttl=0)
            self.assertEqual(f.call("sales", "basis.get", doc=key), first)
        self.assertEqual(f.app.one("SELECT count(*) FROM proposals")[0], 0)
        self.assertEqual(f.app.one("SELECT count(*) FROM followups")[0], 0)
        self.assertEqual(f.app.one("SELECT count(*) FROM tasks")[0], 0)

    def test_local_preparation_rechecks_the_last_live_permission(self):
        f = self.start()
        a = f.app
        f.release("arrival", ttl=15)
        day = f.day()
        f.call(
            "sales",
            "briefing.mark",
            revision=day["briefing"]["revision"],
            return_at=f.now + 30,
            nonce="prepare",
        )
        # Compute the same cached agenda as the preparation thread, then expire
        # the last prerequisite with no ledger write.
        with a.cv:
            a._day("sales", f.now + 30, ahead=True)
            self.assertIn("sales", a._prepared)
        before = a.checkpoint()
        old = f.day()
        f.now += 15
        fresh = f.day()
        self.assertTrue(reviews(old))
        self.assertFalse(reviews(fresh))
        self.assertEqual(before, a.checkpoint())
        self.assertNotEqual(old["revision"], fresh["revision"])
        f.trace(old, status=409)

    def test_no_earlier_deadline_or_quantity_in_the_downstream_agenda(self):
        f = self.start()
        q = {"return_at": f.now + 90}
        old = f.call("sales", "workday.get", **q)
        f.release("arrival", ttl=10)
        self.assertEqual(old, f.call("sales", "workday.get", **q))
        self.assertFalse(old["before_return"])
        f.update("available", SHORT)
        f.update("available", units("0", review_required=False))
        self.assertEqual(old, f.call("sales", "workday.get", **q))
        f.now += 12
        self.assertEqual(old, f.call("sales", "workday.get", **q))

    def test_waiting_sales_employee_is_woken_by_a_real_approval_only(self):
        f = self.start()
        f.release("start", share=False)
        before = f.day()["briefing"]
        c = Client({"sales": f.client.tokens["sales"]})
        c.port = f.client.port
        captured = threading.Event()
        wait = f.app.cv.wait

        def entered(*args, **kwargs):
            if "sales" in f.app._waiting:
                captured.set()
            return wait(*args, **kwargs)

        with patch.object(f.app.cv, "wait", entered), ThreadPoolExecutor(1) as pool:
            waiter = pool.submit(
                c.call, "sales", "briefing", since=before["revision"], wait_ms=3000
            )
            self.assertTrue(captured.wait(2))
            f.release("arrival")
            self.assertEqual(f.day()["briefing"], before)
            self.assertFalse(waiter.done())
            f.release("start")
            after = waiter.result(timeout=2)
        self.assertTrue(warnings(after["items"]))
        self.assertEqual(f.day()["briefing"], after)

    def test_same_current_signal_ignores_private_source_churn_during_wait(self):
        f = self.start(stock=SHORT)
        original = f.day()
        f.update("arrival", "2032-04-11")
        f.release("arrival", ttl=0)
        f.update("start", "2032-04-01")
        self.assertEqual(original, f.day())
        self.assertEqual(
            original["briefing"],
            f.call(
                "sales", "briefing", since=original["briefing"]["revision"], wait_ms=5
            ),
        )
        f.release("available", ttl=0)
        self.assertFalse(reviews(f.day()))

    def test_last_release_cannot_straddle_its_deadline(self):
        f = self.start()
        f.release("arrival", share=False)
        before = f.app.checkpoint()
        offer = f.decision("arrival", ttl=1)

        def cut(point):
            if point == "before_commit":
                f.now += 1

        with patch.object(f.app, "fault", cut):
            f.call("buyer", "basis.decide", 409, nonce="crossing", **offer)
        self.assertEqual(before, f.app.checkpoint())
        self.assertFalse(reviews(f.day()))
        self.assertFalse(f.inspect("arrival")["shared_approved"])

    def test_parallel_approval_and_withdrawal_have_one_writer(self):
        f = self.start()
        prepared = [f.decision("arrival", ttl=0), f.decision("arrival")]
        barrier = threading.Barrier(2)

        def worker(n):
            barrier.wait(2)
            try:
                return f.app.attest("buyer", nonce="race-" + str(n), **prepared[n])[
                    "decision"
                ]
            except Rejected as e:
                self.assertEqual(e.status, 409)
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(worker, [0, 1]))
        self.assertEqual(sum(v is not None for v in results), 1)
        self.assertEqual(bool(reviews(f.day())), results[1] is not None)
        self.assertEqual(f.inspect("arrival")["expected"], max(x or 0 for x in results))

    def test_voluntary_contact_never_enters_the_summary_or_outlives_its_rights(self):
        f = self.start()
        day = f.day()
        self.assertEqual(f.trace(day)["contacts"], [])
        token = f.volunteer()
        self.assertEqual(f.day(), day)
        self.assertEqual(f.trace(day)["contacts"][0]["person"], "production")
        f.call("production", "contact.withdraw", offer=token, nonce="leave")
        self.assertEqual(f.trace(day)["contacts"], [])
        f.volunteer(ttl=10)
        f.now += 10
        self.assertEqual(f.trace(day)["contacts"], [])
        self.assertEqual(f.day(), day)

    def test_trace_refreshes_before_revealing_a_contact(self):
        f = self.start()
        token = f.volunteer()
        day = f.day()
        item = reviews(day)[0]
        original = Handler.send_parts
        cut = []

        def revoke(handler, status, parts, length, mime, guard):
            if status == 200 and handler.path == "/api/workday.trace":
                cut.append(1)
                f.call("production", "contact.withdraw", offer=token, nonce="stop")
            return original(handler, status, parts, length, mime, guard)

        with patch.object(Handler, "send_parts", revoke):
            f.call(
                "sales", "workday.trace", 409, revision=day["revision"], ref=item["ref"]
            )
        self.assertEqual(cut, [1])
        self.assertEqual(f.trace(day)["contacts"], [])

    def test_physical_record_can_roll_forward_only_for_authorized_fields(self):
        f = self.start(record=True)
        first = f.day()
        self.assertTrue(reviews(first))
        data = f.rows["arrival"]
        old = f.versions["arrival"]
        next_version = f.client.issue(
            "buyer", data["source"], f.document(LATE, "changed"), parent=old
        )
        self.assertEqual(f.day(), first)
        self.assertEqual(f.inspect("arrival")["state"], "retained")
        self.assertTrue(f.inspect("arrival")["shared_approved"])
        f.client.issue(
            "buyer", data["source"], f.document("2032-04-08"), parent=next_version
        )
        self.assertFalse(reviews(f.day()))

    def test_file_lost_before_headers_cancels_all_alert_shapes(self):
        original = Handler.send_parts
        for op in (
            "briefing",
            "workday.get",
            "workday.trace",
            "flow.get",
            "handover",
            "work-trace",
        ):
            with self.subTest(op=op):
                f = self.start(record=True)
                day = f.day()
                doc = f.jobs["shipment"]
                cue = reviews(day)[0]
                choices = {
                    "workday.trace": dict(revision=day["revision"], ref=cue["ref"]),
                    "work-trace": dict(
                        revision=day["revision"],
                        ref=next(
                            i["ref"]
                            for i in day["briefing"]["items"]
                            if i["doc"] == doc and i["action"] == "prepare"
                        ),
                    ),
                    "flow.get": dict(doc=doc),
                }
                args = choices.get(op, {})
                endpoint = "workday.trace" if op == "work-trace" else op
                blob = f.app.one(
                    "SELECT blob FROM versions WHERE id=?", (f.versions["arrival"],)
                )[0]
                lost = []

                def remove(handler, status, parts, length, mime, guard):
                    if status == 200 and handler.path == "/api/" + endpoint and guard:
                        lost.append(endpoint)
                        f.app.store.path(blob).unlink()
                    return original(handler, status, parts, length, mime, guard)

                before = f.app.checkpoint()
                with patch.object(Handler, "send_parts", remove):
                    f.call("sales", endpoint, 409, **args)
                self.assertEqual(lost, [endpoint])
                self.assertEqual(before, f.app.checkpoint())
                self.assertFalse(reviews(f.day()))

    def test_late_revocation_after_headers_truncates_response(self):
        from http.client import IncompleteRead

        f = self.start()
        original = Handler.send_parts
        cut = []

        def withdraw(handler, status, parts, length, mime, guard):
            if status == 200 and handler.path == "/api/workday.get":

                def before(pos):
                    handler.server.before_chunk = None
                    cut.append(pos)
                    f.release("arrival", ttl=0)

                handler.server.before_chunk = before
            return original(handler, status, parts, length, mime, guard)

        with patch.object(Handler, "send_parts", withdraw):
            with self.assertRaises(IncompleteRead) as e:
                f.day()
        self.assertEqual(e.exception.partial, b"")
        self.assertEqual(cut, [0])
        self.assertFalse(reviews(f.day()))

    def provision(self, f, **overrides):
        a = f.app
        tag = str(a.checkpoint())
        doc = a.create("sales", "orders", "Second commitment", "target-" + tag)["doc"]
        base = dict(
            doc=doc,
            purpose="deliver",
            reviewers="reviewers",
            recipients="desk",
            inputs=[f.rows["promise"], f.rows["ready"]],
            entities={"orders": "factory", "records": "factory"},
            nonce="setup-" + tag,
        )
        return dict(base, **overrides)

    def test_bad_route_cannot_install_or_reserve_a_target(self):
        f = self.start()
        a = f.app
        args = self.provision(f)
        part = dict(doc=f.jobs["parts"], check="parts", allow_days=1)
        stock = dict(doc=f.jobs["balance"], check="balance")
        watch = dict(team="notices", inputs=[part, stock])

        def checked(w):
            return [dict(RULES[0], watch=w)]

        invalid = [
            {},
            False,
            dict(watch, team="missing"),
            dict(watch, other="freeform"),
            dict(watch, inputs=[]),
            dict(watch, inputs=[part] * 9),
            dict(watch, inputs=[part, part]),
            dict(watch, inputs=[dict(part, check="missing")]),
            dict(watch, inputs=[dict(part, doc=args["doc"])]),
            dict(watch, inputs=[dict(part, doc=f.jobs["shipment"], check="shipment")]),
            dict(watch, inputs=[dict(stock, allow_days=0)]),
            dict(watch, inputs=[dict(doc=f.jobs["parts"], check="parts")]),
            dict(watch, inputs=[dict(part, unregistered="anything")]),
            *[
                dict(watch, inputs=[dict(part, allow_days=v)])
                for v in (-1, 366, 1.0, "1", True)
            ],
        ]
        attempts = [dict(args, checks=checked(w)) for w in invalid] + [
            dict(args, checks=checked(watch), reusable=True),
            dict(args, checks=[dict(RULES[0], watch=watch, pool="other")]),
            dict(
                args,
                inputs=[f.rows["arrival"], f.rows["start"]],
                checks=[dict(RULES[1], watch=watch)],
            ),
        ]
        checkpoint = a.checkpoint()
        for idx, bad in enumerate(attempts):
            with self.subTest(idx=idx), self.assertRaises(Rejected):
                a.configure_release("local-operator", **bad)
        self.assertEqual(a.checkpoint(), checkpoint)
        self.assertFalse(a._plan(args["doc"]))
        good = dict(args, checks=checked(watch))
        with self.assertRaises(Rejected):
            a.configure_release("sales", **good)
        outcome = a.configure_release("local-operator", **good)
        self.assertEqual(
            outcome,
            a.configure_release(
                "local-operator",
                **dict(good, checks=checked(dict(watch, inputs=[stock, part]))),
            ),
        )
        with self.assertRaises(Rejected):
            a.configure_release(
                "local-operator",
                **dict(
                    good, checks=checked(dict(watch, inputs=[dict(part, allow_days=0)]))
                ),
            )

    def test_no_cross_project_or_shared_pool_bridge(self):
        f = self.start()
        a = f.app
        args = self.provision(f)
        parent = self.provision(
            f,
            inputs=[f.rows["start"], f.rows["arrival"]],
            checks=[dict(RULES[1], pool="already-shared")],
        )
        a.configure_release("local-operator", **parent)

        def watch(doc):
            return [
                dict(
                    RULES[0],
                    watch=dict(
                        team="notices",
                        inputs=[dict(doc=doc, check="parts", allow_days=1)],
                    ),
                )
            ]

        with self.assertRaises(Rejected):
            a.configure_release("local-operator", **args, checks=watch(parent["doc"]))
        a.seed(
            ["outsider"],
            {"foreign": ["outsider"]},
            [("external", "foreign", ["outsider"])],
        )
        alt = a.create("outsider", "foreign", "unrelated", "new")["doc"]
        other = dict(
            doc=alt,
            purpose="deliver",
            reviewers="external",
            recipients="external",
            inputs=[f.rows["promise"], f.rows["ready"]],
            entities=dict(foreign="factory", records="factory"),
            checks=[
                dict(
                    watch(f.jobs["parts"])[0],
                    team="external",
                    watch=dict(
                        team="external",
                        inputs=[dict(doc=f.jobs["parts"], check="parts", allow_days=1)],
                    ),
                )
            ],
            nonce="outside",
        )
        with self.assertRaises(Rejected):
            a.configure_release("local-operator", **other)
        self.assertIsNone(a._plan(alt))

    def test_second_delivery_needs_its_own_pair_even_with_identical_business_values(
        self,
    ):
        f = self.start()
        a = f.app
        old = f.day()
        link = dict(doc=f.jobs["parts"], check="parts", allow_days=1)
        spec = dict(RULES[0], watch=dict(team="notices", inputs=[link]))
        extra = self.provision(f, checks=[spec])
        a.configure_release("local-operator", **extra)
        second = extra["doc"]
        for k, issuer in (("ready", "production"), ("promise", "sales")):
            p = f.decision(k)
            f.call(issuer, "basis.decide", **dict(p, doc=second, expected=0))
        self.assertEqual([r["doc"] for r in reviews(f.day())], [f.jobs["shipment"]])
        for slot, issuer in (("arrival", "buyer"), ("start", "production")):
            req = f.decision(slot)
            other = dict(req["shared"], target=second)
            f.call(issuer, "basis.decide", 409, **dict(req, shared=other))
            new = f.call(
                issuer,
                "basis.inspect",
                doc=f.jobs["parts"],
                slot=slot,
                delivery=dict(target=second, dispatch="shipment", check="parts"),
            )["shared_offer"]
            f.call(issuer, "basis.decide", **dict(req, shared=new))
            if slot == "arrival":
                self.assertFalse(reviews(f.day()))
        self.assertEqual([r["doc"] for r in reviews(f.day())], [second])
        f.trace(old, status=409)
