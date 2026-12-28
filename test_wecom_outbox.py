"""Real host, synthetic directory and in-memory handoff. No external services."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from central import Rejected
from office_reminders import CentralReminders, WINDOW
from office_wecom_outbox import ACK_SECONDS, BACKOFF, LIMIT_CODE, OfflineOutbox
from qa_wecom_inbox import BOT
from qa_wecom_outbox import Probe, _cases, host, response, run_case
from test_office_memory import put
from test_office_reminders import Outbox as Rehearsal
from test_office_workflow import day, publish


class PilotScenarios(unittest.TestCase):
    def test_central_and_recovery(self):
        for name in _cases():
            with self.subTest(name=name):
                self.assertTrue(run_case(name)["passed"])


class Outbox(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))
        self.probe = Probe()

    def start(self, routes=("qa",), name="db"):
        self.c, self.directory, self.out = self.enterContext(
            host(self.path / name, self.probe.clock, routes=routes)
        )
        publish(self.c)
        self.prior = publish(self.c, "仓库")
        self.owner = self.out.enable()
        return self.out.scan()

    def test_two_reversed_acks_and_repeat(self):
        first, second = self.start(("qa", "clerk"))
        left, right = self.out.take(self.owner), self.out.take(self.owner)
        self.assertNotEqual(left["headers"], right["headers"])
        self.assertNotEqual(left["body"]["chatid"], right["body"]["chatid"])
        self.assertEqual(self.out.ack(self.owner, response(right)).ticket, second)
        self.assertEqual(self.out.unsettled(), (first,))
        self.assertIsNone(self.out.ack(self.owner, response(right, LIMIT_CODE)))
        self.assertEqual(self.out.ack(self.owner, response(left)).ticket, first)
        for ticket in first, second:
            self.assertEqual(self.out.status(ticket).result, "accepted")
        self.assertFalse(self.out.unsettled())

    def test_wrong_ack_does_not_consume_reservation_and_late_ack_cannot_win(self):
        (ticket,) = self.start()
        frame = self.out.take(self.owner)
        for value in (
            None,
            response(frame, False),
            response(frame, "0"),
            dict(response(frame), headers=dict(req_id="other")),
            dict(response(frame), headers=dict(frame["headers"], extra=True)),
            dict(response(frame), cmd="aibot_msg_callback"),
        ):
            self.assertIsNone(self.out.ack(self.owner, value))
        self.probe.now += ACK_SECONDS
        self.assertEqual(self.out.ack(self.owner, response(frame)).result, "unknown")
        self.assertIsNone(self.out.ack(self.owner, response(frame)))
        self.assertEqual(self.out.unsettled(), (ticket,))
        self.probe.now += WINDOW
        self.assertFalse(self.out.scan())

    def test_stop_distinguishes_queued_and_already_handed_off(self):
        posted, queued = self.start(("qa", "clerk"))
        frame = self.out.take(self.owner)
        self.out.stop()
        self.assertEqual(self.out.status(posted).result, "unknown")
        self.assertEqual(self.out.status(queued).result, "withheld")
        self.assertEqual(self.out.unsettled(), (posted,))
        self.assertIsNone(self.out.take(self.owner))
        owner = self.out.enable()
        (new,) = self.out.scan()
        self.assertNotEqual(new, queued)
        self.assertIsNone(self.out.take(self.owner))
        fresh = self.out.take(owner)
        self.assertNotEqual(frame["body"]["chatid"], fresh["body"]["chatid"])
        self.assertIsNone(self.out.ack(self.owner, response(fresh)))
        self.assertIsNone(self.out.ack(owner, response(frame)))
        self.assertEqual(self.out.ack(owner, response(fresh)).ticket, new)
        self.assertEqual(self.out.unsettled(), (posted,))

    def test_backoff_with_queued_work_and_permanent_refusal_hold(self):
        first, second = self.start(("qa", "clerk"))
        frame = self.out.take(self.owner)
        self.out.ack(self.owner, response(frame, LIMIT_CODE))
        self.assertEqual(self.out.rejection(first), "limit")
        self.assertIsNone(self.out.take(self.owner))
        self.assertEqual(self.out.status(second).result, "withheld")
        self.probe.now += BACKOFF - 1
        self.assertFalse(self.out.scan())
        self.probe.now += 1
        (new,) = self.out.scan()
        next_frame = self.out.take(self.owner)
        self.assertNotEqual(frame["body"]["chatid"], next_frame["body"]["chatid"])
        self.out.ack(self.owner, response(next_frame, 40001))
        self.assertEqual(self.out.rejection(new), "refused")
        self.probe.now += WINDOW + 1
        publish(self.c, "仓库", self.prior, date=day(6))
        self.assertFalse(self.out.scan())
        self.assertEqual(set(self.out.unsettled()), {first, new})

    def test_queue_delay_cannot_spend_the_next_cooldown(self):
        self.start()
        self.probe.now += WINDOW - 1
        self.out.ack(self.owner, response(self.out.take(self.owner)))
        put(self.c)
        put(self.c, "仓库")
        self.probe.now += 2
        self.assertFalse(self.out.scan())
        self.probe.now += WINDOW - 2
        self.assertEqual(len(self.out.scan()), 1)

    def test_queued_basis_replaced_or_incomplete_and_chat_expired(self):
        for mode in ("revision", "truncated", "expired", "revoked"):
            with self.subTest(mode=mode):
                (ticket,) = self.start(name=mode)
                if mode == "revision":
                    publish(self.c, "仓库", self.prior, date=day(3))
                elif mode == "revoked":
                    self.directory.chats.clear()
                elif mode == "expired":
                    self.probe.now += 3601
                with patch(
                    "office_workflow.BOARD_BYTES", 1 if mode == "truncated" else 480000
                ):
                    self.assertIsNone(self.out.take(self.owner))
                self.assertEqual(self.out.status(ticket).result, "withheld")

    def test_late_ack_after_route_revocation_is_not_applied(self):
        (ticket,) = self.start()
        frame = self.out.take(self.owner)
        self.directory.chats.clear()
        self.out.ack(self.owner, response(frame))
        self.assertEqual(self.out.status(ticket).result, "unknown")

    def test_scope_and_single_pump_thread_and_loop(self):
        (ticket,) = self.start()
        a = self.out.app
        other = OfflineOutbox(a, self.directory, bot=BOT, tenant=self.directory.tenant)
        with self.assertRaises(Rejected):
            other.enable()
        token = a._session_check.set(lambda *_: None)
        try:
            for call, args in (
                (self.out.scan, ()),
                (self.out.take, (self.owner,)),
                (self.out.unsettled, ()),
                (self.out.status, (ticket,)),
                (self.out.stop, ()),
            ):
                with self.assertRaises(Rejected):
                    call(*args)
        finally:
            a._session_check.reset(token)
        with ThreadPoolExecutor(1) as pool:
            self.assertIsNone(pool.submit(self.out.take, self.owner).result(timeout=5))

        async def other_loop():
            self.assertIsNone(self.out.take(self.owner))

        asyncio.run(other_loop())
        self.assertIsNotNone(self.out.take(self.owner))

    def test_failed_settlement_never_creates_second_effect(self):
        for fault, observed in (
            ("before_commit", "unknown"),
            ("after_commit", "accepted"),
        ):
            with self.subTest(fault=fault):
                (ticket,) = self.start(name=fault)
                frame = self.out.take(self.owner)

                def interrupt(edge):
                    if fault == edge:
                        raise OSError("Simulated settlement fault")

                a = self.out.app
                with (
                    a.cv,
                    patch.object(a, "fault", interrupt),
                    self.assertRaises(OSError),
                ):
                    self.out.ack(self.owner, response(frame))
                self.assertEqual(self.out.status(ticket).result, observed)
                self.assertIsNone(self.out.ack(self.owner, response(frame)))
                self.probe.now += WINDOW + 1
                self.assertFalse(self.out.scan())

    def test_same_request_cannot_be_reused_after_lost_settlement(self):
        first, second = self.start(("qa", "clerk"))

        def interrupt(edge):
            if edge == "before_commit":
                raise OSError("Simulated local storage failure")

        a = self.out.app
        with patch("office_wecom_outbox.secrets.token_hex", return_value="abcdef00"):
            frame = self.out.take(self.owner)
            with a.cv, patch.object(a, "fault", interrupt), self.assertRaises(OSError):
                self.out.ack(self.owner, response(frame))
            self.assertIsNone(self.out.take(self.owner))
            self.assertIsNone(self.out.ack(self.owner, response(frame)))
        self.assertEqual(self.out.status(first).result, "unknown")
        self.assertEqual(self.out.status(second).result, "withheld")
        self.assertEqual(self.out.unsettled(), (first,))

    def test_original_rehearsal_offer_uses_same_single_settlement(self):
        for mode in ("accepted", "withheld", "unknown"):
            with (
                self.subTest(mode=mode),
                host(self.path / mode, self.probe.clock) as (c, directory, out),
            ):
                publish(c)
                publish(c, "仓库")
                transport = Rehearsal()
                if mode == "withheld":
                    transport.before = directory.chats.clear
                if mode == "unknown":
                    transport.after = lambda _reply: None
                original = CentralReminders(out.app, directory, transport)
                (receipt,) = asyncio.run(original.sweep())
                self.assertEqual(receipt.result, mode)
                self.assertEqual(receipt, out.status(receipt.ticket))
                self.assertEqual(len(transport.frames), int(mode != "withheld"))
                self.assertFalse(asyncio.run(original.sweep()))

    def test_large_roster_does_not_grant_all_staff(self):
        routes = ("qa", "clerk", "planner", "editor", "buyer")
        with host(self.path / "crowded", self.probe.clock, routes=routes) as (
            _,
            _,
            out,
        ):
            with self.assertRaises(Rejected):
                out.enable()
            self.assertFalse(out.scan())


if __name__ == "__main__":
    unittest.main()
