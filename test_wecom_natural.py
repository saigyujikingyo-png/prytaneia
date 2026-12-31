"""Synthetic private callbacks, controlled replies and passive ACKs only."""
import asyncio
import itertools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import office_wecom_intake as intake
from office_wecom_natural import DIALOGUE, NaturalReply, PAUSED, SCREENED
from office_wecom_service import Runtime
from qa_wecom_live import policy, synthetic


class Controlled:
    def __init__(self):
        self.events = []
        self.body = "可先试试把纸片对折。"
        self.state = "answer"
        self.fresh = True

    async def turn(self, **request):
        self.events.append(("turn", request))
        self.request = request

        async def verify():
            self.events.append(("verify", request["request"]))
            return self.fresh

        async def delivered():
            self.events.append(("delivered", request["request"]))
            return True

        return NaturalReply(self.body, self.state, verify, delivered)


class WeComNatural(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.local = Controlled()
        self.log = intake.Ledger(":memory:")
        self.addCleanup(self.log.close)
        self.host = intake.Host(self.log, b"L" * 32, "test", "synthetic", members=True,
                                help_enabled=True, natural=self.local)
        self.assertTrue(self.log.start())
        self.sent = []
        self.ids = []
        self.seq = itertools.count()

    async def say(self, text, *, ack="ok", message=None, who="sample", **fields):
        frame = synthetic(who, message or str(next(self.seq)), text, **fields)

        async def send(reply):
            self.sent.append(reply["body"]["stream"]["content"])
            self.ids.append(reply["body"]["stream"]["id"])
            self.assertEqual(reply["headers"], frame["headers"])
            if ack == "lost":
                raise ConnectionError
            headers = reply["headers"] if ack != "mismatch" else {"req_id": "other"}
            return {"headers": headers, "errcode": 7 if ack == "reject" else 0}

        return await self.host.receive(frame, self.log.epoch, "test", send)

    @property
    def steps(self):
        return [kind for kind, _ in self.local.events]

    async def test_unmodified_text_and_no_legacy_prefilter(self):
        with (patch.object(intake, "handbook", side_effect=AssertionError),
              patch.object(intake, "parse", side_effect=AssertionError),
              patch.object(intake, "lookup", side_effect=AssertionError)):
            for message in ("嗨", "  Ｆｏｏ，改写得俏皮些！ ", "请把“确认删除”译成西班牙语",
                            "帮我写关于发票的说明", "仓库里有些什么？", "第二段改成过去时"):
                self.assertEqual(await self.say(message), "accepted")
                self.assertEqual(self.local.request["text"], message)
                self.assertEqual(self.local.request["channel"], "wecom")
                self.assertEqual(self.steps[-3:], ["turn", "verify", "delivered"])
                self.assertEqual(self.sent[-1], self.local.body)
                self.assertFalse(self.local.request["current"]())
                for k in ("request", "subject", "tenant"):
                    self.assertRegex(self.local.request[k], r"^[a-f0-9]{64}$")

    async def test_commands_do_not_enter_planner(self):
        calls = []
        async def reader(subject, *command):
            calls.append(command)
            return intake.Answer("原入口")

        self.host.readonly = reader
        for message in ("帮助", "/帮助", "/今日", "绑定", "/绑定 " + "z"*22,
                        "/解绑", "/库存 DEMO", "/取消"):
            self.assertEqual(await self.say(message), "accepted")
        self.assertEqual(calls, [("bind", "z"*22), ("revoke", ""), ("stock", "DEMO")])
        self.assertFalse(self.steps)

    async def test_unsupported_sources_replay_revocation_and_sensitive_inputs(self):
        for meta in ({"chattype": "group", "chatid": "room"}, {"msgtype": "file"},
                     {"quote": {}}, {"aibotid": "else"}, {"from": {"userid": "u", "agent": True}},
                     {"from": {"userid": "synthetic"}}, {"attachment": {}}):
            self.assertIsNone(await self.say("普通问题", **meta))
        self.assertIsNone(await self.say("https://unit.invalid/path"))
        for text in ("密 码 片段", "验证码", "a" * 641):
            self.assertEqual(await self.say(text), "accepted")
            self.assertEqual(self.sent[-1], SCREENED)
        self.assertFalse(self.steps)
        self.assertEqual(await self.say("照旧", message="repeat"), "accepted")
        self.assertIsNone(await self.say("照旧", message="repeat"))
        self.host.directory[self.host.subject("sample")] = ()
        self.assertIsNone(await self.say("换一个"))
        self.assertEqual(self.steps, ["turn", "verify", "delivered"])

    async def test_no_business_result_without_capability_or_fake_states(self):
        for state in ("read", "done", "approved", "preview", "unknown", "send"):
            self.local.state = state
            self.assertEqual(await self.say("问问当前情况"), "accepted")
            self.assertEqual(self.sent[-1], PAUSED)
        self.assertNotIn("verify", self.steps)
        self.assertNotIn("delivered", self.steps)
        self.local.state = "propose"
        await self.say("先替我列个提纲")
        self.assertFalse(self.host.dialogue.rows[self.host.subject("sample")][4])

    async def test_read_requires_fresh_result(self):
        self.host.readonly = object()
        self.local.state = "read"
        self.local.fresh = False
        await self.say("问问当前情况")
        self.assertEqual(self.sent, [intake.RECHECK])
        self.assertEqual(self.steps, ["turn", "verify"])
        self.local.fresh = True
        await self.say("问问当前情况")
        self.assertEqual(self.steps[-3:], ["turn", "verify", "delivered"])

    async def test_stale_reply_cannot_overtake_new_question(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        original = self.local.turn
        async def delayed(**request):
            entered.set()
            await release.wait()
            return await original(**request)
        self.local.turn = delayed
        first = asyncio.create_task(self.say("先想一下"))
        await asyncio.wait_for(entered.wait(), 1)
        await self.say("帮助")
        release.set()
        self.assertEqual(await first, "withheld")
        self.assertEqual(self.sent, [intake.HELP])

    async def test_unverified_ack_never_publishes_or_retries(self):
        for ack, expected in (("lost", "unknown"), ("mismatch", "unknown"), ("reject", "rejected")):
            self.assertEqual(await self.say("复述一次", ack=ack, message=ack), expected)
            self.assertIsNone(await self.say("复述一次", message=ack))
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.steps, ["turn", "verify"] * 3)

    async def test_offline_and_unsafe_results_never_fall_back_to_old_routes(self):
        async def offline(**request):
            raise ConnectionError
        self.local.body = "https://unit.invalid"
        await self.say("需要翻译")
        self.local.turn = offline
        await self.say("待办")
        self.assertEqual(self.sent, [PAUSED, PAUSED])
        self.assertNotIn("delivered", self.steps)

    async def test_local_version_check_precedes_any_disclosure(self):
        observed = []

        async def negotiate(**binding):
            observed.append(binding)
            return DIALOGUE

        self.local.negotiate = negotiate
        self.assertEqual(await self.say("合成文字"), "accepted")
        self.assertEqual(len(observed), 1)
        binding, = observed
        self.assertEqual(set(binding), {"channel", "subject", "tenant", "request", "current"})
        self.assertEqual(self.local.request, dict(binding, text="合成文字"))
        self.assertFalse(binding["current"]())
        self.assertEqual(self.steps, ["turn", "verify", "delivered"])
        self.assertEqual(self.host.metrics["delivery_recorded"], 1)

    async def test_unannounced_protocol_uses_only_legacy_once(self):
        checks = []

        async def negotiate(**binding):
            checks.append(binding["request"])
            return None

        self.local.negotiate = negotiate
        self.assertEqual(await self.say("你好", message="before"), "accepted")
        self.assertIsNone(await self.say("你好", message="before"))
        self.assertEqual(self.sent, [intake.HELP])
        self.assertFalse(self.steps)
        self.assertEqual(len(checks), 1)
        self.assertEqual(self.host.metrics["natural_legacy"], 1)
        self.assertEqual(self.host.metrics["delivery_recorded"], 0)

    async def test_unknown_or_failed_negotiation_does_not_run_either_peer(self):
        async def negotiate(**binding):
            if version is False:
                raise OSError
            return version

        self.local.negotiate = negotiate
        for version in ("", "hestia.dialogue/2", True, False):
            self.assertEqual(await self.say("你好"), "accepted")
            self.assertEqual(self.sent[-1], PAUSED)
        self.assertFalse(self.steps)
        self.assertEqual(self.host.metrics["natural_incompatible"], 3)
        self.assertEqual(self.host.metrics["natural_offline"], 1)

    async def test_once_negotiated_a_turn_cannot_fall_back(self):
        async def negotiate(**binding):
            return DIALOGUE

        async def failed(**request):
            self.local.events.append(("failed", None))
            raise OSError

        self.local.negotiate, self.local.turn = negotiate, failed
        self.assertEqual(await self.say("你好"), "accepted")
        self.assertEqual(self.sent, [PAUSED])
        self.assertEqual(self.steps, ["failed"])

    async def test_transport_and_registration_have_separate_verdicts(self):
        recorded = []

        async def verify():
            return self.local.fresh

        async def record(stream):
            recorded.append(stream)
            if result is None:
                raise OSError
            return result

        async def peer(**request):
            return NaturalReply("已准备好回答。", "answer", verify, record_delivery=record)

        self.local.turn = peer
        for n, result in enumerate((True, 1, False, None)):
            key = f"event-{n}"
            self.assertEqual(await self.say("简述", message=key), "accepted")
            self.assertIsNone(await self.say("简述", message=key))
            self.assertEqual(recorded, self.ids)
            self.assertRegex(recorded[-1], r"^[0-9a-f]{32}$")
        self.assertEqual(self.host.metrics["delivery_recorded"], 1)
        self.assertEqual(self.host.metrics["delivery_unverified"], 3)
        self.local.fresh = False
        await self.say("简述")
        self.assertEqual(self.sent[-1], intake.RECHECK)
        self.local.fresh = True
        for ack in ("mismatch", "lost", "reject"):
            await self.say("简述", ack=ack)
        self.assertEqual(recorded, self.ids[:4])

    async def test_multiple_delivery_callbacks_are_rejected(self):
        async def marker(*args):
            self.fail("ambiguous callback")

        async def peer(**request):
            return NaturalReply("不能发出", "answer", marker, marker, marker)

        self.local.turn = peer
        await self.say("请说明")
        self.assertEqual(self.sent, [PAUSED])

    async def test_revoking_policy_during_negotiation_suppresses_reply(self):
        async def revoked(**binding):
            self.host.natural_enabled = lambda: False
            return DIALOGUE

        self.local.negotiate = revoked
        self.assertEqual(await self.say("请说明"), "withheld")
        self.assertFalse(self.steps)
        self.assertFalse(self.sent)


class LocalService(unittest.TestCase):
    def test_requires_explicit_policy_and_a_negotiating_host(self):
        async def negotiate(**binding):
            return DIALOGUE

        for setting, complete, expected in ((None, True, False), (False, True, False),
                                            (1, True, False), (True, False, False),
                                            (True, True, True)):
            with self.subTest(language=setting, negotiation=complete), TemporaryDirectory() as d:
                config = policy(qa=True)
                if setting is not None:
                    config["language"] = setting
                provider = Controlled()
                if complete:
                    provider.negotiate = negotiate
                service = Runtime(Path(d), config, b"L" * 32, "synthetic", natural=provider)
                try:
                    self.assertIs(service.lane.natural is provider, expected)
                    service.record("ready")
                    health = lambda: json.loads((Path(d) / "health.json").read_text())
                    self.assertIs(health()["dialogue_ready"], expected)
                    config["language"] = False
                    service.record("disabled")
                    self.assertIs(health()["dialogue_ready"], False)
                finally:
                    service.ledger.close()
