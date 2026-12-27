"""Separate purposes, named consents, private traces and live revocation."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from central import Rejected, encode
from office_briefing import ranking_input
from office_comparisons import normalize_checks
from office_stock_groups import scheduled, Consent
from office_web import Handler
from qa_schedule_data import batch_plan, sequence
from qa_schedule_delivery import (
    approve,
    decide,
    example,
    exercise,
    plan,
    readers,
    signals,
    start,
    trace,
)
from qa_stock_groups import VISIBLE
from qa_service_recovery import store


def complete(f):
    group = start(f)
    for i in reversed(range(len(f.orders))):
        f.process(i)
    return group


class Review(unittest.TestCase):
    def test_reference_and_withdrawal(self):
        r = example()
        self.assertEqual(
            (r["desks"], r["recipients"], r["after_revocation"]), (10, 3, 0)
        )
        self.assertEqual(
            r["proofs"], dict(issued=2, spent=2, recorded=2, verified=2, revoked=1)
        )

    def test_binding_needs_both_dedicated_dates_on_each_order(self):
        with exercise(with_dates=False) as f:
            self.assertRaises(Rejected, plan, f)
            for i, o in enumerate(f.orders):
                decide(f, o, "ready", "2030-01-01")
                decide(f, o, "promise", "2030-01-04", share=(i == 0))
            self.assertRaises(Rejected, plan, f)
            self.assertEqual(f.provider.book.counts()["issued"], 0)

    def test_dispatch_shape_cannot_smuggle_different_use(self):
        r = [("ready", "source", "ship.earliest"), ("promise", "need", "ship.promised")]
        spec = dict(
            id="dispatch",
            kind="dispatch",
            need="promise",
            supply="ready",
            team="stewards",
            schedule="queue",
        )
        self.assertEqual(normalize_checks([spec], r), [spec])
        for x in (
            dict(watch={}),
            dict(pool="another"),
            dict(schedule=False),
            dict(kind="stock"),
        ):
            self.assertRaises(Rejected, normalize_checks, [dict(spec, **x)], r)
        self.assertRaises(Rejected, normalize_checks, [spec, spec], r)
        self.assertRaises(Rejected, scheduled, object())
        self.assertRaises(Rejected, scheduled, Consent(None, "", ""))

    def test_each_person_accepts_exactly_their_job(self):
        with exercise() as f:
            group = start(f)
            a, b = f.orders
            self.assertNotEqual(group.pin, f.plan().pin)
            self.assertEqual(a.review["use"], "schedule_options")
            self.assertIn("shift_options", a.review["discloses"])
            self.assertNotIn(b.target, encode(a.review))
            for kw in (
                {},
                dict(accept_stock=b.review["pin"]),
                dict(accept_stock=group.pin),
            ):
                f.client.call(a.actor, "workspace.read", 409, job=a.handle, **kw)
            f.client.call(
                b.actor,
                "workspace.read",
                404,
                job=a.handle,
                accept_stock=a.review["pin"],
            )
            self.assertEqual(f.provider.book.counts()["issued"], 0)
            f.process(0)
            f.process(0, 404)
            self.assertFalse(readers(f.panel()))
            f.process(1)
            self.assertEqual(readers(f.panel()), list(VISIBLE))
            self.assertEqual(f.provider.book.counts()["issued"], 2)

    def test_ordinary_consent_cannot_be_upgraded_and_reverse(self):
        for scheduling in (True, False):
            with self.subTest(scheduling=scheduling), exercise() as f:
                a, b = plan(f), f.plan()
                if scheduling:
                    f.approve(b)
                    f.offer(a)
                else:
                    approve(f, a)
                    f.offer(b)
                f.process(0, 403)
                f.process(0, 404)
                self.assertFalse(readers(f.panel()))
                self.assertEqual(f.provider.book.counts()["issued"], 0)

    def test_restricted_traces_never_contain_owner_plan_or_new_powers(self):
        with exercise() as f:
            group = complete(f)
            panel = f.panel()
            self.assertEqual(readers(panel), list(VISIBLE))
            lead = panel["lead"]
            (signal,) = signals(lead)
            detail = trace(f, day=lead)
            self.assertEqual(detail["kind"], "inventory")
            self.assertTrue(detail["preview_only"])
            self.assertTrue(detail["schedule"]["advisory_only"])
            self.assertIn("2030-01-04", encode(detail))
            self.assertIn("shared_material", encode(detail))
            self.assertNotIn(
                "schedule_options", encode(ranking_input(lead["briefing"]))
            )
            self.assertNotIn("shared_material", encode(lead))
            for who, day in panel.items():
                if who != "lead":
                    f.client.call(
                        who,
                        "workday.trace",
                        404,
                        revision=day["revision"],
                        ref=signal["ref"],
                    )
                if who not in VISIBLE:
                    self.assertNotIn("schedule_options", encode(day))
            f.client.call("lead", "shared.get", 404, ref=signal["ref"])
            audit = [
                json.loads(r[0])
                for r in f.app.db.execute(
                    "SELECT sources FROM tool_audit WHERE op='erp.inventory.preview'"
                )
            ]
            self.assertEqual(len(audit), 2)
            self.assertEqual(len({r["supply_digest"] for r in audit}), 1)
            for row in audit:
                self.assertEqual(row["stock_group"]["use"], "schedule_options")
                self.assertEqual(row["stock_group"]["group"], group.pin)
            for key in (
                "carrier-42",
                "line-1",
                "raw-1",
                "swap-42",
                "private-A",
                "LOT-12",
                "follow-main",
                "work-1",
                "planned_quantity",
                "P-01",
                "product_name",
            ):
                self.assertNotIn(key, encode([detail, lead, audit]))
            for i, o in enumerate(f.orders):
                for k in (o.source, o.scope, o.subject, group.pin, group.schedule):
                    self.assertNotIn(k, encode(detail))
                own = f.read(i)
                self.assertTrue(own["preview_only"])
                self.assertFalse(
                    {"schedule", "supply_review", "supply", "options"}.intersection(own)
                )
                f.client.call("lead", "erp.check", 404, scope=o.scope)
            self.assertEqual(f.provider.book.counts()["issued"], 2)

    def test_proof_and_plan_must_agree_no_automatic_second_read(self):
        for fault in ("missing_plan", "changed_plan"):
            with self.subTest(fault=fault), exercise() as f:
                start(f)
                f.provider.fault = fault
                f.process(0, 502)
                f.process(0, 404)
                self.assertFalse(readers(f.panel()))
                self.assertEqual(f.provider.book.counts()["issued"], 1)
                self.assertEqual(f.provider.book.counts()["spent"], 1)

    def test_source_and_local_preview_product_must_match(self):
        with exercise() as f:
            start(f)

            def wrong(permit, rev):
                data = batch_plan(sequence(), rev)
                data["stocks"][0]["product"] = "p-99"
                return data

            f.provider.book.packet = wrong
            f.process(0, 409)
            self.assertFalse(readers(f.panel()))

    def test_same_revision_two_plans_never_spliced(self):
        with exercise() as f:
            start(f)
            f.process(0)

            def changed(permit, rev):
                data = batch_plan(sequence(), rev)
                data["works"][0]["priority"] = 3
                return data

            f.provider.book.packet = changed
            f.process(1)
            self.assertFalse(readers(f.panel()))
            self.assertEqual(f.provider.book.counts()["verified"], 2)
            f.grant()
            start(f)
            f.process(0, 409)
            f.process(0, 404)
            self.assertFalse(readers(f.panel()))

    def test_ordinary_group_without_schedule_sharing_still_only_reports_gap(self):
        with exercise() as f:
            f.pair()
            day = f.client.call("lead", "workday.get")
            self.assertFalse(signals(day))
            self.assertIn("combined_shortfall", encode(day))
            self.assertNotIn("schedule_options", encode(day))

    def test_one_steward_cannot_skip_third_or_infer_authority_on_regrant(self):
        with exercise(amounts=("42",) * 3, one_operator=True) as f:
            start(f)
            f.process(1)
            f.process(0)
            self.assertFalse(readers(f.panel()))
            f.process(2)
            old = f.client.call("lead", "workday.get")
            review = trace(f, day=old)["schedule"]
            self.assertEqual(len(review["options"][0]["orders"]), 3)
            self.assertTrue(
                all(o["totals"]["unplaced"] == 1 for o in review["options"])
            )
            f.provider.book.revoke(f.orders[-1].scope)
            self.assertFalse(readers(f.panel()))
            trace(f, day=old, status=409)
            f.grant()
            self.assertFalse(readers(f.panel()))
            self.assertEqual(f.provider.book.counts()["issued"], 3)

    def test_changing_one_day_requires_new_dates_and_inventory_approvals(self):
        with exercise() as f:
            first = complete(f)
            day = f.client.call("lead", "workday.get")
            key = (1, "promise")
            decide(f, f.orders[1], "promise", "2030-01-04", prior=f.events[key])
            self.assertFalse(readers(f.panel()))
            trace(f, day=day, status=409)
            f.grant()
            renewed = complete(f)
            self.assertNotEqual(first.schedule, renewed.schedule)
            new = trace(f)["schedule"]
            self.assertTrue(new["conflicts"])
            self.assertTrue(all(t["totals"]["late"] == 0 for t in new["options"]))
            trace(f, day=day, status=409)
            self.assertEqual(f.provider.book.counts()["issued"], 4)

    def test_pending_change_does_not_spend_a_peers_read(self):
        with exercise() as f:
            start(f)
            f.process(0)
            decide(f, f.orders[0], "ready", "2030-01-02", prior=f.events[0, "ready"])
            f.process(1, 409)
            f.process(1, 404)
            self.assertFalse(readers(f.panel()))
            self.assertEqual(f.provider.book.counts()["issued"], 1)

    def test_per_reader_eligibility_rechecked_even_with_warm_result(self):
        with exercise() as f:
            complete(f)
            old = f.client.call("clerk", "workday.get")
            self.assertTrue(trace(f, actor="clerk", day=old)["schedule"])
            f.app.rule(
                "lead",
                f.orders[-1].target,
                "p:clerk",
                "discover",
                False,
                None,
                "remove-last",
            )
            panel = f.panel()
            self.assertNotIn("clerk", readers(panel))
            trace(f, actor="clerk", day=old, status=409)
            # Changing this document's ACL invalidates the target binding for
            # the whole group. Even a formerly entitled lead needs fresh inputs.
            self.assertFalse(readers(panel))

    def test_personal_expiry_is_distinct_from_a_target_acl_edit(self):
        with exercise() as f:
            a = f.app
            end = a.now() + 12
            a.rule(
                "lead", f.orders[-1].target, "p:clerk", "edit", True, end, "shift-end"
            )
            f.grant()
            complete(f)
            self.assertEqual(readers(f.panel()), list(VISIBLE))
            with a.cv, patch.object(a, "now", return_value=end):
                self.assertFalse(signals(a.workday("clerk")))
                self.assertTrue(signals(a.workday("lead")))
                self.assertTrue(signals(a.workday("editor")))

    def test_first_receipt_expiry_invalidates_prepared_review(self):
        with exercise() as f:
            complete(f)
            a = f.app
            until = min(f.read(i)["valid_until"] for i in range(2))
            late = a.workday("lead", return_at=until + 1)
            (row,) = signals(late)
            self.assertIn(row["ref"], late["before_return"])
            with a.cv:
                a._day("lead", until + 1, ahead=True)
                with patch.object(a, "now", return_value=until):
                    self.assertFalse(signals(a.workday("lead", return_at=until + 1)))
                    self.assertRaises(
                        Rejected,
                        a.workday_trace,
                        "lead",
                        late["revision"],
                        row["ref"],
                        return_at=until + 1,
                    )

    def test_loss_of_original_after_solve_before_headers_fences_the_response(self):
        with exercise() as f:
            group = complete(f)
            old = f.client.call("lead", "workday.get")
            original = f.app.store.path(group.lines[-1].original)
            before = Handler.send_parts
            seen = []

            def intercept(handler, status, parts, length, mime, guard):
                if status == 200 and handler.path == "/api/workday.trace" and guard:
                    seen.append(True)
                    original.unlink()
                return before(handler, status, parts, length, mime, guard)

            with patch.object(Handler, "send_parts", intercept):
                trace(f, day=old, status=409)
            self.assertEqual(seen, [True])
            self.assertFalse(readers(f.panel()))

    def test_reopen_retains_receipts_without_live_grants_or_shift_data(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with exercise(root=root) as f:
                complete(f)
                old = f.client.call("lead", "workday.get")
                (item,) = signals(old)
            with store(root) as app:
                self.assertFalse(signals(app.workday("lead")))
                self.assertRaises(
                    Rejected, app.workday_trace, "lead", old["revision"], item["ref"]
                )
                self.assertEqual(
                    app.one(
                        "SELECT count(*) FROM tool_audit WHERE op='erp.inventory.preview'"
                    )[0],
                    2,
                )
                for row in app.db.iterdump():
                    for k in (
                        "carrier-42",
                        "swap-42",
                        "follow-main",
                        "2030-01-01T13:00:00+08:00",
                        "warehouse-r",
                    ):
                        self.assertNotIn(k, row)
