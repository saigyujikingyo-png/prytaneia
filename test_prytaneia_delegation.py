"""Synthetic ERP endpoints exercised through authenticated loopback requests."""

import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from central import Rejected
from test_prytaneia_coordination import CoordinationFixture
from test_prytaneia_erp import EXAMPLES


class DelegationReads(CoordinationFixture):
    def check(self, scope, actor="qa", **extra):
        return self.call("erp.check", dict(scope=scope, **extra), actor)

    def open(self, who="qa", company="factory"):
        return self.app.erp.workspace(
            self.tokens[who], company, policy_revision="grant-1", catalog="a" * 64
        )

    def authorize(self, desk, **kw):
        args = dict(
            document=self.sources["product"],
            purpose="schedule",
            resource="lot-1",
            view="inventory.available",
            expires=1290,
        )
        return self.app.erp.delegate(desk, **(args | kw))

    def stock(self, scope, seq=1, amount="5", revision="rev-1", **changes):
        fields = dict(
            data=dict(quantity=amount, unit="kg", review_required=False),
            valid_until=1270,
            revision=revision,
        )
        return self.app.erp.post(
            "factory",
            "lot-1",
            "inventory.available",
            seq,
            scope=scope,
            **(fields | changes),
        )

    def test_unconfigured_and_caller_has_no_provisioning_surface(self):
        self.assertEqual(self.check("unknown")[0], 503)
        for name in (
            "post",
            "workspace",
            "delegate",
            "assume",
            "grant",
            "write",
            "revoke",
            "switch",
        ):
            self.assertEqual(self.call("erp." + name, {}, "qa")[0], 404)

    def test_scope_is_personal_and_cannot_be_widened_or_used_as_actor(self):
        desk = self.open()
        scope = self.authorize(desk)
        self.stock(scope)
        self.assertEqual(self.check(scope)[1]["data"]["quantity"], "5")
        for actor in ["lead", "editor", "alt", "outsider"]:
            self.assertEqual(self.check(scope, actor), self.check("unknown", actor))
            self.assertEqual(self.check(scope, actor)[0], 404)
        for field in (
            "actor_id",
            "workspace",
            "user",
            "fields",
            "purpose",
            "view",
            "resource",
            "company",
            "document",
            "token",
            "epoch",
            "target",
            "slot",
        ):
            self.assertEqual(self.check(scope, **{field: "any"})[0], 400)
        for op in ("erp.read", "sync.status"):
            self.assertNotEqual(
                self.call(op, {"scope" if op == "erp.read" else "source": scope}, "qa")[
                    0
                ],
                200,
            )
        self.app.erp.revoke(scope)
        self.assertEqual(self.check(scope)[0], 404)
        other = self.authorize(desk)
        self.assertNotEqual(other, scope)
        self.assertEqual(self.check(other)[0], 409)
        self.stock(other)
        self.assertEqual(self.check(scope)[0], 404)
        self.assertEqual(self.check(other)[0], 200)

    def test_rotation_company_switch_and_close_never_revive_consent(self):
        desk = self.open()
        scope = self.authorize(desk)
        self.stock(scope)
        self.tokens["qa"] = self.app.rotate_token("qa")
        self.assertEqual(self.check(scope)[0], 404)
        self.assertRaises(Rejected, self.authorize, desk)
        other = self.open(company="trader")
        self.assertRaises(Rejected, self.authorize, other)
        self.app.erp.close(other)
        self.assertRaises(Rejected, self.authorize, other)
        self.assertRaises(Rejected, self.open)
        self.tokens["qa"] = self.app.rotate_token("qa")
        new = self.open()
        current = self.authorize(new)
        self.assertEqual(self.check(current)[0], 409)
        self.stock(current)
        self.assertEqual(self.check(current)[0], 200)
        self.app.erp.close(new)
        self.assertEqual(self.check(current)[0], 404)

    def test_shared_change_fences_all_purposes_without_sharing_values(self):
        api = self.app.erp
        desk = self.open()
        first = self.authorize(desk)
        other = self.authorize(desk, purpose="pickup")
        self.stock(first)
        self.stock(other, amount="1")
        for scope in (first, other):
            self.assertEqual(self.check(scope)[0], 200)
        for channel in (
            ("other", "lot-1", "inventory.available"),
            ("factory", "lot-2", "inventory.available"),
            ("factory", "lot-1", "document.revision"),
        ):
            api.invalidate(*channel)
            self.assertEqual(self.check(first)[0], 200)
        channel = ("factory", "lot-1", "inventory.available")
        notice = api.invalidate(*channel)
        for scope in (first, other):
            self.assertEqual(self.check(scope)[0], 409)
        update = dict(seq=2, revision="r2", amount="7", snapshot=True)
        self.assertRaises(Rejected, self.stock, first, **update)
        self.assertRaises(Rejected, self.stock, first, 2, notice=notice)
        self.stock(first, **update, notice=notice)
        self.assertEqual(self.check(first)[1]["data"]["quantity"], "7")
        self.assertEqual(self.check(other)[0], 409)
        latest = api.invalidate(*channel)
        self.assertNotEqual(notice, latest)
        self.assertRaises(Rejected, self.stock, other, **update, notice=notice)
        self.assertEqual(self.check(other)[0], 409)
        self.stock(other, 3, "2", "r3", snapshot=True, notice=latest)
        self.assertEqual(self.check(other)[1]["data"]["quantity"], "2")
        self.assertEqual(self.check(first)[0], 409)
        # A late failure consumes no data. A loss of permission still closes
        # the affected scope even if it has not caught up with the notice.
        self.stock(first, 3, status="denied", data=None, revision=None)
        self.assertRaises(Rejected, self.stock, first, **update, notice=latest)
        self.assertEqual(self.check(first)[0], 404)
        self.assertEqual(self.check(other)[0], 200)
        self.assertEqual(self.call("erp.invalidate", {}, "qa")[0], 404)

    def test_short_lived_expiry_and_local_document_clock(self):
        desk = self.open()
        for expiry in [True, 0, 1000, 1301]:
            self.assertRaises(Rejected, self.authorize, desk, expires=expiry)
        scope = self.authorize(desk, expires=1050)
        self.stock(scope)
        self.assertEqual(self.check(scope)[1]["valid_until"], 1050)
        self.now[0] = 1050
        self.assertEqual(self.check(scope)[0], 404)
        second = self.authorize(desk)
        self.stock(second)
        self.issue_source("product")
        self.assertEqual(self.check(second)[0], 409)
        scope = self.authorize(desk)
        self.stock(scope)
        self.now[0] = 1270
        self.assertEqual(self.check(scope)[0], 409)

    def test_each_view_has_its_own_lineage_and_integer_zero_is_valid(self):
        a = self.app
        desk = self.open()
        before = a.checkpoint(), a.db.total_changes
        for view, data in EXAMPLES.items():
            scope = self.authorize(desk, view=view)
            self.assertEqual(self.check(scope)[0], 409)
            a.erp.post(
                "factory",
                "lot-1",
                view,
                1,
                scope=scope,
                revision=0,
                data=data,
                valid_until=1240,
            )
            status, reply = self.check(scope)
            self.assertEqual(status, 200)
            self.assertEqual(reply["data"], data)
            self.assertIs(type(reply["revision"]), int)
            self.assertEqual(reply["revision"], 0)
            self.assertEqual(reply["valid_until"], 1240)
            self.assertNotIn("comparison", reply)
            self.assertNotIn("anchor", reply)
        self.assertEqual((a.checkpoint(), a.db.total_changes), before)
        self.assertIsNone(a.one("SELECT 1 FROM connectors"))

    def test_newer_revision_and_regrant_in_flight(self):
        desk = self.open()
        scope = self.authorize(desk)
        self.stock(scope)
        original = self.app.erp._reply
        for kind in ("change", "regrant"):
            waiting, go = Event(), Event()

            def delay(query, sample):
                result = original(query, sample)
                waiting.set()
                if not go.wait(3):
                    raise TimeoutError
                return result

            with (
                patch.object(self.app.erp, "_reply", side_effect=delay),
                ThreadPoolExecutor(1) as p,
            ):
                pending = p.submit(self.check, scope)
                try:
                    self.assertTrue(waiting.wait(2))
                    if kind == "change":
                        self.stock(scope, 2, "6", "rev-2")
                    else:
                        self.app.erp.revoke(scope)
                        scope = self.authorize(desk)
                        self.stock(scope, 1, "6", "rev-2")
                finally:
                    go.set()
                status, reply = pending.result(3)
                self.assertEqual(status, 409 if kind == "change" else 404)
                self.assertEqual(set(reply), {"error"})
            self.assertEqual(self.check(scope)[1]["data"]["quantity"], "6")

    def test_close_before_body_produces_no_value(self):
        desk = self.open()
        scope = self.authorize(desk)
        self.stock(scope)

        def close(_):
            self.server.before_chunk = None
            self.app.erp.close(desk)

        self.server.before_chunk = close
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.check(scope)
        self.assertEqual(err.exception.partial, b"")


class Orders(CoordinationFixture):
    """A proposed shipment joins two inputs without sharing either ERP record."""

    def configure(self):
        self.inputs[0].update(
            topic="stock.required",
            erp={"view": "inventory.available", "resource": "item-42", "unit": "kg"},
        )
        self.inputs[1].update(
            topic="ship.promised",
            erp={"view": "shipping.earliest", "resource": "order-8"},
        )
        for item in self.inputs:
            if item["slot"] in self.dependencies:
                item["erp"]["dependencies"] = self.dependencies[item["slot"]]
        self.plan["reusable"] = True
        return super().configure()

    dependencies = {}

    def setUp(self):
        super().setUp()
        self.api = self.app.erp
        self.desk = self.api.workspace(
            self.tokens["qa"], "factory", policy_revision="policy1", catalog="b" * 64
        )
        self.set_input("product", "20")
        self.set_input("schedule", "2031-01-12")
        self.scopes = {slot: self.grant(slot) for slot in self.sources}
        self.stocks(1, "30")
        self.dates(1, "2031-01-10")

    def set_input(self, slot, value):
        topic = self.inputs[int(slot == "schedule")]["topic"]
        live = self.app.get_field("qa", self.sources[slot], topic)
        self.events[slot] = self.app.set_field(
            "qa",
            self.sources[slot],
            topic,
            self.heads[slot],
            value,
            live["event"],
            self.nonce(),
        )["event"]

    def stocks(self, seq, value, review=False, **kwargs):
        return self.api.post(
            "factory",
            "item-42",
            "inventory.available",
            seq,
            scope=self.scopes["product"],
            **(
                dict(
                    revision="stock-" + str(seq),
                    data=dict(quantity=value, unit="kg", review_required=review),
                    valid_until=1250,
                )
                | kwargs
            ),
        )

    def dates(self, seq, value, **kwargs):
        return self.api.post(
            "factory",
            "order-8",
            "shipping.earliest",
            seq,
            scope=self.scopes["schedule"],
            **(
                dict(
                    revision="shipping-" + str(seq),
                    data=dict(date=value),
                    valid_until=1250,
                )
                | kwargs
            ),
        )

    def grant(self, slot, **changes):
        view = self.inputs[int(slot == "schedule")]["erp"]
        return self.api.delegate(
            self.desk,
            **(
                dict(
                    document=self.sources[slot],
                    target=self.dest,
                    slot=slot,
                    resource=view["resource"],
                    view=view["view"],
                    purpose="offer",
                    expires=1230,
                    share_conflict=True,
                )
                | changes
            ),
        )

    def check(self, slot):
        code, data = self.call("erp.check", dict(scope=self.scopes[slot]), "qa")
        self.assertEqual(code, 200, data)
        return data

    def consent(self, slot, **kw):
        anchor = kw.pop("anchor", None) or self.check(slot)["anchor"]
        return self.call(
            "basis.decide",
            self.request(slot, **(dict(expires=1200, anchor=anchor) | kw)),
            "qa",
        )

    def release(self):
        grants = {}
        for slot in self.sources:
            code, data = self.consent(slot)
            self.assertEqual(code, 200, data)
            grants[slot] = data["decision"]
        self.grants = grants
        return self.app.basis("lead", self.dest)["basis"]

    def signed_offer(self):
        v = self.publish_offer(self.release())
        return self.proposal(v)

    def todo(self, user):
        code, view = self.call("briefing", {}, user)
        self.assertEqual(code, 200)
        return view["items"]


class GateTests(Orders):
    def test_policy_is_mandatory_and_attached_to_this_one_event_and_person(self):
        anchor = self.check("product")["anchor"]
        self.assertRegex(anchor["erp"], "^[0-9a-f]{64}$")
        for bad in (
            None,
            {"revision": 1, "changed": 1},
            {"erp": "f" * 64},
            self.check("schedule")["anchor"],
        ):
            req = self.request(expires=1150, anchor=bad)
            self.assertEqual(self.call("basis.decide", req, "qa")[0], 409)
        self.assertEqual(self.consent("product", anchor=anchor, expires=1231)[0], 409)
        self.assertRaises(
            Rejected, self.app.attest, "qa", **self.request(anchor=anchor, expires=1199)
        )
        self.set_input("product", "21")
        self.assertEqual(self.consent("product", anchor=anchor)[0], 409)
        self.assertIsNotNone(self.release())

    def test_check_reports_the_limit_that_the_steward_can_use(self):
        self.stocks(2, "25", valid_until=1099)
        result = self.check("product")
        self.assertEqual(result["valid_until"], 1099)
        self.assertEqual(self.consent("product", expires=1100)[0], 409)
        self.assertEqual(self.consent("product", expires=result["valid_until"])[0], 200)
        self.assertEqual(self.check("schedule")["valid_until"], 1230)

    def test_agreement_compares_exact_units_and_calendar(self):
        self.set_input("product", "30.000001")
        self.assertEqual(self.check("product")["comparison"], "conflict")
        self.set_input("product", "30.000000")
        self.assertEqual(self.check("product")["comparison"], "compatible")
        self.set_input("schedule", "2031-01-10")
        self.assertEqual(self.check("schedule")["comparison"], "compatible")
        self.set_input("schedule", "2031-01-09")
        decision = self.check("schedule")
        self.assertEqual(decision["comparison"], "conflict")
        self.assertIsNone(decision["anchor"])
        for v in ("01", "0", "1e2", "-2", "2.5lb"):
            self.set_input("product", v)
            self.assertEqual(self.check("product")["comparison"], "unverified")
        self.set_input("product", "20")
        self.stocks(
            2, "1", data=dict(quantity="1", unit="litre", review_required=False)
        )
        self.assertEqual(self.check("product")["comparison"], "unverified")
        self.set_input("schedule", "2031-02-29")
        self.assertEqual(self.check("schedule")["comparison"], "unverified")

    def test_conflict_is_not_shared_without_target_consent(self):
        self.scopes["schedule"] = self.grant("schedule", share_conflict=False)
        unchanged = self.todo("lead")
        self.dates(1, "2031-06-08")
        self.assertEqual(self.check("schedule")["comparison"], "conflict")
        self.assertEqual(self.todo("lead"), unchanged)
        self.assertIn("coordinate", [r["action"] for r in self.todo("qa")])
        self.scopes["schedule"] = self.grant("schedule")
        self.dates(1, "2031-06-08")
        refs = set()
        for who in ("lead", "editor"):
            (item,) = self.todo(who)
            # A document ID or fingerprint may contain the digits of a year.
            # Check the complete public projection and its per-person reference.
            ref = item.pop("ref")
            self.assertRegex(ref, r"^[0-9a-f]{64}\Z")
            self.assertNotIn(ref, self.scopes.values())
            self.assertNotIn(ref, refs)
            refs.add(ref)
            self.assertEqual(
                item,
                dict(
                    action="coordinate",
                    affected=["schedule"],
                    change="new",
                    doc=self.dest,
                    priority=2,
                    purpose="offer",
                ),
            )
        for who in ("reader", "outsider", "alt"):
            self.assertEqual(self.todo(who), [])
        self.api.close(self.desk)
        self.assertEqual(self.todo("lead"), unchanged)

    def test_no_alert_as_conflict_for_uncertain_or_disputed_source(self):
        self.stocks(2, "0", True)
        self.dates(2, None, status="insufficient_evidence", revision=None, data=None)
        for slot in self.sources:
            view = self.check(slot)
            self.assertIsNone(view["data"])
            self.assertIsNone(view["anchor"])
            self.assertEqual(view["comparison"], "unverified")
        self.assertEqual(self.todo("lead")[0]["action"], "await_inputs")
        self.assertEqual([t["action"] for t in self.todo("qa")], ["check_erp"] * 2)

    def test_change_same_value_new_revision_invalidates_existing_approval(self):
        i, d = self.signed_offer()
        before = self.check("product")
        self.stocks(1, "30")
        self.assertEqual(before, self.check("product"))
        self.stocks(2, "30")
        self.assertNotEqual(before["anchor"], self.check("product")["anchor"])
        self.assertEqual(self.todo("lead")[0]["action"], "recheck")
        self.assertEqual(self.todo("lead")[0]["affected"], ["product"])
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
        self.assertEqual(
            self.consent("product", expected=self.grants["product"])[0], 200
        )
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
        self.assertEqual(list(self.sink.root.iterdir()), [])

    def test_after_delivery_revocation_requires_correction_even_after_regrant(self):
        i, d = self.signed_offer()
        receipt = self.app.deliver("lead", i, d, self.sink)
        self.api.revoke(self.scopes["product"])
        self.scopes["product"] = self.grant("product")
        self.assertEqual(self.todo("lead")[0]["action"], "correct_delivery")
        self.assertEqual(self.todo("lead")[0]["affected"], ["product"])
        self.assertEqual(
            self.app.one("SELECT terminal FROM proposals WHERE id=?", (i,))[0],
            receipt["receipt"],
        )
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)


class SourceTransitions(Orders):
    def test_gap_needs_snapshot_at_or_beyond_last_seen_and_new_human_decision(self):
        old = self.check("product")["anchor"]
        self.release()
        for seq, snap in ((3, False), (4, False), (2, True), (3, True)):
            self.assertRaises(Rejected, self.stocks, seq, "31", snapshot=snap)
            self.assertEqual(
                self.call("erp.check", {"scope": self.scopes["product"]}, "qa")[0], 409
            )
            self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.stocks(4, "30", snapshot=True)
        current = self.check("product")["anchor"]
        self.assertNotEqual(current, old)
        self.assertRaises(Rejected, self.stocks, 3, "31")
        self.assertEqual(self.check("product")["anchor"], current)
        version = self.grants["product"]
        self.assertEqual(self.consent("product", anchor=old, expected=version)[0], 409)
        self.assertEqual(
            self.consent("product", anchor=current, expected=version)[0], 200
        )
        self.assertTrue(self.app.basis("lead", self.dest)["basis"])

    def test_duplicate_conflict_and_return_to_identical_data_break_old_proof(self):
        self.release()
        first = self.check("product")["anchor"]
        self.assertRaises(Rejected, self.stocks, 1, "33")
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.stocks(1, "30", snapshot=True)
        second = self.check("product")["anchor"]
        self.assertNotEqual(first, second)
        self.assertRaises(Rejected, self.stocks, 2, "33", revision="stock-1")
        self.stocks(2, "33", snapshot=True)
        self.stocks(3, "30", revision="stock-1")
        self.assertNotIn(self.check("product")["anchor"], (first, second))
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])

    def test_corrupt_delta_blocks_only_its_projection(self):
        self.release()
        cases = [{"revision": v} for v in (False, -1, 0.0, "", None, 1 << 63)]
        cases += [dict(data={}), dict(status="unrecognized"), dict(valid_until=999)]
        for seq, bad in enumerate(cases, 2):
            self.assertRaises(Rejected, self.stocks, seq, "10", **bad)
            self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
            self.assertEqual(self.check("schedule")["comparison"], "compatible")
            self.stocks(seq, "30", snapshot=True, revision=0)
            self.assertIs(type(self.check("product")["revision"]), int)

    def test_denied_or_broken_observation_retires_only_the_checked_scope(self):
        original = self.api._reply

        def broken(q, sample):
            if error == "timeout":
                raise TimeoutError
            raw = json.loads(original(q, sample))
            if error == "denied":
                raw = dict(status="denied", request_sha256=raw["request_sha256"])
            elif error == "stale":
                raw["revision"] = "other"
            elif error == "forged":
                raw["request_sha256"] = "a" * 64
            return json.dumps(raw).encode()

        self.release()
        for error, code in [
            ("denied", 404),
            ("timeout", 503),
            ("forged", 502),
            ("stale", 409),
        ]:
            with self.subTest(error=error):
                scope = self.scopes["product"]
                with patch.object(self.api, "_reply", side_effect=broken):
                    self.assertEqual(
                        self.call("erp.check", dict(scope=scope), "qa")[0], code
                    )
                self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
                self.assertEqual(
                    self.call("erp.check", dict(scope=scope), "qa")[0], 404
                )
                self.assertEqual(self.check("schedule")["comparison"], "compatible")
                self.scopes["product"] = self.grant("product")
                self.stocks(1, "30")
                status, data = self.consent("product", expected=self.grants["product"])
                self.assertEqual(status, 200)
                self.grants["product"] = data["decision"]

    def test_late_failure_does_not_revoke_new_source_and_unrelated_updates_are_silent(
        self,
    ):
        scope = self.scopes["product"]
        original = self.api._reply

        def late(*_):
            self.stocks(2, "31")
            raise TimeoutError

        with patch.object(self.api, "_reply", side_effect=late):
            self.assertIn(
                self.call("erp.check", dict(scope=scope), "qa")[0], (409, 503)
            )
        self.assertEqual(self.check("product")["data"]["quantity"], "31")

        def concurrent(q, sample):
            self.dates(2, "2031-01-13")
            return original(q, sample)

        with patch.object(self.api, "_reply", side_effect=concurrent):
            self.assertEqual(self.check("product")["data"]["quantity"], "31")

    def test_exact_target_and_steward_are_required_before_replacement(self):
        proof = self.check("product")["anchor"]
        for change in (
            dict(purpose="another"),
            dict(target=self.sources["product"]),
            dict(view="shipping.earliest"),
            dict(resource="other"),
            dict(document=self.sources["schedule"]),
            dict(share_conflict=1),
            dict(onward={"doc": self.dest}),
        ):
            self.assertRaises(Rejected, self.grant, "product", **change)
        self.assertEqual(self.check("product")["anchor"], proof)
        self.app.rule("lead", self.dest, "p:editor", "edit", False, None, self.nonce())
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["product"]), "qa")[0], 409
        )
        self.app.rule("lead", self.dest, "p:editor", "edit", True, None, self.nonce())
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["product"]), "qa")[0], 409
        )
        self.scopes["product"] = self.grant("product")
        self.stocks(1, "30")
        self.assertNotEqual(self.check("product")["anchor"], proof)


class DecisionCuts(Orders):
    def test_revocation_before_commit_cannot_leave_release_or_receipt(self):
        req = self.request(anchor=self.check("product")["anchor"], expires=1200)

        def revoke(where):
            if where == "before_commit":
                self.api.revoke(self.scopes["product"])

        with patch.object(self.app, "fault", revoke):
            self.assertEqual(self.call("basis.decide", req, "qa")[0], 409)
        self.assertIsNone(self.app.one("SELECT 1 FROM attestations"))
        self.assertIsNone(
            self.app.one("SELECT 1 FROM receipts WHERE nonce=?", (req["nonce"],))
        )

    def test_invalidation_before_dispatch_commit_cannot_submit(self):
        i, d = self.signed_offer()

        def change(where):
            if where == "before_commit":
                self.stocks(2, "2")

        with patch.object(self.app, "fault", change):
            self.assertEqual(self.call("deliver", dict(i=i, digest=d), "lead")[0], 409)
        self.assertEqual(
            self.app.one("SELECT state FROM proposals WHERE id=?", (i,))[0], "approved"
        )
        self.assertFalse(list(self.sink.root.iterdir()))

    def test_no_bytes_after_revocation_at_read_boundary(self):
        self.release()
        for op, p, slot in [
            ("basis.get", dict(doc=self.dest), "product"),
            ("briefing", {}, "schedule"),
        ]:

            def revoke(_):
                self.server.before_chunk = None
                self.api.revoke(self.scopes[slot])

            self.server.before_chunk = revoke
            with self.assertRaises(http.client.IncompleteRead) as err:
                self.call(op, p, "lead")
            self.assertEqual(err.exception.partial, b"")

    def test_unknown_requires_evidence_even_after_source_is_lost(self):
        i, d = self.signed_offer()

        def lost(where):
            if where == "effect_before_ack":
                self.api.close(self.desk)
                raise OSError

        with patch.object(self.app, "fault", lost):
            self.assertEqual(self.call("deliver", dict(i=i, digest=d), "lead")[0], 503)
        self.assertEqual(self.todo("lead")[0]["action"], "check_receipt")
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
        self.assertEqual(
            self.call("reconcile", dict(i=i), "lead")[1]["receipt"], self.sink.lookup(i)
        )
        self.assertEqual(self.todo("lead")[0]["action"], "correct_delivery")
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_restart_forgets_delegation_but_preserves_receipts_and_prior_evidence(self):
        i, d = self.signed_offer()
        receipt = self.app.deliver("lead", i, d, self.sink)
        db = "\n".join(self.app.db.iterdump())
        for private in [
            *self.scopes.values(),
            self.desk,
            "stock-1",
            "shipping-1",
            "policy1",
            "2031-01-10",
        ]:
            self.assertNotIn(private, db)
        self.app.stop()
        self.app = self.server.app = self.make()
        self.api = self.app.erp
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["schedule"]), "qa")[0], 503
        )
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.assertEqual(self.todo("lead")[0]["action"], "correct_delivery")
        self.assertEqual(self.sink.lookup(i), receipt["receipt"])
        self.assertEqual(
            self.app.one("SELECT terminal FROM proposals WHERE id=?", (i,))[0],
            receipt["receipt"],
        )
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)

    def test_onward_delegation_requires_independent_exact_scope_from_both_sources(self):
        from test_prytaneia_derivation import DerivedFixture

        a = self.app
        self.tokens.update(
            a.seed(
                ["shipper"],
                {"logistics": ["shipper"]},
                [("dispatch", "logistics", ["shipper"])],
            )
        )
        self.next_doc = DerivedFixture.target(self)
        onward = a.basis_scope("qa", self.dest, "product", self.next_doc, "window")
        for slot in self.sources:
            self.assertEqual(self.consent(slot, onward=onward)[0], 409)
            self.scopes[slot] = self.grant(slot, onward=onward)
            if slot == "product":
                self.stocks(1, "30")
            else:
                self.dates(1, "2031-01-10")
            self.assertEqual(self.consent(slot, onward=onward)[0], 200)
        self.published = self.publish_offer(a.basis("lead", self.dest)["basis"])
        self.commitment = a.set_field(
            "lead", self.dest, "commitment", self.published, "Ready", 0, self.nonce()
        )["event"]
        DerivedFixture.forward(self, expires=1100)
        self.assertIsNotNone(a.basis("shipper", self.next_doc)["basis"])
        self.api.revoke(self.scopes["schedule"])
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])
        self.assertEqual(self.todo("shipper")[0]["action"], "await_inputs")


class MetadataOnly(Orders):
    def test_handover_never_expands_unreleased_or_released_field_bodies(self):
        import sqlite3

        def check_metadata():
            reads = []

            def observe(code, table, column, *_):
                if code == sqlite3.SQLITE_READ and table == "events":
                    reads.append(column)
                return sqlite3.SQLITE_OK

            with self.observe_sql(observe):
                for person in ("editor", "lead", "qa"):
                    self.app.briefing(person)
                    self.app.handover(person, include_released=True)
            self.assertNotIn("text", reads)

        self.set_input("product", "111")
        check_metadata()
        self.assertEqual(self.todo("lead")[0]["action"], "coordinate")
        self.set_input("product", "11")
        self.release()
        check_metadata()
        self.assertEqual(self.app.basis("lead", self.dest)["inputs"][0]["value"], "11")

    def test_failed_human_edit_does_not_change_conflict(self):
        before = self.todo("lead")

        def fail(where):
            if where == "before_commit":
                raise OSError

        with patch.object(self.app, "fault", fail):
            self.assertRaises(OSError, self.set_input, "product", "80")
        self.assertEqual(self.todo("lead"), before)
        self.set_input("product", "10")
        self.assertEqual(self.todo("lead"), before)
        self.set_input("product", "81")
        self.assertEqual(self.todo("lead")[0]["action"], "coordinate")
        self.stocks(2, "90")
        self.assertEqual(self.todo("lead"), before)

    def test_clone_copies_gate_but_not_grant_or_signal(self):
        self.stocks(2, "10")
        result = self.call(
            "release.open",
            dict(template=self.dest, title="Other quote", nonce=self.nonce()),
            "lead",
        )
        self.assertEqual(result[0], 200)
        clone = result[1]["doc"]
        self.assertEqual(
            [(r["doc"], r["action"]) for r in self.todo("lead")],
            [(self.dest, "coordinate"), (clone, "await_inputs")],
        )
        self.stocks(3, "25")
        request = self.request(
            doc=clone, anchor=self.check("product")["anchor"], expires=1200
        )
        self.assertEqual(self.call("basis.decide", request, "qa")[0], 409)
        self.assertIsNone(self.app.basis("lead", clone)["basis"])


class ScopeIsolation(CoordinationFixture):
    def test_two_personal_windows_never_supply_each_others_observation(self):
        a = self.app
        doc = self.sources["product"]
        a.rule("qa", doc, "p:alt", "read", True, None, self.nonce())

        def bind(who):
            desk = a.erp.workspace(
                self.tokens[who], "factory", policy_revision="p1", catalog="c" * 64
            )
            scope = a.erp.delegate(
                desk,
                document=doc,
                purpose="inspection",
                view="inventory.available",
                resource="lot-1",
                expires=1250,
            )
            return desk, scope

        desk, first = bind("qa")
        args = dict(
            document=doc,
            purpose="pickup",
            view="inventory.available",
            resource="lot-1",
            expires=1250,
        )
        sibling = a.erp.delegate(desk, **args)
        _, other = bind("alt")

        def read(who, scope):
            return self.call("erp.check", dict(scope=scope), who)

        def supply(scope, seq=1, qty="8"):
            a.erp.post(
                "factory",
                "lot-1",
                "inventory.available",
                seq,
                scope=scope,
                revision=f"r{seq}",
                data=dict(quantity=qty, unit="kg", review_required=False),
                valid_until=1200,
            )

        supply(first)
        self.assertEqual(read("qa", first)[1]["data"]["quantity"], "8")
        self.assertEqual(read("qa", sibling)[0], 409)
        self.assertEqual(read("alt", other)[0], 409)
        supply(sibling, qty="6")
        supply(other, qty="5")
        self.assertRaises(Rejected, supply, first, 3)
        self.assertEqual(read("qa", first)[0], 409)
        self.assertEqual(read("qa", sibling)[1]["data"]["quantity"], "6")
        self.assertEqual(read("alt", other)[1]["data"]["quantity"], "5")
        a.erp.close(desk)
        self.assertRaises(Rejected, supply, sibling, 2)
        self.assertEqual(read("alt", other)[1]["data"]["quantity"], "5")


class BusinessMeaning(Orders):
    def test_change_notice_retires_observed_basis_before_any_personal_refresh(self):
        old = self.release()
        stale = self.check("schedule")["anchor"]
        ticket = self.api.invalidate("factory", "order-8", "shipping.earliest")
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.assertEqual(self.todo("lead")[0]["action"], "await_inputs")
        self.assertEqual(self.check("product")["comparison"], "compatible")
        self.dates(2, "2031-01-10", revision="shipping-1", snapshot=True, notice=ticket)
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.assertNotEqual(self.check("schedule")["anchor"], stale)
        result = self.consent("schedule", expected=self.grants["schedule"])
        self.assertEqual(result[0], 200, result)
        self.assertNotEqual(old, self.app.basis("lead", self.dest)["basis"])

    def test_heartbeat_after_manual_approval_is_silent(self):
        digest = self.release()
        before = self.todo("lead")
        self.stocks(2, "30", revision="stock-1")
        self.assertEqual(self.app.basis("lead", self.dest)["basis"], digest)
        self.assertEqual(self.todo("lead"), before)
        self.stocks(3, "30")
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])

    def test_working_quantity_carries_the_agreed_unit_only_after_consent(self):
        for row in self.app.basis("lead", self.dest)["inputs"]:
            self.assertNotIn("unit", row)
        self.release()
        product, shipment = self.app.basis("lead", self.dest)["inputs"]
        self.assertEqual((product["value"], product.get("unit")), ("20", "kg"))
        self.assertNotIn("unit", shipment)
        self.api.revoke(self.scopes["product"])
        self.assertNotIn("unit", self.app.basis("lead", self.dest)["inputs"][0])

    def test_late_authority_loss_closes_exact_scope_even_after_a_snapshot(self):
        self.release()
        old = self.scopes["product"]
        self.stocks(5, "30", snapshot=True)
        # A delayed withdrawal is terminal for this grant. A higher observed
        # business cursor alone can never renew an employee's permission.
        self.stocks(2, None, status="denied", revision=None, data=None)
        self.assertEqual(self.call("erp.check", dict(scope=old), "qa")[0], 404)
        self.assertRaises(Rejected, self.stocks, 6, "30", snapshot=True)
        self.scopes["product"] = self.grant("product")
        self.stocks(1, "30")
        self.assertRaises(
            Rejected,
            self.api.post,
            "factory",
            "item-42",
            "inventory.available",
            3,
            scope=old,
            status="denied",
            revision=None,
            data=None,
            valid_until=1250,
        )
        self.assertEqual(self.check("product")["comparison"], "compatible")
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])

    def test_no_late_update_can_reopen_authority_denied_during_a_gap(self):
        self.release()
        self.assertRaises(Rejected, self.stocks, 3, "10")
        self.stocks(4, None, status="denied", data=None, revision=None)
        self.assertRaises(Rejected, self.stocks, 5, "30", snapshot=True)
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["product"]), "qa")[0], 404
        )
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])

    def test_employee_can_withdraw_a_consent_when_source_is_offline(self):
        i, d = self.signed_offer()
        self.stocks(2, None, status="unavailable", revision=None, data=None)
        req = self.request(
            active=False,
            version=None,
            event=None,
            expires=None,
            expected=self.grants["product"],
        )
        self.assertEqual(self.call("basis.decide", req, "qa")[0], 200)
        self.stocks(3, "30")
        self.assertEqual(self.todo("lead")[0]["action"], "recheck")
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)

    def test_after_review_show_conflicted_and_invalidated_fields_separately(self):
        self.signed_offer()
        self.stocks(2, "20")
        self.dates(2, "2032-05-20")
        (item,) = self.todo("lead")
        self.assertEqual(item["action"], "recheck")
        self.assertEqual(item["affected"], ["product", "schedule"])
        self.assertEqual(item.get("conflicts"), ["schedule"])
        self.api.revoke(self.scopes["schedule"])
        (item,) = self.todo("lead")
        self.assertNotIn("conflicts", item)
        self.assertEqual(item["affected"], ["product", "schedule"])

    def test_urgent_correction_keeps_precedence_but_conflict_needs_permission(self):
        i, d = self.signed_offer()
        self.app.deliver("lead", i, d, self.sink)
        self.stocks(2, "17")
        (item,) = self.todo("lead")
        self.assertEqual(item["action"], "correct_delivery")
        self.assertEqual(item.get("conflicts"), ["product"])
        self.scopes["product"] = self.grant("product", share_conflict=False)
        self.stocks(1, "17")
        self.assertNotIn("conflicts", self.todo("lead")[0])
        self.assertEqual(self.todo("lead")[0]["action"], "correct_delivery")


class LocalSubmissionBoundary(Orders):
    def test_lost_consent_after_durable_intent_but_before_sink_reservation(self):
        i, d = self.signed_offer()

        def lose(where):
            if where == "after_commit":
                self.api.revoke(self.scopes["product"])

        with (
            patch.object(self.app, "fault", lose),
            patch.object(self.sink, "submit", side_effect=AssertionError) as submit,
        ):
            self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
            submit.assert_not_called()
        self.assertEqual(
            tuple(
                self.app.one("SELECT state,terminal FROM proposals WHERE id=?", (i,))
            ),
            ("not_submitted", None),
        )
        self.assertEqual(self.todo("lead")[0]["action"], "recheck")
        self.assertFalse(list(self.sink.root.iterdir()))
        self.assertRaises(Rejected, self.app.reconcile_effect, "lead", i, self.sink)

    def test_cold_restore_needs_receipt_not_another_delivery(self):
        from office_authority import Office, Offline
        from office_storage import backup, restore, release_restore

        root = self.root.parent
        i, digest = self.signed_offer()
        old = backup(self.app, root / "approved")

        def lost(stage):
            if stage == "effect_before_ack":
                raise OSError("reply missing")

        with patch.object(self.app, "fault", lost):
            self.assertEqual(
                self.call("deliver", dict(i=i, digest=digest), "lead")[0], 503
            )
        self.api.invalidate("factory", "order-8", "shipping.earliest")
        current = backup(self.app, root / "current")
        restore(root / "approved", root / "stale", old)
        self.assertRaises(
            ValueError, release_restore, root / "stale", root / "current", current
        )
        self.assertEqual(
            restore(root / "current", root / "copy", current), self.app.checkpoint()
        )
        release_restore(root / "copy", root / "current", current)
        restored = Office(
            root / "copy", engine=Offline(), workers=0, clock=lambda: self.now[0]
        )
        try:

            def step():
                return [row["action"] for row in restored.briefing("lead")["items"]]

            self.assertEqual(step(), ["check_receipt"])
            self.assertIsNone(restored.basis("lead", self.dest)["basis"])
            with patch.object(
                self.sink, "submit", side_effect=AssertionError
            ) as submitted:
                self.assertRaises(
                    Rejected, restored.deliver, "lead", i, digest, self.sink
                )
                self.assertEqual(
                    restored.reconcile_effect("lead", i, self.sink)["receipt"],
                    self.sink.lookup(i),
                )
                self.assertEqual(step(), ["correct_delivery"])
                self.assertRaises(
                    Rejected, restored.reconcile_effect, "lead", i, self.sink
                )
                submitted.assert_not_called()
            self.assertEqual(restored.one("PRAGMA integrity_check")[0], "ok")
            self.assertIsNone(restored.one("PRAGMA foreign_key_check"))
        finally:
            restored.stop()

    def test_withdrawal_after_acceptance_keeps_the_independent_receipt(self):
        i, d = self.signed_offer()
        original = self.sink.submit

        def submit(proposal, packet):
            result = original(proposal, packet)
            self.api.revoke(self.scopes["product"])
            return result

        with patch.object(self.sink, "submit", submit):
            self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
        self.assertEqual(
            tuple(
                self.app.one("SELECT state,terminal FROM proposals WHERE id=?", (i,))
            ),
            ("delivered", self.sink.lookup(i)),
        )
        self.assertEqual(self.todo("lead")[0]["action"], "correct_delivery")
