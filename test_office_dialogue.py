"""Only local, fabricated direct messages. No credentials or network."""
import asyncio
import itertools
from pathlib import Path
import tempfile
import time
import unittest

from office_business_scope import CANCELLED
from office_wecom_intake import Answer, HELP, Host, Ledger, READ_ONLY
from qa_wecom_live import synthetic


class Authorized:
    scoped = True

    def __init__(self):
        self.calls = []
        self.revision = 1

    def preference(self, sid):
        return str(self.revision)

    async def __call__(self, sid, *action):
        self.calls.append((sid, *action))
        return Answer("Synthetic role-checked result")


class Dialogue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.seq = itertools.count()
        self.out = []
        self.now = 100
        ledger = Ledger(path / "local")
        self.addCleanup(ledger.close)
        self.book = path / "local"
        self.reader = Authorized()
        self.host = Host(ledger, b"Y"*32, "lab", "synthetic", members=True,
                         help_enabled=True, readonly=self.reader, tick=lambda: self.now)
        self.assertTrue(ledger.start())

    async def say(self, text, who="fixture", ack="ok", msg=None, **kwargs):
        f = synthetic(who, msg or str(next(self.seq)), text, **kwargs)
        async def send(packet):
            self.out.append(packet["body"]["stream"]["content"])
            if ack == "drop":
                raise OSError()
            if ack == "later":
                await self.say("帮助")
            return {"headers": packet["headers"], "errcode": 0}
        length = len(self.out)
        await self.host.receive(f, self.host.log.epoch, self.host.namespace, send)
        return self.out[length] if length < len(self.out) else None

    async def test_answer_only_after_receipt_one_time_personal_and_no_history(self):
        self.assertIn("哪种产品", await self.say("查一下两边库存", msg="one"))
        self.assertIsNone(await self.say("查一下两边库存", msg="one"))
        await self.say("SYN-42", "neighbor")
        await self.say("SYN-42", chattype="group", chatid="synthetic")
        self.assertFalse(self.reader.calls)
        await self.say("SYN-42")
        await self.say("SYN-42")
        self.assertEqual(self.reader.calls, [(self.host.subject("fixture"), "stock", "SYN-42", "BOTH")])
        self.assertNotIn("SYN-42", repr(self.host.dialogue.rows))
        self.assertNotIn(b"SYN-42", self.book.read_bytes())

    async def test_cancel_change_topic_expire_and_switch_ledger(self):
        await self.say("查库存")
        self.assertEqual(await self.say("取消"), CANCELLED)
        await self.say("SYN-42")
        await self.say("单据状态")
        self.now += 181
        await self.say("SYN-42")
        await self.say("查两边库存")
        self.assertEqual(await self.say("帮助"), HELP)
        await self.say("SYN-42")
        self.assertFalse(self.reader.calls)
        await self.say("库存")
        self.assertIn("乙公司", await self.say("乙公司"))
        await self.say("SYN-42")
        self.assertEqual(self.reader.calls[-1][1:], ("stock", "SYN-42", "JB"))
        await self.say("单据状态")
        await self.say("PRK-PO-204901-001")
        self.assertEqual(self.reader.calls[-1][1:], ("status", "PRK-PO-204901-001", "PRK"))

    async def test_late_ack_lost_reply_and_an_earlier_turn_do_not_arm(self):
        await self.say("查库存", ack="later")
        await self.say("SYN-42")
        await self.say("查库存", ack="drop")
        await self.say("SYN-42")
        await self.say("查库存")
        await self.say("SYN-42", create_time=int(time.time())-5)
        self.assertFalse(self.reader.calls)

    async def test_no_implicit_transfer_across_reconnect_relink_or_reassignment(self):
        await self.say("查库存")
        self.reader.revision += 1
        await self.say("SYN-42")
        await self.say("查库存")
        self.host.directory[self.host.subject("fixture")] = ("different-person",)
        await self.say("SYN-42")
        await self.say("查库存")
        self.assertTrue(self.host.log.renew() and self.host.log.start())
        await self.say("SYN-42")
        self.assertFalse(self.reader.calls)

    async def test_write_and_bad_inputs_are_not_slot_answers(self):
        await self.say("查库存")
        self.assertEqual(await self.say("帮我作废"), READ_ONLY)
        await self.say("查库存")
        await self.say("密码")
        await self.say("查库存")
        await self.say("帮我提交单据")
        await self.say("查库存")
        await self.say("审批")
        self.assertFalse(self.reader.calls)
