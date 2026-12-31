"""Scripted peers drive the real planner, local dialogue and synthetic read gates.

These are isolated protocol checks. No service, real inference or user session.
"""
import asyncio
from datetime import date
import unittest

import office_domain
from office_intent_tools import Scope, Tools
from office_semantic import Planner, References, ToolResult, Turn
from office_semantic_scope import Calendar, Limit
from office_semantic_sources import terminology
from office_wecom_intake import Host, Ledger
from office_wecom_natural import DIALOGUE, NaturalReply
from qa_wecom_live import synthetic
from test_private_dialogue import exercise


TODAY = Calendar(date(2040, 2, 4))
ACCEPT = dict(verdict="accept", field="none")
PRESENT = dict(next="present", question="")


def choose(tool, *, remaining=()):
    return dict(next=tool, remaining=list(remaining), effort="fast")


class Script:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.seen = []

    async def __call__(self, profile, payload):
        key, value = self.steps.pop(0)
        if key != profile:
            raise AssertionError(f"Expected {key}, got {profile}")
        self.seen.append((profile, payload))
        return dict(ok=True, event=f"demo{len(self.seen):03}", completion_tokens=8, output=value)


async def valid():
    return True


async def no_tools(*args):
    raise AssertionError("Unexpected tool call")


class PortablePlanner(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_scope_single_correction_and_effective_read(self):
        requested = dict(company="A", kind="sales", where="all", compare="none",
                         window="yesterday", extra="")
        peer = Script(("plan", choose("orders")), ("scope", requested),
                      ("inspect", dict(verdict="revise", field="kind")),
                      ("scope", dict(requested, kind="purchase")), ("inspect", ACCEPT),
                      ("review", PRESENT))
        reads, audit = [], []

        async def read(tool, args):
            reads.append((tool, args))
            return ToolResult("ok", "合成范围有三项。", args, {"count": 3}, valid, "v1")

        text = "甲这边，前一天买入的订单有几张？"
        engine = Planner(Turn(text, TODAY, ("orders",)), peer, valid, read, audit=audit.append)
        reply = await engine.run()
        self.assertEqual(reply.state, "read")
        self.assertEqual(reply.text, "合成范围有三项。")
        self.assertEqual(reads, [("orders", dict(source="orders", company="A", kind="purchase",
                                                date_field="order_date", prior=[], where="all",
                                                period=["2040-02-03"] * 2, compare="none"))])
        self.assertEqual(reply.prior, reads[0][1])
        self.assertEqual(peer.seen[-1][1]["evidence"][0]["evidence"]["count"], 3)
        self.assertFalse(peer.steps)
        self.assertNotIn(text, str(audit))
        self.assertNotIn(reply.text, str(audit))
        with self.assertRaises(Limit):
            await engine.run()
        self.assertEqual(len(reads), 1)

    async def test_changed_answer_never_silently_widens_or_outlives_evidence(self):
        for mode in ("widened", "expired", "valid"):
            with self.subTest(mode=mode):
                checked = []
                peer = Script(("plan", choose("orders")),
                              ("scope", dict(company="same", kind="same", where="unfinished",
                                             compare="none", window="same", extra="")),
                              ("inspect", ACCEPT), ("review", PRESENT))
                previous = dict(source="orders", company="B", kind="sales", period=["2040-02-03"]*2,
                                date_field="order_date", where="all", prior=[], compare="none")

                async def fresh():
                    checked.append(True)
                    return mode != "expired" or len(checked) == 1

                async def read(tool, args):
                    self.assertEqual(args, dict(previous, where="unfinished"))
                    actual = dict(args, company="AB") if mode == "widened" else args
                    return ToolResult("ok", "样本条目", actual, {}, fresh)

                turn = Turn("把已完成的去掉", TODAY, ("orders",), prior=previous)
                reply = await Planner(turn, peer, valid, read).run()
                self.assertEqual(reply.state, "read" if mode == "valid" else "refused")
                self.assertEqual("样本条目" in reply.text, mode == "valid")
                self.assertEqual(len(checked), 0 if mode == "widened" else 2)

    async def test_no_authority_from_plan_extra_fields_or_invisible_tools(self):
        for proposal in (choose("stock"), dict(choose("answer"), actor="someone"),
                         dict(choose("orders"), next="write")):
            peer = Script(("plan", proposal))
            reply = await Planner(Turn("演示", TODAY), peer, valid, no_tools).run()
            self.assertEqual(reply.state, "degraded")
            self.assertEqual(len(peer.seen), 1)
            self.assertEqual(peer.seen[0][1]["tools"], {})

    async def test_frozen_document_versions_and_separate_definitions(self):
        sources = terminology()
        keys = {v:k for k, v in sources.index().items()}
        refs = [keys["成品仓"], keys["线边仓"]]
        cards = sources.read(refs)
        self.assertNotEqual(cards[refs[0]]["text"], cards[refs[1]]["text"])
        for k in refs:
            self.assertEqual(cards[k]["revision"], office_domain.REVISION)
            self.assertEqual(cards[k]["text"], office_domain.explain("什么是" + cards[k]["title"]))
        peer = Script(("plan", choose("knowledge")),
                      ("knowledge", dict(refs=refs, coverage="complete")),
                      ("explain", dict(refs=refs, text="两个库位承担不同的工作。", sufficient="yes")))
        turn = Turn("这两个库位有什么区别？", TODAY, ("knowledge",))
        reply = await Planner(turn, peer, valid, no_tools, knowledge=sources).run()
        self.assertEqual(reply.state, "answer")
        self.assertEqual(peer.seen[-1][1]["evidence"]["sources"], cards)
        self.assertIn("成品仓、线边仓", reply.text)

    async def test_reminder_constraints_survive_the_preview_boundary(self):
        scope = Scope("synthetic-revision", 2_100_000_000, ("reminder.preview",))
        tools = Tools(lambda: scope, clock=lambda: 2_000_000_000)
        results = []

        async def preview(tool, args):
            self.assertEqual(tool, "reminder")
            ticket = tools.apply(dict(tool="reminder.preview", args=args))
            view = tools.deliver(ticket)
            results.append(view)

            async def check():
                return tools.deliver(ticket) == view

            return ToolResult(view["state"], "还需要来源和截止日。", args,
                              {"missing": view["missing"]}, check)

        for condition, mode in (("quantity_change", "change"), ("recovery", "covered")):
            peer = Script(("plan", choose("reminder")),
                          ("reminder", dict(condition=condition, source="", through="", extra="")))
            turn = Turn("请关注后续变动", TODAY, ("reminder",))
            reply = await Planner(turn, peer, valid, preview).run()
            self.assertEqual(reply.state, "clarify")
            view = results[-1]
            self.assertEqual(view["data"]["mode"], mode)
            self.assertEqual(view["missing"], ["source", "through"])
            self.assertEqual((view["registered"], view["writes"], view["sends"]), (False, 0, 0))

    def test_two_synthetic_identifier_families_keep_product_codes(self):
        text = "ALP-SO-0022 与 BRV-PO-301，型号 DYE-ZX-31"
        refs = References(text, [], None)
        projected = refs.transform(text)
        self.assertNotIn("ALP-SO", projected)
        self.assertNotIn("BRV-PO", projected)
        self.assertIn("DYE-ZX-31", projected)
        self.assertEqual(refs.transform(projected, reverse=True), text)
        with self.assertRaises(Limit):
            refs.transform("〔本轮编号ZZ〕", reverse=True)


class PortableConversation(unittest.IsolatedAsyncioTestCase):
    async def test_local_cross_channel_reply_admitted_only_after_matching_ack(self):
        for acknowledged in (True, False):
            with self.subTest(acknowledged=acknowledged):
                sequence = Script()
                for text in ("先画轮廓，再补颜色。", "第二步是给图案上色。", "请继续。"):
                    sequence.steps.extend((("plan", choose("answer")),
                                           ("compose", dict(kind="answer", text=text))))

                def infer(request):
                    ctx = request.context
                    turn = Turn(ctx["text"], Calendar(date.fromisoformat(ctx["day"])),
                                context=tuple(ctx["history"]), effort=request.effort)

                    async def current():
                        return not request.cancelled.is_set()

                    reply = asyncio.run(Planner(turn, sequence, current, no_tools).run())
                    return dict(kind=reply.state, text=reply.text)

                with exercise(infer) as lab:
                    first = lab.say("desk", "怎样做卡片？")
                    lab.restart()
                    stored, sent = [], []

                    class Adapter:
                        async def negotiate(self, **binding):
                            return DIALOGUE

                        async def turn(self, *, channel, text, request, current, **binding):
                            ticket = lab.ask(channel, text, source=request).ticket
                            envelope = lab.service.begin(channel, ticket)

                            async def check():
                                return current() and lab.service.current(channel, envelope)

                            async def record(event):
                                lab.service.finish(channel, envelope, True)
                                stored.append(event)
                                return True

                            return NaturalReply(envelope.text, envelope.kind, check, record_delivery=record)

                    async def send(frame):
                        sent.append(frame["body"]["stream"]["id"])
                        headers = frame["headers"] if acknowledged else {"req_id": "wrong"}
                        return dict(headers=headers, errcode=0)

                    ledger = Ledger(":memory:")
                    self.addCleanup(ledger.close)
                    self.assertTrue(ledger.start())
                    host = Host(ledger, b"S"*32, "sim", "synthetic", members=True,
                                help_enabled=True, natural=Adapter())
                    frame = synthetic(text="解释后面那一步")
                    state = await host.receive(frame, ledger.epoch, "sim", send)
                    self.assertEqual(state, "accepted" if acknowledged else "unknown")
                    self.assertIsNone(await host.receive(frame, ledger.epoch, "sim", send))
                    self.assertEqual(stored, sent if acknowledged else [])
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(sequence.seen[2][1]["context"]["recent"][0]["text"], first.text)
                    lab.restart()
                    lab.say("desk", "再继续")
                    history = [row["text"] for row in sequence.seen[4][1]["context"]["recent"]]
                    self.assertEqual("第二步是给图案上色。" in history, acknowledged)
                    self.assertFalse(lab.directory.projections)
