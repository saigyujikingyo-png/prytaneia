"""The SDK allows single and group callbacks with no create_time."""

import hashlib
import tempfile
import unittest
from pathlib import Path
import time

from qa_wecom_live import synthetic, policy
from office_wecom_service import Runtime


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        config = policy(qa=True)
        config["destination"] = {
            "start": time.time() - 2,
            "end": time.time() + 120,
            "sha256": hashlib.sha256(b"t" * 20).hexdigest(),
        }
        self.runtime = Runtime(self.root, config, b"Z" * 32, "synthetic")
        self.addCleanup(self.runtime.ledger.close)
        self.host = self.runtime.lane
        self.assertTrue(self.host.log.start())
        self.seen = []

    async def deliver(self, k, **body):
        frame = synthetic(message=str(k), text="帮助", **body)
        if "create_time" not in body:
            del frame["body"]["create_time"]

        async def send(frame):
            self.seen.append(frame["body"]["stream"]["content"])
            return {"headers": frame["headers"], "errcode": 0}

        await self.host.receive(frame, self.host.log.epoch, self.host.namespace, send)

    async def test_no_time_and_digits(self):
        await self.deliver(1)
        await self.deliver(1)
        await self.deliver(2, create_time=str(int(time.time())))
        self.assertEqual(self.host.log.stats().get("accepted"), 2)
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(self.host.metrics["duplicate"], 1)

    async def test_no_weakening(self):
        for i, t in enumerate(
            [
                0,
                False,
                "0",
                None,
                " ",
                int(time.time() - 1000),
                str(int(time.time() + 300)),
            ]
        ):
            await self.deliver(i, create_time=t)
        await self.deliver(25, aibotid="elsewhere")
        await self.deliver(26, **{"from": {}})
        self.assertEqual(self.seen, [])

    async def test_proof_only(self):
        proof = "@Hestia AI\u2005登记销售群 " + "t" * 20
        for chat in ("test-sales", "test-sales", "wrong-destination"):
            f = synthetic(text=proof, chattype="group", chatid=chat)
            del f["body"]["create_time"]
            self.assertIsNone(
                self.host.intake(f, self.host.log.epoch, self.host.namespace)
            )
            self.assertTrue((self.root / "sales.destination").is_file())
            self.assertEqual(
                (self.root / "ambiguous").exists(), chat == "wrong-destination"
            )
        self.assertEqual(self.seen, [])

    async def test_once_authorized_room(self):
        sid = "wr!room_+|0"
        for body in ("登记销售群", "登记销售群 " + "a" * 20, "登记销售群 " + "t" * 21):
            self.runtime.enrol(body, sid, time.time())
        self.assertFalse((self.root / "sales.destination").exists())
        self.assertEqual(self.host.metrics["room_unmatched"], 3)
        self.runtime.enrol("@Hestia AI\u2005" + "t" * 20, sid, time.time())
        self.assertTrue((self.root / "sales.destination").is_file())
        self.runtime.enrol(
            "@Hestia AI\n登记销售群 「" + "t" * 20 + "」", sid, time.time()
        )
        self.assertTrue((self.root / "sales.destination").exists())
        self.runtime.enrol("@Hestia AI\u200b登记销售群 " + "t" * 20, sid, time.time())
        self.assertFalse((self.root / "ambiguous").exists())

    async def test_spoken_proof(self):
        phrase = "领安装包03846315"
        marker = hashlib.sha256(phrase.encode()).hexdigest()
        self.runtime.policy["destination"]["spoken"] = marker

        def deliver(text, chat="test-1"):
            f = synthetic(text=text, chattype="group", chatid=chat)
            del f["body"]["create_time"]
            self.assertIsNone(
                self.host.intake(f, self.host.log.epoch, self.host.namespace)
            )

        out = self.root / "sales.destination"
        for bad in (
            "0" + phrase,
            phrase + "9",
            "不" + phrase,
            "领安装包",
            phrase[:-1],
            "销 售 群",
        ):
            deliver(bad)
            self.assertFalse(out.exists())
        self.assertTrue((self.root / "pending.room").exists())
        for sample in (
            phrase,
            "@Hestia AI\u2005 领安装包０３８\u200b４６３１５。",
            "「" + phrase + "」",
        ):
            deliver(sample)
            self.assertTrue(out.exists())
            self.assertIn(marker, out.read_text())
            self.assertNotIn(phrase, out.read_text())
            self.assertFalse((self.root / "ambiguous").exists())
            out.unlink()
        deliver(phrase)
        deliver(phrase, "test-2")
        self.assertTrue((self.root / "ambiguous").exists())
        self.assertEqual(self.seen, [])
