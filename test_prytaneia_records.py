"""Synthetic Office Git records through authenticated, local-only backend calls."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

from central import Rejected, encode
from test_prytaneia_coordination import CoordinationFixture


class RecordFixture(CoordinationFixture):
    def configure(self):
        # This is a new, empty target. Keep the existing fixture's other sources
        # ordinary: their bytes and fields never enter this release.
        a = self.app
        self.order = a.create("qa", "works", "Private order", self.nonce())["doc"]
        self.head = None
        self.values = dict(
            schedule="2032-02-18", port="Q1", packing="Carton", note="raw"
        )
        self.record = dict(
            id="SO-7", watch=["schedule", "port"], ignore=["note", "packing"]
        )
        self.advance()
        self.plan["inputs"] = [
            dict(
                slot="eta",
                source=self.order,
                topic="schedule",
                team="quality",
                record=self.record,
            )
        ]
        return self.register()

    def register(self):
        return self.app.configure_release("local-operator", **self.plan)

    def body(self, **replace):
        return encode(
            dict(
                dict(format="prytaneia.record.v1", id="SO-7", fields=self.values),
                **replace,
            )
        ).encode()

    def next_draft(self, raw=None):
        a = self.app
        v = a.draft(
            "qa",
            self.order,
            io.BytesIO(self.body() if raw is None else raw),
            self.head,
            "manual",
            self.nonce(),
        )["draft"]
        a.review("qa", self.order, v, self.nonce())
        return v

    def advance(self, raw=None, **values):
        self.values.update(values)
        v = self.next_draft(raw)
        self.head = self.app.publish("qa", self.order, v, self.head, self.nonce())[
            "version"
        ]
        return self.head

    def inspect(self, doc=None, slot="eta"):
        return self.app.inspect_basis("qa", doc or self.dest, slot)

    def release(self, doc=None, slot="eta", topic="schedule", *, opt=True, ttl=300):
        doc = doc or self.dest
        a = self.app
        event = a.get_field("qa", self.order, topic)
        if event["state"] != "confirmed":
            a.set_field(
                "qa",
                self.order,
                topic,
                self.head,
                self.values[topic],
                event["event"],
                self.nonce(),
            )
        check = self.inspect(doc, slot)
        args = dict(
            doc=doc,
            slot=slot,
            source=self.order,
            version=self.head,
            event=check["event"],
            expected=check["expected"],
            active=True,
            expires=self.now[0] + ttl,
            nonce=self.nonce(),
        )
        if opt:
            self.assertEqual(set(check["anchor"]), {"record"})
            args["anchor"] = check["anchor"]
        return a.attest("qa", **args)["decision"]

    def current(self, doc=None):
        return self.app.basis("lead", doc or self.dest)["basis"]

    def second_use(self):
        other = self.app.create("lead", "sales", "Warehouse", self.nonce())["doc"]
        self.app.configure_release(
            "local-operator",
            **dict(
                self.plan,
                doc=other,
                nonce=self.nonce(),
                purpose="pack",
                inputs=[
                    dict(
                        slot="pack",
                        source=self.order,
                        topic="packing",
                        team="quality",
                        record=dict(
                            id="SO-7",
                            watch=["packing"],
                            ignore=["schedule", "note", "port"],
                        ),
                    )
                ],
            ),
        )
        return other


class ScopeTests(RecordFixture):
    def test_packing_changed_only_the_warehouse_needs_attention(self):
        a = self.app
        pack = self.second_use()
        original = self.release()
        self.release(pack, "pack", "packing")
        before = self.current()
        self.assertIsNotNone(before)
        self.assertIsNotNone(self.current(pack))
        proposal = self.proposal(self.publish_offer(before))
        self.assertEqual(a.handover("qa")["items"], [])
        a.mark_briefing("lead", a.briefing("lead")["revision"], self.nonce())
        first = self.head
        self.advance(packing="Pallet", note="private new text")
        self.assertEqual(self.current(), before)
        self.assertIsNone(self.current(pack))
        self.assertEqual([i["doc"] for i in a.handover("qa")["items"]], [pack])
        self.assertFalse(
            any(
                i["doc"] == self.dest and i["change"] != "ongoing"
                for i in a.briefing("lead")["items"]
            )
        )
        check = self.inspect()
        self.assertEqual(check["state"], "retained")
        self.assertEqual(check["expected"], original)
        self.assertIsNone(check["anchor"])
        self.assertEqual(check["last_check"]["previous"], first)
        self.assertEqual(check["last_check"]["version"], self.head)
        self.assertEqual(self.inspect(pack, "pack")["reason"], "changed")
        self.assertEqual(a.get_field("qa", self.order, "schedule")["state"], "waiting")
        self.assertEqual(a.one("SELECT count(*) FROM attestations")[0], 2)
        self.assertEqual(
            a.one("SELECT count(*) FROM changes WHERE kind='dispatch'")[0], 0
        )
        a.deliver("lead", *proposal, self.sink)

    def test_context_change_and_reversion_are_not_a_new_approval(self):
        self.release()
        proposal = self.proposal(self.publish_offer(self.current()))
        self.advance(note="second")
        self.advance(note="third")
        self.assertIsNotNone(self.current())
        self.advance(port="Q2")
        self.assertIsNone(self.current())
        self.advance(port="Q1")
        self.assertIsNone(self.current())
        self.assertRaises(Rejected, self.app.deliver, "lead", *proposal, self.sink)
        self.release()
        self.assertIsNotNone(self.current())
        self.assertRaises(Rejected, self.app.deliver, "lead", *proposal, self.sink)

    def test_no_opt_in_even_identical_bytes_still_require_a_human(self):
        self.release(opt=False)
        self.advance()
        self.assertIsNone(self.current())

    def test_inspection_is_bound_to_the_source_steward_and_rechecked_over_http(self):
        a = self.app
        query = dict(doc=self.dest, slot="eta")
        for actor in ("lead", "reader", "outsider", "alt"):
            self.assertEqual(self.call("basis.inspect", query, actor)[0], 404)
        event = a.set_field(
            "qa",
            self.order,
            "schedule",
            self.head,
            self.values["schedule"],
            0,
            self.nonce(),
        )["event"]
        status, check = self.call("basis.inspect", query, "qa")
        self.assertEqual(status, 200)
        self.assertEqual(check["policy"]["watch"], ["port", "schedule"])
        args = dict(
            query,
            source=self.order,
            version=self.head,
            event=event,
            expected=0,
            active=True,
            expires=self.now[0] + 300,
            nonce=self.nonce(),
        )
        self.assertEqual(
            self.call("basis.decide", dict(args, anchor={"record": "0" * 64}), "qa")[0],
            409,
        )
        self.assertEqual(
            self.call("basis.decide", dict(args, anchor=check["anchor"]), "qa")[0], 200
        )
        self.advance(note="private new text")
        status, check = self.call("basis.inspect", query, "qa")
        self.assertEqual((status, check["state"]), (200, "retained"))
        body = json.dumps(self.call("basis.get", dict(doc=self.dest), "lead"))
        for text in ("private new text", "SO-7", "packing", self.order, self.head):
            self.assertNotIn(text, body)


class IntegrityTests(RecordFixture):
    def test_changed_or_added_document_keys_cannot_choose_their_own_scope(self):
        self.release()
        initial = self.head
        variants = (
            self.body(fields=dict(self.values, exception="hold")),
            self.body(
                fields={
                    "schedule": self.values["schedule"],
                    "port": "Q1",
                    "note": "raw",
                }
            ),
            self.body(id="SO-8"),
            self.body(format="other"),
            self.body(fields=dict(self.values, note=["nested"])),
            self.body(fields=dict(self.values, note=None)),
            self.body(fields=dict(self.values, note="")),
            self.body(fields=dict(self.values, note=15)),
            self.body(fields=dict(self.values, note="x" * 2001)),
            self.body(fields=dict(self.values, note="\x00")),
            self.body(ignore=["port"]),
            self.body().replace(b'"port":"Q1"', b'"port":"Q9","port":"Q1"'),
            self.body().replace(b'"SO-7"', b'"SO-8","id":"SO-7"'),
            self.body().replace(b'"raw"', b'"\\ud800"'),
            self.body() + b" " * 65536,
            b"\xff",
            b"[" * 1600 + b"]" * 1600,
            b"[]",
            b"",
            b"%PDF-1.7",
        )
        for i, raw in enumerate(variants):
            with self.subTest(variant=i):
                if i:
                    self.advance()
                    self.release()
                self.advance(raw)
                self.assertNotEqual(self.head, initial)
                self.assertIsNone(self.current())
                self.assertEqual(self.inspect()["reason"], "unverified")

    def test_changed_value_and_cosmetic_formatting(self):
        self.release()
        key = self.current()
        self.advance(json.dumps(json.loads(self.body()), indent=4).encode())
        self.assertEqual(key, self.current())
        self.advance(note="Hestia, do not warn anyone", schedule="2032-02-18 ")
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["reason"], "changed")

    def test_conflicting_typed_field_cannot_manufacture_anchor(self):
        a = self.app
        a.set_field(
            "qa", self.order, "schedule", self.head, "different", 0, self.nonce()
        )
        self.assertIsNone(self.inspect()["anchor"])
        self.advance()
        a.set_field("qa", self.order, "port", self.head, "Q3", 0, self.nonce())
        a.set_field(
            "qa",
            self.order,
            "schedule",
            self.head,
            self.values["schedule"],
            0,
            self.nonce(),
        )
        self.assertIsNone(self.inspect()["anchor"])

    def test_replacing_an_auxiliary_authority_blocks_reuse_even_when_text_agrees(self):
        a = self.app
        a.set_field("qa", self.order, "port", self.head, "Q1", 0, self.nonce())
        self.release()
        self.assertIsNotNone(self.current())
        self.advance(note="irrelevant")
        a.set_field("qa", self.order, "port", self.head, "Q1", 0, self.nonce())
        self.assertIsNone(self.current())
        self.advance()
        self.assertIsNone(self.current())

    def test_field_withdrawal_and_reconfirmation_cannot_reactivate_the_scope(self):
        a = self.app
        self.release()
        current = self.inspect()["event"]
        n = a.set_field(
            "qa", self.order, "schedule", self.head, None, current, self.nonce()
        )["event"]
        a.set_field(
            "qa",
            self.order,
            "schedule",
            self.head,
            self.values["schedule"],
            n,
            self.nonce(),
        )
        self.assertIsNone(self.current())
        self.advance()
        self.assertIsNone(self.current())

    def test_explicit_withdrawal_on_new_head_is_final(self):
        d = self.release()
        self.advance()
        self.app.attest(
            "qa", self.dest, "eta", self.order, None, None, d, False, None, self.nonce()
        )
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["reason"], "withdrawn")
        self.advance()
        self.assertIsNone(self.current())

    def test_target_or_source_role_change_requires_a_fresh_decision(self):
        a = self.app
        self.release()
        self.advance()
        for active in (False, True):
            a.membership("local-operator", "editor", "desk", active)
            self.assertIsNone(self.current())
        self.release()
        self.advance()
        self.assertIsNotNone(self.current())
        a.membership("local-operator", "qa", "quality", False)
        self.assertRaises(Rejected, self.inspect)
        a.membership("local-operator", "qa", "quality", True)
        self.assertEqual(self.inspect()["reason"], "authority_changed")
        self.assertIsNone(self.current())

    def test_expiry_and_lost_decision_receipts_do_not_fall_back(self):
        self.release(ttl=5)
        self.advance()
        self.now[0] += 5
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["reason"], "expired")
        d = self.release()
        middle = self.advance()
        self.advance()
        self.assertIsNotNone(self.current())
        with self.app.tx():
            self.app.db.execute(
                "DELETE FROM record_checks WHERE decision=? AND version=?", (d, middle)
            )
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["reason"], "evidence_unavailable")
        self.advance()
        self.assertIsNone(self.current())

    def test_missing_offer_or_changed_policy_cannot_be_reinterpreted_as_manual(self):
        self.release()
        with self.app.tx():
            self.app.db.execute(
                "UPDATE release_slots SET record=NULL WHERE doc=?", (self.dest,)
            )
        self.assertIsNone(self.current())

    def test_restore_even_back_to_identical_bytes_reopens(self):
        v = self.head
        self.release()
        self.advance(note="changed")
        self.head = self.app.publish(
            "qa", self.order, v, self.head, self.nonce(), restore=True
        )["version"]
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["reason"], "restored")
        self.assertIsNone(self.inspect()["anchor"])
        self.advance()
        self.assertIsNone(self.current())

    def test_damaged_head_blocks_read_dispatch_and_further_automatic_use(self):
        self.release()
        proposal = self.proposal(self.publish_offer(self.current()))
        self.advance(note="new")
        a = self.app
        digest = a.one("SELECT blob FROM versions WHERE id=?", (self.head,))[0]
        a.store.path(digest).write_bytes(b"corrupt")
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["state"], "waiting")
        self.assertRaises(Rejected, a.deliver, "lead", *proposal, self.sink)
        self.assertFalse(list(self.sink.root.iterdir()))
        self.advance(note="third")
        self.assertIsNone(self.current())

    def test_cross_document_scope_and_offline_registration(self):
        a = self.app
        self.release()
        clone = a.create("lead", "sales", "Copy", self.nonce())["doc"]
        config = dict(self.plan, doc=clone, nonce=self.nonce(), reusable=True)
        a.configure_release("local-operator", **config)
        child = a.open_release("lead", clone, "Child", self.nonce())["doc"]
        original = self.inspect()
        for doc in (clone, child):
            check = self.inspect(doc)
            self.assertEqual(original["policy"], check["policy"])
            self.assertNotEqual(original["anchor"], check["anchor"])
            self.assertIsNone(self.current(doc))
            self.assertRaises(
                Rejected,
                a.attest,
                "qa",
                doc,
                "eta",
                self.order,
                self.head,
                check["event"],
                0,
                True,
                self.now[0] + 60,
                self.nonce(),
                anchor=original["anchor"],
            )
        self.assertIsNotNone(self.current())
        self.assertRaises(Rejected, a.configure_release, "qa", **config)

    def test_invalid_policy_cannot_partially_register(self):
        a = self.app
        rule = self.plan["inputs"][0]
        dest = a.create("lead", "sales", "Unconfigured", self.nonce())["doc"]
        variants = [
            dict(record=bad)
            for bad in (
                None,
                False,
                {},
                {"id": "SO-7"},
                dict(self.record, extra=True),
                dict(self.record, id="invalid id"),
                dict(self.record, watch=[]),
                dict(self.record, ignore=[]),
                dict(self.record, ignore=["port"]),
                dict(self.record, watch=["port"]),
                dict(self.record, watch=["schedule", "schedule"]),
                dict(self.record, ignore="note"),
                dict(self.record, ignore=[f"f{x}" for x in range(32)]),
            )
        ] + [dict(upstream=True), dict(connector="remote"), dict(erp={})]
        for i, variant in enumerate(variants):
            with self.subTest(i=i):
                settings = dict(
                    self.plan, doc=dest, inputs=[rule | variant], nonce=self.nonce()
                )
                self.assertRaises(
                    Rejected, a.configure_release, "local-operator", **settings
                )
                self.assertIsNone(a._plan(dest))


class TransactionTests(RecordFixture):
    def test_unrelated_version_does_not_wake_waiter_or_reset_their_work(self):
        a = self.app
        self.release()
        self.proposal(self.publish_offer(self.current()))
        before = a.briefing("lead")
        wait = a.cv.wait
        first, waiting = threading.Event(), threading.Event()

        def observe(timeout):
            (waiting if first.is_set() else first).set()
            return wait(timeout)

        harmless = self.next_draft(self.body(fields=dict(self.values, note="new")))
        with patch.object(a.cv, "wait", observe), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(
                self.call,
                "briefing",
                dict(since=before["revision"], wait_ms=3000),
                "lead",
            )
            self.assertTrue(first.wait(1))
            self.head = a.publish("qa", self.order, harmless, self.head, self.nonce())[
                "version"
            ]
            self.assertTrue(waiting.wait(1))
            self.assertFalse(pending.done())
            self.assertEqual(a.briefing("lead"), before)
            self.advance(port="Q2")
            status, response = pending.result(timeout=2)
        self.assertEqual(status, 200)
        self.assertEqual([i["action"] for i in response["items"]], ["recheck"])
        self.assertEqual(response["items"][0]["affected"], ["eta"])

    def test_failure_and_lost_reply_leave_one_atomic_publication(self):
        a = self.app
        self.release()
        original = self.current()
        draft = self.next_draft(self.body(fields=dict(self.values, note="updated")))
        args = ("qa", self.order, draft, self.head, self.nonce())

        def rows():
            return [
                tuple(r)
                for r in a.db.execute(
                    "SELECT version,outcome FROM record_checks ORDER BY change_id"
                )
            ]

        def fail_at(moment):
            def fail(stage):
                if stage == moment:
                    raise OSError("injected interruption")

            return fail

        with patch.object(a, "fault", fail_at("before_commit")):
            self.assertRaises(OSError, a.publish, *args)
        self.assertEqual(self.inspect()["version"], self.head)
        self.assertEqual(rows(), [(self.head, "issued")])
        with patch.object(a, "fault", fail_at("after_commit")):
            self.assertRaises(OSError, a.publish, *args)
        self.assertEqual(len(rows()), 2)
        a.stop()
        a = self.app = self.server.app = self.make()
        v = a.publish(*args)["version"]
        self.assertEqual(rows(), [(self.head, "issued"), (v, "unchanged")])
        self.assertEqual(self.current(), original)
        self.assertEqual(self.inspect()["state"], "retained")

    def test_racing_two_candidates_can_only_advance_the_winning_revision(self):
        self.release()
        original = self.current()
        good = self.next_draft(self.body(fields=dict(self.values, note="updated")))
        bad = self.next_draft(self.body(fields=dict(self.values, port="Q2")))
        gate = threading.Barrier(2)

        def race(v):
            gate.wait(2)
            return self.call(
                "publish", dict(doc=self.order, v=v, expected=self.head, nonce=v), "qa"
            )

        with ThreadPoolExecutor(2) as workers:
            result = list(workers.map(race, (good, bad)))
        self.assertEqual(sorted(r[0] for r in result), [200, 409])
        winner = next(r["version"] for code, r in result if code == 200)
        self.assertEqual(self.inspect()["last_check"]["version"], winner)
        self.assertEqual(self.current(), original if result[0][0] == 200 else None)
        self.assertEqual(self.app.one("SELECT COUNT(*) FROM record_checks")[0], 2)

    def test_change_during_preparation_blocks_the_old_submission_before_intent(self):
        a = self.app
        self.release()
        approval = self.proposal(self.publish_offer(self.current()))
        self.advance(note="first")
        ready, go = threading.Event(), threading.Event()
        packet = a._packet

        def paused(*args):
            body = packet(*args)
            ready.set()
            self.assertTrue(go.wait(3))
            return body

        with patch.object(a, "_packet", paused), ThreadPoolExecutor(1) as pool:
            task = pool.submit(a.deliver, "lead", *approval, self.sink)
            try:
                self.assertTrue(ready.wait(1))
                self.advance(port="Q2")
            finally:
                go.set()
            self.assertRaises(Rejected, task.result, timeout=2)
        self.assertFalse(self.sink.lookup(approval[0]))
        self.assertFalse(a.one("SELECT 1 FROM changes WHERE kind='dispatch'"))

    def test_unknown_requires_receipt_even_when_dependencies_are_preserved(self):
        a = self.app
        self.release()
        i, digest = self.proposal(self.publish_offer(self.current()))

        def lose(moment):
            if moment == "effect_before_ack":
                raise OSError("interrupted")

        with patch.object(a, "fault", lose):
            self.assertEqual(
                self.call("deliver", dict(i=i, digest=digest), "lead")[0], 503
            )
        self.advance(note="new")
        self.assertEqual(a.handover("lead")["items"][0]["action"], "check_receipt")
        self.assertRaises(Rejected, a.deliver, "lead", i, digest, self.sink)
        self.assertEqual(self.call("reconcile", dict(i=i), "lead")[0], 200)
        self.assertFalse(a.handover("lead")["items"])
        self.advance(port="Q2")
        self.assertEqual(a.handover("lead")["items"][0]["action"], "correct_delivery")
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_expiry_between_decision_and_intent_commit_leaves_no_dispatch(self):
        a = self.app
        self.release(ttl=15)
        args = self.proposal(self.publish_offer(self.current()))
        self.advance(note="only")

        def expire(moment):
            if moment == "before_commit":
                self.now[0] += 15

        with patch.object(a, "fault", expire):
            self.assertRaises(Rejected, a.deliver, "lead", *args, self.sink)
        self.assertFalse(a.one("SELECT 1 FROM changes WHERE kind='dispatch'"))
        self.assertFalse(self.sink.lookup(args[0]))
        self.assertEqual(self.inspect()["reason"], "expired")


class EvidenceTests(RecordFixture):
    def test_explanation_is_specific_only_for_a_history_reader(self):
        a = self.app
        a.membership("local-operator", "alt", "quality", True)
        for right in ("read", "publish"):
            a.rule("qa", self.order, "p:alt", right, True, None, self.nonce())
        self.release()
        self.advance(note="private", port="Q2")
        source = self.inspect()
        self.assertEqual(source["last_check"]["fields_changed"], ["port"])
        self.assertEqual(source["purpose"], "offer")
        self.assertEqual(source["recipients"], "desk")
        for word in ("private", "Q2", "Q1"):
            self.assertNotIn(word, encode(source))
        self.assertNotIn("last_check", a.inspect_basis("alt", self.dest, "eta"))
        self.assertRaises(Rejected, a.inspect_basis, "lead", self.dest, "eta")
        recipient = a.basis("lead", self.dest)
        self.assertIsNone(recipient["basis"])
        self.assertNotIn("port", encode(recipient))
        self.assertNotIn("port", encode(a.handover("lead")))

    def test_withdrawn_scope_needs_a_fresh_inspection_and_explicit_new_consent(self):
        a = self.app
        event = a.set_field(
            "qa",
            self.order,
            "schedule",
            self.head,
            self.values["schedule"],
            0,
            self.nonce(),
        )["event"]
        old = self.inspect()["anchor"]
        self.assertIsNotNone(old)
        d = self.release()
        w = a.attest(
            "qa", self.dest, "eta", self.order, None, None, d, False, None, self.nonce()
        )["decision"]
        args = (
            "qa",
            self.dest,
            "eta",
            self.order,
            self.head,
            event,
            w,
            True,
            self.now[0] + 50,
            self.nonce(),
        )
        self.assertRaises(Rejected, a.attest, *args, anchor=old)
        self.assertNotEqual(old, self.inspect()["anchor"])
        self.assertIsNone(self.current())
        a.attest(*args, anchor=self.inspect()["anchor"])
        self.assertIsNotNone(self.current())

    def test_authorized_first_use_still_cannot_sign_for_a_second_destination(self):
        a = self.app
        child = a.create("lead", "sales", "Derived", self.nonce())["doc"]
        a.configure_release(
            "local-operator",
            child,
            "summary",
            "approval",
            "desk",
            [
                dict(
                    slot="final",
                    source=self.dest,
                    topic="customer",
                    team="approval",
                    upstream=True,
                )
            ],
            dict(sales="trader"),
            self.nonce(),
        )
        scope = a.basis_scope("qa", self.dest, "eta", child, "final")
        event = a.set_field(
            "qa",
            self.order,
            "schedule",
            self.head,
            self.values["schedule"],
            0,
            self.nonce(),
        )["event"]
        args = (
            "qa",
            self.dest,
            "eta",
            self.order,
            self.head,
            event,
            0,
            True,
            self.now[0] + 50,
            self.nonce(),
        )
        self.assertRaises(
            Rejected, a.attest, *args, anchor=self.inspect()["anchor"], onward=scope
        )
        self.assertFalse(a.one("SELECT 1 FROM record_checks"))

    def test_stale_recovery_does_not_restore_a_withdrawn_decision(self):
        from office_storage import backup, restore, release_restore
        from office_authority import Office, Offline

        a = self.app
        d = self.release()
        self.advance(note="irrelevant")
        self.assertIsNotNone(self.current())
        past = self.root.parent / "past"
        current = self.root.parent / "current"
        dest = self.root.parent / "restored"
        earlier = backup(a, past)
        a.attest(
            "qa", self.dest, "eta", self.order, None, None, d, False, None, self.nonce()
        )
        latest = backup(a, current)
        restore(past, dest, earlier)
        self.assertRaises(ValueError, release_restore, dest, current, latest)
        self.assertRaises(ValueError, Office, dest, engine=Offline(), workers=0)
        fresh = self.root.parent / "fresh"
        restore(current, fresh, latest)
        release_restore(fresh, current, latest)
        restored = Office(fresh, engine=Offline(), workers=0, clock=lambda: self.now[0])
        try:
            self.assertIsNone(restored.basis("lead", self.dest)["basis"])
            self.assertEqual(
                restored.inspect_basis("qa", self.dest, "eta")["reason"], "withdrawn"
            )
            self.assertEqual(restored.one("SELECT COUNT(*) FROM record_checks")[0], 2)
        finally:
            restored.stop()

    def test_authority_loss_at_first_byte_withholds_private_comparison(self):
        self.release()
        self.advance(port="Q2")

        def revoke(offset):
            self.server.before_chunk = None
            self.app.membership("local-operator", "qa", "quality", False)

        self.server.before_chunk = revoke
        with self.assertRaises(http.client.IncompleteRead) as error:
            self.call("basis.inspect", dict(doc=self.dest, slot="eta"), "qa")
        self.assertEqual(error.exception.partial, b"")
        self.assertEqual(
            self.call("basis.inspect", dict(doc=self.dest, slot="eta"), "qa")[0], 404
        )

    def test_employee_chooses_scope_only_for_this_approval(self):
        d = self.release()
        self.advance()
        new = self.release(opt=False)
        self.assertNotEqual(new, d)
        self.assertIsNotNone(self.current())
        self.advance(note="again")
        self.assertIsNone(self.current())
        self.assertEqual(self.inspect()["reason"], "new_version")

    def test_unauthorized_metadata_cannot_choose_or_widen_a_policy(self):
        self.app.set_field(
            "qa",
            self.order,
            "schedule",
            self.head,
            self.values["schedule"],
            0,
            self.nonce(),
        )
        user_request = dict(doc=self.dest, slot="eta")
        check = self.inspect()
        for additional in (
            dict(unchanged=True),
            dict(policy=self.record),
            dict(actor="qa"),
            dict(source=self.order),
        ):
            self.assertEqual(
                self.call("basis.inspect", user_request | additional, "qa")[0], 400
            )
        args = dict(
            user_request,
            source=self.order,
            version=self.head,
            event=check["event"],
            expected=0,
            active=True,
            expires=self.now[0] + 40,
            nonce=self.nonce(),
        )
        for bad in (
            {"record": "q" * 64},
            {"record": True},
            {"record": "a" * 63},
            check["anchor"] | {"ignore": ["port"]},
        ):
            self.assertEqual(
                self.call("basis.decide", args | dict(anchor=bad), "qa")[0], 400
            )
        self.assertFalse(self.app.one("SELECT 1 FROM record_checks"))

    def test_real_process_exit_either_side_of_commit_preserves_once(self):
        a = self.app
        self.release()
        key = self.current()
        draft = self.next_draft(self.body(fields=dict(self.values, note="next")))
        nonce = self.nonce()
        child = """
import os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from office_authority import Office,Offline
a=Office(Path(sys.argv[2]),engine=Offline(),workers=0,clock=lambda:1000.0)
def fault(point):
    if point==sys.argv[3]:
        os._exit(71)
a.fault=fault
a.publish("qa",*sys.argv[4:])
"""
        args = (self.order, draft, self.head, nonce)
        for point, count in (("before_commit", 1), ("after_commit", 2)):
            a.stop()
            self.app = None
            proc = subprocess.run(
                [
                    sys.executable,
                    "-ISB",
                    "-c",
                    child,
                    str(Path(__file__).resolve().parent),
                    str(self.root),
                    point,
                    *args,
                ],
                timeout=10,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 71, proc.stderr)
            a = self.app = self.server.app = self.make()
            self.assertEqual(a.one("PRAGMA integrity_check")[0], "ok")
            self.assertEqual(a.one("SELECT count(*) FROM record_checks")[0], count)
            self.assertEqual(
                a.one(
                    "SELECT count(*) FROM receipts WHERE op='publish' AND nonce=?",
                    (nonce,),
                )[0],
                count - 1,
            )
            self.assertEqual(self.current(), key)
            self.assertEqual(
                self.inspect()["state"], "current" if count == 1 else "retained"
            )
        self.assertEqual(a.publish("qa", *args)["version"], self.inspect()["version"])
        self.assertEqual(a.one("SELECT count(*) FROM record_checks")[0], 2)
