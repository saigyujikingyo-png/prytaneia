"""Only the already effective use of a decision may survive an unrelated change."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import patch

from central import Rejected
from office_delegation import gate_spec
from test_prytaneia_delegation import Orders

CHANNEL = ("factory", "order-8", "shipping.earliest")
PROOF = {"shipping.earliest": 7, "destination": 3}
DAY = "2031-01-10"


class RevalidationTests(Orders):
    dependencies = {"schedule": list(PROOF)}

    def dates(self, seq, value, **kwargs):
        return super().dates(
            seq, value, **(dict(revision=seq, dependencies=PROOF) | kwargs)
        )

    def change(self, sequence=2, revision=2, **kwargs):
        row = dict(
            sequence=sequence, data={"date": DAY}, valid_until=1250, dependencies=PROOF
        )
        return self.api.apply_change(
            *CHANNEL, revision, snapshots={self.scopes["schedule"]: row | kwargs}
        )

    def receipts(self):
        return [
            (i, json.loads(body))
            for i, body in self.app.db.execute(
                "SELECT id,sources FROM tool_audit WHERE actor='@hestia' AND op='erp.revalidate' ORDER BY id"
            )
        ]

    def basis(self):
        return self.app.basis("lead", self.dest)["basis"]

    def test_only_current_bound_issuer_can_read_the_scoped_change_receipt(self):
        self.release()
        req = dict(doc=self.dest, slot="schedule")
        self.assertEqual(self.call("basis.inspect", req, "qa")[1]["state"], "current")
        self.change()
        self.change(3, 3)
        status, data = self.call("basis.inspect", req, "qa")
        self.assertEqual(status, 200)
        self.assertEqual(data["state"], "retained")
        self.assertEqual(
            data["last_check"],
            dict(from_revision=2, revision=3, from_sequence=2, sequence=3),
        )
        self.assertNotIn(self.scopes["schedule"], json.dumps(data))
        self.assertRaises(
            Rejected, self.app.inspect_basis, "qa", **req, login="invalid"
        )
        self.assertEqual(self.call("basis.inspect", req, "lead")[0], 404)
        self.change(4, 4, dependencies={**PROOF, "destination": 4})
        data = self.call("basis.inspect", req, "qa")[1]
        self.assertEqual(data["state"], "waiting")
        self.assertNotIn("last_check", data)

    def test_same_approval_new_check_and_no_notifications(self):
        i, d = self.signed_offer()
        before = self.basis()
        original = self.check("schedule")
        self.assertEqual(original["dependencies"], sorted(PROOF))
        actors = ("lead", "qa", "editor", "outsider")
        briefs = {p: self.app.briefing(p) for p in actors}
        self.change()
        self.change()  # duplicate event
        self.change(3, 3)
        self.assertEqual(before, self.basis())
        self.assertEqual(briefs, {p: self.app.briefing(p) for p in actors})
        self.assertEqual(self.app.one("SELECT count(*) FROM attestations")[0], 2)
        self.assertFalse(list(self.sink.root.iterdir()))
        current = self.check("schedule")
        self.assertNotEqual(current["anchor"], original["anchor"])
        self.assertEqual(current["revision"], 3)
        (audit, first), (_, last) = self.receipts()
        self.assertEqual(
            (first["from_revision"], first["revision"], last["revision"]), (1, 2, 3)
        )
        self.assertEqual(last["previous"], audit)
        self.assertEqual(last["decision"], self.grants["schedule"])
        self.assertEqual(last["anchor"], current["anchor"]["erp"])
        # A stale click cannot issue a new release, even though the old release is live.
        code, _ = self.consent(
            "schedule", anchor=original["anchor"], expected=self.grants["schedule"]
        )
        self.assertEqual(code, 409)
        self.assertEqual(self.call("deliver", dict(i=i, digest=d), "lead")[0], 200)
        self.assertTrue(self.sink.lookup(i))

    def test_first_observation_repeated_is_not_a_change(self):
        original = self.release()
        anchor = self.check("schedule")["anchor"]
        self.change(1, 1)
        self.assertEqual(self.basis(), original)
        self.assertEqual(self.check("schedule")["anchor"], anchor)
        self.assertFalse(self.receipts())

    def test_scope_substitution_cannot_replace_the_source(self):
        self.release()
        self.assertRaises(
            Rejected,
            self.api.apply_change,
            *CHANNEL,
            2,
            snapshots={self.scopes["product"]: {}},
        )
        self.assertIsNone(self.basis())
        self.assertEqual(self.check("product")["comparison"], "compatible")
        self.assertFalse(self.receipts())

    def test_untrusted_fields_cannot_stand_in_for_evidence(self):
        self.release()
        self.assertRaises(Rejected, self.change, unchanged=True)
        self.assertIsNone(self.basis())
        self.assertFalse(self.receipts())

    def test_late_denial_overrides_automatic_revalidation(self):
        i, digest = self.signed_offer()
        self.change()
        self.dates(1, None, status="denied", revision=None, data=None)
        self.assertIsNone(self.basis())
        self.assertRaises(Rejected, self.app.deliver, "lead", i, digest, self.sink)
        self.assertIsNone(self.sink.lookup(i))

    def test_office_git_source_replaced_with_same_bytes_is_a_new_decision(self):
        self.release()
        self.heads["schedule"] = self.issue_source("schedule")
        result = self.change()
        self.assertEqual(result["unavailable"], [self.scopes["schedule"]])
        self.assertIsNone(self.basis())
        self.assertFalse(self.receipts())

    def test_date_compatible_but_not_identical(self):
        i, d = self.signed_offer()
        self.change(data=dict(date="2031-01-11"))
        self.assertEqual(self.check("schedule")["comparison"], "compatible")
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)

    def test_same_visible_value_changed_dependency_and_no_resurrection(self):
        i, d = self.signed_offer()
        self.change(dependencies=dict(PROOF, destination=4))
        self.assertIsNone(self.basis())
        self.assertEqual(self.todo("lead")[0]["affected"], ["schedule"])
        self.change(3, 3)
        self.change(4, 4)
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
        self.assertEqual(
            self.consent("schedule", expected=self.grants["schedule"])[0], 200
        )
        self.assertIsNotNone(self.basis())
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)

    def test_strict_slots_and_ordinary_snapshot_remain_strict(self):
        self.release()
        self.api.apply_change(
            "factory",
            "item-42",
            "inventory.available",
            2,
            snapshots={
                self.scopes["product"]: dict(
                    sequence=2,
                    valid_until=1250,
                    data=dict(quantity="30", unit="kg", review_required=False),
                )
            },
        )
        self.assertIsNone(self.basis())
        self.dates(2, DAY)
        self.assertEqual(self.receipts(), [])
        self.assertEqual(
            [row["state"] for row in self.app.basis("lead", self.dest)["inputs"]],
            ["waiting", "waiting"],
        )

    def test_only_issuer_gets_names_no_values_and_cannot_declare_exceptions(self):
        self.release()
        self.change()
        self.assertEqual(
            self.call(
                "erp.check",
                dict(scope=self.scopes["schedule"], dependencies=PROOF),
                "qa",
            )[0],
            400,
        )
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["schedule"]), "lead")[0], 404
        )
        self.assertNotIn("dependencies", self.check("product"))
        visible = json.dumps([self.todo("lead"), self.app.basis("lead", self.dest)])
        for private in [
            "destination",
            self.scopes["schedule"],
            DAY,
            "order-8",
        ]:
            self.assertNotIn(private, visible)
            self.assertNotIn(private, json.dumps(self.receipts()))
        self.assertNotIn("dependencies", visible)
        self.assertRegex(self.receipts()[0][1]["dependencies"], r"^[0-9a-f]{64}$")
        self.assertNotIn(DAY, "\n".join(self.app.db.iterdump()))

    def test_shape_checks_and_missing_source_proof(self):
        spec = dict(view=CHANNEL[2], resource=CHANNEL[1])
        for bad in [
            True,
            [],
            "destination",
            ["destination"],
            [CHANNEL[2]] * 2,
            [CHANNEL[2], 1],
            [CHANNEL[2]] + [str(i) for i in range(8)],
        ]:
            with self.subTest(bad=bad):
                self.assertRaises(
                    Rejected, gate_spec, "ship.promised", dict(spec, dependencies=bad)
                )
        self.release()
        for seq, bad in enumerate(
            [
                None,
                {},
                True,
                {"destination": 3},
                dict(PROOF, destination=True),
                dict(PROOF, destination=-2),
                dict(PROOF, foreign=4),
            ],
            2,
        ):
            with self.subTest(bad=bad):
                result = self.change(seq, seq, dependencies=bad)
                self.assertEqual(result["unavailable"], [self.scopes["schedule"]])
                self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_one_use_missing_and_retry_do_not_disturb_the_other(self):
        self.signed_offer()
        before = self.basis()
        another = self.app.open_release("lead", self.dest, "Other job", self.nonce())[
            "doc"
        ]
        pending = self.grant("schedule", target=another)
        current = self.scopes["schedule"]
        row = dict(data=dict(date=DAY), valid_until=1250, dependencies=PROOF)
        self.api.post(*CHANNEL, 1, scope=pending, revision=1, **row)
        partial = {current: dict(row, sequence=2)}
        self.api.apply_change(*CHANNEL, 2, snapshots=partial)
        self.assertEqual(before, self.basis())
        self.assertEqual(self.call("erp.check", dict(scope=pending), "qa")[0], 409)
        self.api.apply_change(*CHANNEL, 2, snapshots=partial)
        self.assertEqual(before, self.basis())
        self.assertEqual(len(self.receipts()), 1)
        # A malformed counter for one decision must not revoke the other.
        result = self.api.apply_change(
            *CHANNEL,
            3,
            snapshots={
                current: dict(row, sequence=3),
                pending: dict(row, sequence=3, dependencies={}),
            },
        )
        self.assertEqual(before, self.basis())
        self.assertEqual(result["unavailable"], [pending])
        self.assertEqual(len(self.receipts()), 2)
        self.api.post(
            *CHANNEL, 4, scope=current, revision=3, notice=result["notice"], **row
        )
        self.assertEqual(before, self.basis())

    def test_separate_snapshot_cannot_roll_back_a_counted_source(self):
        self.release()
        self.change()
        notice = self.api.invalidate(*CHANNEL)
        self.assertRaises(
            Rejected, self.dates, 3, DAY, revision=1, snapshot=True, notice=notice
        )
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["schedule"]), "qa")[0], 409
        )
        self.assertIsNone(self.basis())

    def test_missing_and_unavailable_do_not_forget_the_announced_version(self):
        self.release()
        state = self.api.apply_change(*CHANNEL, 2, snapshots={})
        notice = state["notice"]
        self.dates(
            2,
            None,
            revision=None,
            data=None,
            status="unavailable",
            notice=notice,
            snapshot=True,
        )
        self.assertRaises(
            Rejected, self.dates, 3, DAY, revision=1, notice=notice, snapshot=True
        )
        self.dates(4, DAY, revision=2, notice=notice, snapshot=True)
        self.assertEqual(self.check("schedule")["revision"], 2)
        self.assertIsNone(self.basis())

    def test_backwards_revision_cannot_become_a_fresh_manual_approval(self):
        self.release()
        self.change()
        self.change(3, 1)
        self.assertIsNone(self.basis())
        self.assertEqual(
            self.call("erp.check", dict(scope=self.scopes["schedule"]), "qa")[0], 409
        )

    def test_incomplete_refresh_cannot_be_turned_into_a_clean_change(self):
        self.release()
        self.api.apply_change(*CHANNEL, 2, snapshots={})
        self.assertIsNone(self.basis())
        self.change()
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_sequence_gap_does_not_renew(self):
        self.release()
        self.change(3, 2)
        self.assertIsNone(self.basis())

    def test_revision_gap_does_not_renew(self):
        self.release()
        self.change(2, 3)
        self.assertIsNone(self.basis())

    def test_new_freshness_limit_does_not_renew(self):
        self.release()
        self.change(valid_until=1251)
        self.assertIsNone(self.basis())

    def test_no_new_release_and_no_regrant(self):
        self.change()
        self.assertEqual(self.receipts(), [])
        self.assertIsNone(self.basis())
        self.release()
        self.api.revoke(self.scopes["schedule"])
        self.scopes["schedule"] = self.grant("schedule")
        self.dates(1, DAY)
        self.change()
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_expired_decision_and_expiry_during_transaction(self):
        self.release()

        def expire(where):
            if where == "before_commit":
                self.now[0] = 1200

        with patch.object(self.app, "fault", expire):
            self.assertRaises(Rejected, self.change)
        self.assertEqual(self.receipts(), [])
        self.assertIsNone(self.basis())
        self.change(3, 3)
        self.assertIsNone(self.basis())

    def test_original_expiry_stands(self):
        self.release()
        self.change()
        self.assertIsNotNone(self.basis())
        self.now[0] = 1200
        self.assertIsNone(self.basis())

    def test_human_changed_the_claim_even_to_the_same_value(self):
        self.release()
        self.set_input("schedule", "2031-01-12")
        self.change()
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_no_positive_decision_after_a_withdrawal(self):
        self.release()
        req = self.request(
            "schedule",
            active=False,
            version=None,
            event=None,
            expires=None,
            expected=self.grants["schedule"],
        )
        self.assertEqual(self.call("basis.decide", req, "qa")[0], 200)
        self.change()
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_after_commit_revocation_cannot_restore_a_dead_scope(self):
        self.release()

        def lose(stage):
            if stage == "after_commit":
                self.api.revoke(self.scopes["schedule"])

        with patch.object(self.app, "fault", lose):
            self.assertRaises(Rejected, self.change)
        self.assertIsNone(self.basis())
        self.assertNotIn(self.scopes["schedule"], self.api._facts)

    def test_failed_audit_never_carries_over(self):
        self.release()

        def fail(stage):
            if stage == "before_commit":
                raise OSError("synthetic full disk")

        with patch.object(self.app, "fault", fail):
            self.assertRaises(OSError, self.change)
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_receipt_integrity_is_required_after_commit(self):
        i, d = self.signed_offer()
        self.change()
        with self.app.tx():
            self.app.db.execute(
                "UPDATE tool_audit SET sources='{}' WHERE op='erp.revalidate'"
            )
        self.assertIsNone(self.basis())
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)

    def test_no_continuity_on_restart(self):
        self.release()
        self.change()
        self.assertIsNotNone(self.basis())
        self.app.stop()
        self.app = self.server.app = self.make()
        self.api = self.app.erp
        self.assertIsNone(self.basis())
        self.assertEqual(len(self.receipts()), 1)

    def test_no_delivery_retry_or_correction_for_unaffected_receipt(self):
        i, d = self.signed_offer()

        def lost(stage):
            if stage == "effect_before_ack":
                raise OSError("unknown result")

        with patch.object(self.app, "fault", lost):
            self.assertEqual(self.call("deliver", dict(i=i, digest=d), "lead")[0], 503)
        self.change()
        self.assertEqual(self.todo("lead")[0]["action"], "check_receipt")
        self.assertRaises(Rejected, self.app.deliver, "lead", i, d, self.sink)
        self.assertEqual(self.call("reconcile", dict(i=i), "lead")[0], 200)
        self.assertFalse(self.todo("lead"))
        self.change(3, 3, dependencies=dict(PROOF, destination=4))
        self.assertEqual(self.todo("lead")[0]["action"], "correct_delivery")
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_long_poll_skips_the_internal_fence_until_the_real_change(self):
        self.signed_offer()
        original = self.app.briefing("lead")["revision"]
        first, again = threading.Event(), threading.Event()
        wait = self.app.cv.wait

        def observe(timeout):
            (again if first.is_set() else first).set()
            return wait(timeout)

        with patch.object(self.app.cv, "wait", observe), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(
                self.call, "briefing", dict(since=original, wait_ms=3000), "lead"
            )
            self.assertTrue(first.wait(1))
            self.change()
            self.assertTrue(again.wait(1))
            self.assertFalse(pending.done())
            self.change(3, 3, dependencies=dict(PROOF, destination=4))
            code, body = pending.result(timeout=2)
        self.assertEqual(code, 200)
        self.assertNotEqual(body["revision"], original)
        self.assertEqual([i["action"] for i in body["items"]], ["recheck"])
        self.assertEqual(body["items"][0]["affected"], ["schedule"])

    def test_a_second_use_requires_its_own_decision(self):
        from test_prytaneia_derivation import DerivedFixture

        self.tokens.update(
            self.app.seed(
                ["shipper"],
                {"logistics": ["shipper"]},
                [("dispatch", "logistics", ["shipper"])],
            )
        )
        target = DerivedFixture.target(self)
        onward = self.app.basis_scope("qa", self.dest, "schedule", target, "window")
        self.scopes["schedule"] = self.grant("schedule", onward=onward)
        self.dates(1, DAY)
        self.assertEqual(self.consent("schedule", onward=onward)[0], 200)
        self.assertEqual(self.consent("product")[0], 200)
        self.assertIsNotNone(self.basis())
        self.change()
        self.assertIsNone(self.basis())
        self.assertEqual(self.receipts(), [])

    def test_human_renewal_starts_a_separate_audit(self):
        self.release()
        self.change()
        code, release = self.consent("schedule", expected=self.grants["schedule"])
        self.assertEqual(code, 200)
        self.change(3, 3)
        self.assertIsNotNone(self.basis())
        self.assertIsNone(self.receipts()[-1][1]["previous"])
        self.assertEqual(self.receipts()[-1][1]["decision"], release["decision"])

    def test_inflight_erp_response_is_never_reused(self):
        old = self.api._reply
        started, resume = threading.Event(), threading.Event()

        def delayed(query, sample):
            started.set()
            self.assertTrue(resume.wait(2))
            return old(query, sample)

        self.release()
        with patch.object(self.api, "_reply", delayed), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(
                self.call, "erp.check", dict(scope=self.scopes["schedule"]), "qa"
            )
            try:
                self.assertTrue(started.wait(2))
                self.change()
            finally:
                resume.set()
            self.assertEqual(pending.result(timeout=3)[0], 409)
        self.assertIsNotNone(self.basis())


class QuantityRevalidationTests(Orders):
    dependencies = {"product": ["inventory.available", "reservation"]}
    counts = {"inventory.available": 3, "reservation": 9}

    def stocks(self, seq, value, **kwargs):
        return super().stocks(
            seq, value, revision=seq, dependencies=self.counts, **kwargs
        )

    def refresh(self, seq, **updates):
        self.api.apply_change(
            "factory",
            "item-42",
            "inventory.available",
            seq,
            snapshots={
                self.scopes["product"]: dict(
                    sequence=seq,
                    valid_until=1250,
                    data=dict(quantity="30", unit="kg", review_required=False)
                    | updates,
                    dependencies=self.counts,
                )
            },
        )

    def test_disputed_quantity_even_if_units_and_counters_agree(self):
        original = self.release()
        self.refresh(2)
        self.assertEqual(self.app.basis("lead", self.dest)["basis"], original)
        self.refresh(3, review_required=True)
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
        self.assertEqual(self.check("product")["comparison"], "unverified")

    def test_units_cannot_be_silently_converted(self):
        self.release()
        self.refresh(2, unit="t")
        self.assertIsNone(self.app.basis("lead", self.dest)["basis"])
