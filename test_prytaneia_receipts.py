"""Ordinary (unmanaged) synthetic notices and independent local receipts."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from unittest.mock import patch

from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from test_prytaneia_sessions import HttpFixture


class NoticeReceipts(HttpFixture):
    def make(self):
        return Office(self.root, Offline(), workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.version = self.publish(b"synthetic order")
        self.right("p:p1", "read", "download", "publish", "edit")
        self.server.sink = self.sink = LocalFixtureSink(Path(self.tmp.name) / "sink")

    def post(self, op, expected=200, user="p1", **body):
        status, result = self.call(op, body, user)
        self.assertEqual(status, expected, (op, result))
        return result

    def approved(self, body="复核交期", purpose="order", seconds=60):
        p = self.post(
            "propose",
            nonce=self.nonce(),
            doc=self.d,
            v=self.version,
            dest="fixture:inbox",
            purpose=purpose,
            body=body,
            expiry=self.now[0] + seconds,
        )
        request = dict(i=p["proposal"], digest=p["digest"])
        self.post("approve", nonce=self.nonce(), **request)
        return request

    def lost_reply(self, request):
        def lose_ack(step):
            if step == "effect_before_ack":
                raise TimeoutError("synthetic loss after the local write")

        with patch.object(self.app, "fault", lose_ack):
            self.post("deliver", 503, **request)
        self.assertEqual(self.post("preview", i=request["i"])["state"], "unknown")
        self.assertTrue(self.sink.lookup(request["i"]))

    def test_new_approval_and_expiry_do_not_duplicate_an_uncertain_notice(self):
        first = self.approved(seconds=1)
        second = self.approved(seconds=120)
        self.assertNotEqual(first["digest"], second["digest"])
        self.lost_reply(first)
        self.app.stop()
        self.app = self.server.app = self.make()
        self.now[0] += 2
        self.post("deliver", 409, **first)
        self.post("deliver", 409, **second)
        with patch.object(self.sink, "lookup", side_effect=AssertionError):
            self.post("preview", 409, i=first["i"])
            self.post("reconcile", 409, i=first["i"])
            self.post("deliver", 409, **second)
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_inflight_reservation_is_atomic_across_proposals(self):
        first, second = self.approved(), self.approved()
        self.assertNotEqual(first["i"], second["i"])
        start, release = threading.Event(), threading.Event()
        original = self.sink.submit

        def wait(i, data):
            start.set()
            if not release.wait(3):
                raise TimeoutError()
            return original(i, data)

        with ThreadPoolExecutor(1) as pool, patch.object(self.sink, "submit", wait):
            job = pool.submit(self.post, "deliver", **first)
            try:
                self.assertTrue(start.wait(2))
                self.post("deliver", 409, **second)
            finally:
                release.set()
            ack = job.result(4)
        self.assertEqual(self.post("deliver", **first), ack)
        self.post("deliver", 409, **second)
        self.assertIsNone(self.sink.lookup(second["i"]))

    def test_proven_stop_before_submit_leaves_room_for_a_new_approval(self):
        first = self.approved(seconds=1)

        def after_reservation(point):
            if point == "after_commit":
                self.now[0] = 1002

        with (
            patch.object(self.app, "fault", after_reservation),
            patch.object(self.sink, "submit", side_effect=AssertionError) as submit,
        ):
            self.post("deliver", 409, **first)
            submit.assert_not_called()
        self.assertEqual(
            self.app.one("SELECT state FROM proposals WHERE id=?", (first["i"],))[0],
            "not_submitted",
        )
        self.post("deliver", **self.approved())
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_restart_with_no_receipt_blocks_a_second_approval(self):
        first = self.approved()
        second = self.approved(seconds=120)
        with patch.object(self.sink, "submit", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.app.deliver("p1", first["i"], first["digest"], self.sink)
        self.assertEqual(self.post("preview", i=first["i"])["state"], "inflight")
        self.app.stop()
        self.app = self.server.app = self.make()
        self.assertEqual(self.post("preview", i=first["i"])["state"], "unknown")
        self.post("reconcile", 409, i=first["i"])
        self.post("deliver", 409, **second)
        self.assertFalse(list(self.sink.root.iterdir()))

    def test_different_body_purpose_or_formal_version_can_proceed(self):
        original = self.approved()
        self.lost_reply(original)
        self.post("deliver", **self.approved(body="核对新包装"))
        self.post("deliver", **self.approved(purpose="shipment"))
        self.version = self.publish(b"new order", self.version)
        self.post("deliver", **self.approved())
        self.assertEqual(len(list(self.sink.root.iterdir())), 4)

    def test_only_live_caller_can_check_an_outstanding_ordinary_receipt(self):
        first = self.approved()
        i = first["i"]
        with patch.object(self.sink, "lookup", side_effect=AssertionError):
            self.post("reconcile", 409, i=i)
        self.lost_reply(first)
        with patch.object(self.sink, "lookup", side_effect=AssertionError):
            self.post("reconcile", 404, user="p0", i=i)
            for action in ("read", "download", "edit", "publish"):
                self.right("p:p1", action, active=False)
                self.post("reconcile", 404, i=i)
                self.right("p:p1", action)
        self.assertEqual(self.post("reconcile", i=i)["receipt"], self.sink.lookup(i))
        self.post("reconcile", 409, i=i)
        self.post("deliver", 409, **self.approved(seconds=400))

    def test_new_head_still_requires_managed_terms_for_historical_lookup(self):
        first = self.approved()
        self.lost_reply(first)
        self.right("p:p1", "history")
        self.version = self.publish(b"changed", self.version)
        with patch.object(self.sink, "lookup", side_effect=AssertionError):
            self.post("preview", 409, i=first["i"])
            self.post("deliver", 409, **first)
            self.post("reconcile", 409, i=first["i"])

    def test_missing_or_mismatched_receipt_never_clears_a_lost_ack(self):
        first = self.approved()
        i = first["i"]
        self.lost_reply(first)
        for value in (None, "f" * 64):
            with patch.object(self.sink, "lookup", return_value=value) as observed:
                self.post("reconcile", 409, i=i)
                observed.assert_called_once_with(i)
            self.post("deliver", 409, **self.approved())
        self.assertEqual(self.post("reconcile", i=i)["receipt"], self.sink.lookup(i))

    def test_lookup_that_crosses_the_expiry_cannot_settle(self):
        first = self.approved(seconds=1)
        self.lost_reply(first)
        i = first["i"]
        receipt = self.sink.lookup(i)

        def expire(proposal):
            self.now[0] += 1
            return receipt

        with patch.object(self.sink, "lookup", expire):
            self.post("reconcile", 409, i=i)
        self.assertEqual(
            self.app.one("SELECT state FROM proposals WHERE id=?", (i,))[0], "unknown"
        )
        self.post("deliver", 409, **self.approved())

    def test_lost_authority_during_lookup_leaves_the_original_unknown(self):
        first = self.approved()
        self.lost_reply(first)
        i = first["i"]
        original = self.sink.lookup

        def revoke(proposal):
            result = original(proposal)
            self.right("p:p1", "publish", active=False)
            return result

        with patch.object(self.sink, "lookup", revoke):
            self.post("reconcile", 404, i=i)
        self.right("p:p1", "publish")
        self.post("deliver", 409, **self.approved())
        self.assertEqual(self.post("reconcile", i=i)["receipt"], original(i))
