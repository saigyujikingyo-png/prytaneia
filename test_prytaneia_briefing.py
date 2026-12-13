"""Shift handover uses live rights, bounded wakeups and an untrusted optional ranking."""

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from central import Rejected
from office_briefing import ranking_input
from test_prytaneia_coordination import CoordinationFixture
from test_prytaneia_derivation import DerivedFixture


class BriefingTests(CoordinationFixture):
    def checkpoint(self, who):
        previous = self.app.briefing(who)
        self.app.mark_briefing(who, previous["revision"], self.nonce())
        return previous

    def test_exact_personal_checkpoint_is_neither_authorization_nor_completion(self):
        a = self.app
        first = a.briefing("lead")
        self.assertEqual(first["items"][0]["change"], "new")
        req = dict(revision=first["revision"], nonce=self.nonce())
        self.assertEqual(self.call("briefing.mark", req, "editor")[0], 409)
        status, receipt = self.call("briefing.mark", req, "lead")
        self.assertEqual((status, receipt), (200, {"marked": req["revision"]}))
        saved = a.briefing("lead")
        self.assertEqual(saved["items"][0]["change"], "ongoing")
        self.assertEqual(saved["items"][0]["action"], "await_inputs")
        self.assertIsNone(a.basis("lead", self.dest)["basis"])
        self.allow()
        self.assertEqual(self.call("briefing.mark", req, "lead"), (200, receipt))
        self.assertEqual(
            self.call("briefing.mark", req | dict(nonce=self.nonce()), "lead")[0], 409
        )
        self.assertEqual(
            self.call("briefing.mark", req | dict(revision=saved["revision"]), "lead")[
                0
            ],
            409,
        )
        self.assertEqual(a.briefing("lead")["items"][0]["change"], "changed")
        self.assertEqual(a.briefing("editor")["items"][0]["change"], "new")
        self.assertEqual(a.one("SELECT count(*) FROM shift_marks")[0], 1)
        self.assertFalse(a.one("SELECT 1 FROM proposals"))

    def test_same_action_changed_input_cannot_be_silently_acknowledged(self):
        a = self.app
        self.ready()
        self.assertEqual(self.checkpoint("lead")["items"][0]["action"], "prepare")
        prev = a.briefing("lead")
        self.allow(expected=self.grants["product"])
        now = a.briefing("lead")
        self.assertEqual(now["items"][0]["action"], "prepare")
        self.assertEqual(now["items"][0]["change"], "changed")
        self.assertRaises(
            Rejected, a.mark_briefing, "lead", prev["revision"], self.nonce()
        )

    def test_personal_log_uses_two_real_boundaries_and_rechecks_visibility(self):
        a = self.app
        self.draft()
        self.assertEqual(a.briefing("editor")["current"]["recent"], [])
        a.rule("lead", self.dest, "p:editor", "discover", True, None, self.nonce())
        self.checkpoint("editor")
        self.draft()
        self.draft()
        self.assertEqual(
            self.checkpoint("editor")["current"]["recent"],
            [dict(doc=self.dest, kind="draft", count=2)],
        )
        view = a.briefing("editor")
        self.assertEqual(view["current"]["recent"], [])
        self.assertEqual(view["previous"]["recent"][0]["count"], 2)
        self.assertNotIn("draft", json.dumps(a.briefing("lead")["current"]))
        a.rule("lead", self.dest, "p:editor", "read", False, None, self.nonce())
        renewed = a.briefing("editor")
        self.assertEqual(renewed["previous"]["recent"], [])
        self.assertEqual(renewed["items"], [])
        self.assertNotIn(self.dest, json.dumps(renewed))

    def test_steward_log_uses_own_source_and_mark_stores_only_digests(self):
        a = self.app
        self.checkpoint("qa")
        self.allow()
        self.checkpoint("qa")
        log = a.briefing("qa")["previous"]["recent"]
        self.assertEqual(
            log, [dict(doc=self.sources["product"], kind="release.allow", count=1)]
        )
        memo = a.one("SELECT fingerprints FROM shift_marks WHERE actor='qa'")[0]
        self.assertEqual(len(json.loads(memo)), 1)
        for x in (
            self.dest,
            self.sources["schedule"],
            "schedule",
            "2032-02-18",
            "factory",
        ):
            self.assertNotIn(x, memo)
        self.assertTrue(
            all(len(key) == len(value) == 64 for key, value in json.loads(memo).items())
        )

    def test_ranking_only_reorders_ties_and_cannot_drop_or_inject_work(self):
        a = self.app
        base = a.briefing("qa")
        public = ranking_input(base)
        self.assertEqual(len(public["items"]), 2)
        for x in (self.dest, "schedule", "product", "trader", "offer", "2032-02-18"):
            self.assertNotIn(x, json.dumps(public))
        order = [i["ref"] for i in reversed(public["items"])]
        advice = dict(revision=public["revision"], order=order)
        tick = a.checkpoint()
        with patch.object(a.engine, "generate") as run:
            status, view = self.call("briefing", dict(advice=advice), "qa")
            self.assertEqual(status, 200)
            self.assertEqual(view, dict(base, items=list(reversed(base["items"]))))
            run.assert_not_called()
        self.assertEqual(a.checkpoint(), tick)
        for bad in [
            dict(order=order[:1]),
            dict(order=[order[0]] * 2),
            dict(order=order + ["fake"]),
            dict(order=[order[0], {}]),
            dict(order=""),
            dict(command="dispatch"),
            dict(identity="lead"),
            dict(revision=True),
            dict(order=["0" * 64, order[1]]),
        ]:
            self.assertEqual(
                self.call("briefing", dict(advice=advice | bad), "qa")[0], 400
            )
        self.assertEqual(self.call("briefing", dict(advice=advice), "lead")[0], 409)
        self.allow()
        self.assertEqual(self.call("briefing", dict(advice=advice), "qa")[0], 409)
        self.assertFalse(a.one("SELECT 1 FROM proposals"))

    def test_empty_and_hidden_activity_is_silent(self):
        a = self.app
        first = a.briefing("outsider")
        self.publish_offer(self.ready())
        self.correct()
        self.assertEqual(first, a.briefing("outsider"))
        self.assertEqual(self.call("briefing", dict(actor="lead"), "outsider")[0], 400)
        self.assertEqual(self.call("handover", dict(_snapshot=True), "editor")[0], 400)

    def test_partial_page_never_marks_the_unseen_rest(self):
        with patch("office_briefing.ACTION_LIMIT", 1):
            status, reply = self.call("briefing", {}, "qa")
            self.assertEqual(status, 409)
            self.assertIn("paginated", reply["error"])
            self.assertEqual(
                self.call(
                    "briefing.mark", dict(revision="a" * 64, nonce=self.nonce()), "qa"
                )[0],
                409,
            )
        self.assertIsNone(self.app.one("SELECT 1 FROM shift_marks"))

    def test_late_boundary_rolls_back_record_and_receipt(self):
        a = self.app
        self.ready()
        revision = a.briefing("editor")["revision"]

        def after_snapshot(phase):
            if phase == "before_commit":
                self.now[0] = 1300

        nonce = self.nonce()
        with patch.object(a, "fault", after_snapshot), self.assertRaises(Rejected):
            a.mark_briefing("editor", revision, nonce)
        self.assertIsNone(a.one("SELECT 1 FROM shift_marks"))
        self.assertIsNone(a.one("SELECT 1 FROM receipts WHERE nonce=?", (nonce,)))

    def test_expiration_wakes_even_without_a_writer(self):
        a = self.app
        self.ready()
        when = time.monotonic()
        with patch.object(a, "now", lambda: 1299.9 + time.monotonic() - when):
            prev = a.briefing("lead")
            self.assertEqual(prev["items"][0]["action"], "prepare")
            status, reply = self.call(
                "briefing", dict(since=prev["revision"], wait_ms=2200), "lead"
            )
        self.assertEqual(status, 200)
        self.assertEqual(reply["items"][0]["action"], "await_inputs")
        self.assertLess(time.monotonic() - when, 1.8)
        self.assertEqual(a._waiting, set())

    def test_invalid_wait_requests_and_timeout(self):
        tip = self.app.briefing("lead")["revision"]
        for params in [
            dict(wait_ms=3001, since=tip),
            dict(wait_ms=1),
            dict(wait_ms=False),
            dict(since=True),
            dict(since=tip, wait_ms=1, advice={}),
            dict(wait_ms=-1, since=tip),
        ]:
            self.assertEqual(self.call("briefing", params, "lead")[0], 400)
        status, view = self.call("briefing", dict(since=tip, wait_ms=10), "lead")
        self.assertEqual((status, view["revision"]), (200, tip))

    def test_wait_ignores_unrelated_commit_then_receives_the_right_change(self):
        a = self.app
        since = a.briefing("lead")["revision"]
        first, again = threading.Event(), threading.Event()
        original = a.cv.wait

        def observe(timeout):
            (again if first.is_set() else first).set()
            return original(timeout)

        req = dict(since=since, wait_ms=2300)
        with patch.object(a.cv, "wait", observe), ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.call, "briefing", req, "lead")
            self.assertTrue(first.wait(1))
            self.assertEqual(self.call("briefing", req, "lead")[0], 429)
            a.create("p0", "one", "secret", self.nonce())
            self.assertTrue(again.wait(1))
            self.assertFalse(result.done())
            self.allow()
            status, view = result.result(2)
        self.assertEqual(status, 200)
        self.assertEqual(view["items"][0]["affected"], ["schedule"])
        self.assertNotIn("secret", json.dumps(view))
        self.assertFalse(a._waiting)

    def test_wait_on_a_rotated_session_stops_and_frees_capacity(self):
        a = self.app
        since = a.briefing("lead")["revision"]
        started = threading.Event()
        old = a.cv.wait

        def observe(timeout):
            started.set()
            return old(timeout)

        with patch.object(a.cv, "wait", observe), ThreadPoolExecutor(1) as pool:
            waiter = pool.submit(
                self.call, "briefing", dict(since=since, wait_ms=2500), "lead"
            )
            self.assertTrue(started.wait(1))
            a.rotate_token("lead")
            self.assertEqual(waiter.result(1)[0], 401)
        self.assertFalse(a._waiting)

    def test_no_response_body_when_access_lost_after_view_selection(self):
        a = self.app

        def revoke(position):
            a.rule("lead", self.dest, "p:editor", "read", False, None, self.nonce())

        self.server.before_chunk = revoke
        with self.assertRaises(http.client.IncompleteRead) as failure:
            self.call("briefing", {}, "editor")
        self.assertEqual(failure.exception.partial, b"")


class EscalationTests(DerivedFixture):
    def test_no_adviser_can_demote_receipt_or_corrective_action(self):
        a = self.app
        p, d = self.child()
        self.target()

        def uncertain(phase):
            if phase == "effect_before_ack":
                raise OSError("Synthetic interrupted settlement")

        with patch.object(a, "fault", uncertain), self.assertRaises(Rejected):
            a.deliver("shipper", p, d, self.sink)
        self.correct()
        for expected in ("check_receipt", "correct_delivery"):
            base = a.briefing("shipper")
            self.assertEqual(base["items"][0]["action"], expected)
            self.assertEqual(len(base["items"]), 2)
            advice = dict(
                revision=base["revision"],
                order=[x["ref"] for x in reversed(base["items"])],
            )
            self.assertRaises(Rejected, a.briefing, "shipper", advice=advice)
            if expected == "check_receipt":
                a.reconcile_effect("shipper", p, self.sink)
        self.assertEqual(a.one("SELECT count(*) FROM proposals")[0], 1)
