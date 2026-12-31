"""Offline comparisons using two local entry points and scripted proposals.

No runtime loading, network transport, production account or stored business data.
"""
import asyncio
from copy import deepcopy
from datetime import date
from unittest import IsolatedAsyncioTestCase

from office_semantic import converse
from office_semantic_scope import Calendar
from office_wecom_intake import Host, Ledger, RECHECK
from office_wecom_natural import NaturalReply
from qa_wecom_live import synthetic
from test_portable_semantic import ACCEPT, PRESENT, Script, choose
from test_private_dialogue import exercise


CALENDAR = Calendar(date(2040, 2, 12), comparison_day=6, verified_receipts=True)
SITES = ("甲站", "乙站")
CHANNELS = ("desk", "wecom")
SAMPLE = "粉蓝布卷"
VALUE = "合成样本有一批。"


def entities(company, name="", *, selection="literal"):
    items = [dict(name=name, spec="", unit="", warehouse="")] if name else []
    return dict(company=company, items=items, selection=selection, extra="", display="default")


def inspect_item(tool, company, name="", *, selection="literal"):
    return [("plan", choose(tool)), ("entities", entities(company, name, selection=selection)),
            ("inspect", ACCEPT)]


class Context:
    """The synthetic authority owns history, event tracking and read checks."""

    def __init__(self, text, *steps, previous=(), prior=(), expire=""):
        self.text, self.effort = text, "auto"
        self.previous, self.prior = list(previous), list(prior)
        self.peer = Script(*steps)
        self.reads, self.audit = [], []
        self.authorized, self.expire = True, expire

    async def infer(self, profile, payload):
        response = await self.peer(profile, payload)
        if self.expire == profile:
            self.authorized = False
        return response

    async def recheck(self):
        return self.authorized

    async def read(self, tool, args):
        if not self.authorized or tool not in ("stock", "document"):
            raise AssertionError("Unexpected access")
        self.reads.append((tool, deepcopy(args)))
        if self.expire == "read":
            self.authorized = False
        effective = {k: v for k, v in args.items() if k != "quote"}
        return dict(state="ok", text=VALUE, effective=effective,
                    evidence={"batches": 1}, revision="example-v1")


class FollowUp(IsolatedAsyncioTestCase):
    async def result(self, ctx, channel, **options):
        reply = await converse(ctx, CALENDAR, None, organizations=SITES, audit=ctx.audit.append,
                               timeout=12 if channel == "wecom" else 45, **options)
        if ctx.expire == "display":
            ctx.authorized = False
        self.assertNotIn("native", reply)
        return reply

    async def deliver(self, ctx, channel):
        # Model the Desk display check and use the local callback host for the
        # passive reply. A stale turn must not make it to either display.
        if channel == "desk":
            result = await self.result(ctx, channel)
            return result["text"] if await ctx.recheck() else RECHECK

        seen = []
        run = self.result

        class LocalPeer:
            async def turn(self, *, text, channel, current, **binding):
                if text != ctx.text or not current():
                    raise AssertionError("Wrong synthetic input")
                result = await run(ctx, channel)

                async def check():
                    return current() and await ctx.recheck()

                return NaturalReply(result["text"], result["state"], check)

        async def echo(frame):
            seen.append(frame["body"]["stream"]["content"])
            return {"headers": frame["headers"], "errcode": 0}

        db = Ledger(":memory:")
        self.addCleanup(db.close)
        self.assertTrue(db.start())
        host = Host(db, b"T"*32, "lab", "synthetic", members=True,
                    help_enabled=True, natural=LocalPeer(), readonly=object())
        frame = synthetic(text=ctx.text)
        self.assertEqual(await host.receive(frame, db.epoch, "lab", echo), "accepted")
        self.assertIsNone(await host.receive(frame, db.epoch, "lab", echo))
        self.assertEqual(len(seen), 1)
        return seen[0]

    def preceding(self, channel, *, delivered=True):
        # Build the host's actual clarification. Reopen the private store before
        # projecting its verified response on the employee's other channel.
        ctx = Context("乙站有哪些可用库存？", *inspect_item("stock", "B"))

        def infer(turn):
            if turn.context["text"] != ctx.text:
                raise AssertionError("Mismatched first request")
            result = asyncio.run(self.result(ctx, channel))
            return dict(kind=result["state"], text=result["text"])

        other = "desk" if channel == "wecom" else "wecom"
        with exercise(infer) as lab:
            first = lab.ask(channel, ctx.text)
            envelope = lab.show(channel, first, complete=delivered)
            self.assertEqual(envelope.kind, "clarify")
            self.assertIn(SITES[1], envelope.text)
            self.assertFalse(ctx.reads)
            lab.restart()
            records = lab.service.history(other, first.cursor.thread)
        return [dict(q=row["asked"], a=row["text"], seq=row["revision"],
                     day=row["day"], kind="chat") for row in records]

    async def test_missing_item_is_bound_across_both_channel_directions(self):
        for first, second in (CHANNELS, CHANNELS[::-1]):
            with self.subTest(first=first):
                history = self.preceding(first)
                self.assertEqual(len(history), 1)
                ctx = Context(SAMPLE, *inspect_item("stock", "same", SAMPLE),
                              ("review", PRESENT), previous=history)
                self.assertEqual(await self.deliver(ctx, second), VALUE)
                self.assertEqual(ctx.reads, [("stock", dict(company="B", items=[{"name": SAMPLE}],
                                                            quote=SAMPLE))])
                for profile, payload in ctx.peer.seen[:3]:
                    self.assertEqual(payload["evidence"]["awaiting"],
                                     {"capability": "stock", "company": "B"})
                    if profile != "plan":
                        self.assertEqual(set(payload["tools"]), {"stock"})
                self.assertNotIn(SAMPLE, str(ctx.audit))

    async def test_pending_qualification_does_not_grant_scope_or_a_missing_name(self):
        history = self.preceding("desk")
        for condition in (entities("default", SAMPLE), entities("same", selection="same")):
            ctx = Context(SAMPLE, ("plan", choose("stock")), ("entities", condition),
                          ("inspect", ACCEPT), previous=history)
            result = await self.result(ctx, "wecom")
            self.assertEqual(result["state"], "clarify")
            self.assertFalse(ctx.reads)

    async def test_undelivered_incomplete_or_older_answers_cannot_bind(self):
        history = self.preceding("wecom")
        interrupted = self.preceding("wecom", delivered=False)
        self.assertEqual(interrupted, [])
        for rows in (interrupted, [dict(history[0], a="", excerpt=True)],
                     [*history, dict(q="新话题", a="请说明。", kind="chat")],
                     [dict(history[0], kind="read")]):
            ctx = Context(SAMPLE, *inspect_item("stock", "same", SAMPLE), previous=rows)
            result = await self.result(ctx, "desk")
            self.assertEqual(result["state"], "clarify")
            self.assertFalse(ctx.reads)
            self.assertNotIn("awaiting", ctx.peer.seen[0][1]["evidence"] or {})

    async def test_writing_excludes_calendar_policy_and_company_aliases(self):
        for channel in CHANNELS:
            with self.subTest(channel=channel):
                text = "把卡片题词改成短句。"
                ctx = Context(text, ("plan", choose("answer")),
                              ("compose", dict(kind="answer", text="愿春风常伴。")))
                alias, constraint = "本次目录代号为演示站。", "保留原语气。"
                reply = await self.result(ctx, channel, aliases=alias, constraints=constraint)
                self.assertEqual(reply, dict(state="answer", text="愿春风常伴。"))
                plan, compose = (v for _, v in ctx.peer.seen)
                self.assertIn(CALENDAR.describe(), plan["policy"])
                self.assertIn(alias, plan["policy"])
                for fragment in (alias, "订单日期", "本月和上月", "收货状态", "公司别名"):
                    self.assertNotIn(fragment, compose["policy"])
                self.assertIn(constraint, compose["policy"])
                self.assertEqual(compose["tools"], {})
                self.assertFalse(ctx.reads)

    async def test_new_writing_request_is_not_a_missing_business_item(self):
        previous = self.preceding("desk")
        ctx = Context("改为帮我写一句问候", ("plan", choose("answer")),
                      ("compose", dict(kind="answer", text="祝你今天愉快。")), previous=previous)
        self.assertEqual(await self.deliver(ctx, "wecom"), "祝你今天愉快。")
        self.assertFalse(ctx.reads)
        self.assertNotIn("awaiting", ctx.peer.seen[-1][1]["policy"])

    async def test_combined_read_retains_reminder_without_creating_it(self):
        for channel in CHANNELS:
            with self.subTest(channel=channel):
                first = "wecom" if channel == "desk" else "desk"
                reminder = dict(condition="quantity_change", source="", through="", extra="")
                ctx = Context(SAMPLE + "，数量变动也请提醒。", ("plan", choose("stock", remaining=["reminder"])),
                              ("entities", entities("same", SAMPLE)), ("inspect", ACCEPT),
                              ("review", PRESENT), ("reminder", reminder), previous=self.preceding(first))
                text = await self.deliver(ctx, channel)
                self.assertIn(VALUE, text)
                self.assertIn("库存发生变化", text)
                self.assertIn("暂未登记", text)
                self.assertEqual(len(ctx.reads), 1)
                self.assertEqual(ctx.reads[0][1]["company"], "B")
                self.assertEqual([e["action"] for e in ctx.audit if e["type"] == "host"],
                                 ["read", "propose"])
                self.assertEqual(ctx.audit[-1]["state"], "clarify")

    async def test_generated_promises_do_not_become_reminder_receipts(self):
        for channel in CHANNELS:
            for claim in ("我会自动提醒你。", "I will remind you.", "提醒已设置。"):
                ctx = Context("写一句短说明。", ("plan", choose("answer")),
                              ("compose", dict(kind="answer", text=claim)))
                text = await self.deliver(ctx, channel)
                self.assertNotIn(claim, text)
                self.assertEqual(ctx.audit[-1]["reason"], "invalid")
                self.assertFalse(ctx.reads)

    async def test_late_revocation_stops_each_boundary_on_both_channels(self):
        for channel in CHANNELS:
            for when, count in (("inspect", 0), ("read", 1), ("review", 1)):
                with self.subTest(channel=channel, expired=when):
                    ctx = Context(SAMPLE, *inspect_item("stock", "A", SAMPLE),
                                  ("review", PRESENT), expire=when)
                    text = await self.deliver(ctx, channel)
                    self.assertEqual(text, RECHECK)
                    self.assertNotIn(VALUE, text)
                    self.assertEqual(len(ctx.reads), count)
                    self.assertEqual(ctx.audit[-1]["reason"], "revoked")
                    self.assertNotIn("ready", [e["type"] for e in ctx.audit])

    async def test_ready_result_still_requires_display_authority(self):
        for channel in CHANNELS:
            with self.subTest(channel=channel):
                ctx = Context(SAMPLE, *inspect_item("stock", "A", SAMPLE),
                              ("review", PRESENT), expire="display")
                self.assertEqual(await self.deliver(ctx, channel), RECHECK)
                self.assertEqual(len(ctx.reads), 1)
                self.assertEqual(ctx.audit[-1]["type"], "ready")
                self.assertEqual(ctx.audit[-1]["state"], "read")

    async def test_history_budget_retains_whole_question_and_no_partial_answer(self):
        history = [dict(seq=1, q="底色怎么选？", a="山青"*520, kind="chat", day="2040-02-11")]
        sizes = []
        ctx = Context("换个角度", ("plan", choose("answer")),
                      ("compose", dict(kind="answer", text="也可考虑暖色。")), previous=history)
        await self.result(ctx, "desk", history_room=lambda n: sizes.append(n) or 530)
        self.assertEqual(len(sizes), 1)
        self.assertIs(type(sizes[0]), int)
        recent = ctx.peer.seen[0][1]["context"]["recent"]
        self.assertEqual(recent, [dict(q=history[0]["q"], a="", kind="chat", turn=1,
                                       day="2040-02-11", excerpt=True)])
        self.assertNotIn("山青", str(ctx.peer.seen))

    async def test_document_identifiers_remain_local_before_and_after_reads(self):
        document = "ALP-SO-021"
        alias = "〔本轮编号A〕"
        ctx = Context("请核对" + document, *inspect_item("document", "A", alias), ("review", PRESENT))
        self.assertEqual(await self.deliver(ctx, "desk"), VALUE)
        self.assertEqual(ctx.reads[0][1]["items"], [{"name": document}])
        self.assertIn(alias, str(ctx.peer.seen))
        self.assertNotIn(document, str(ctx.peer.seen))
        self.assertNotIn(document, str(ctx.audit))

    async def test_approved_prior_item_must_keep_its_full_quotation(self):
        item = "BRV-LOT-52"
        prior = [dict(tool="stock", args=dict(company="A", items=[{"name": item}]))]
        for excerpt in (False, True):
            previous = [dict(q="查看" + item, a="" if excerpt else "样本仅作展示。", seq=6,
                             kind="chat", day="2040-02-11", excerpt=excerpt)]
            ctx = Context("在另一家公司呢？", *inspect_item("stock", "B", selection="same"),
                          ("review", PRESENT), previous=previous, prior=prior)
            result = await self.result(ctx, "desk")
            self.assertEqual(ctx.peer.seen[0][1]["evidence"]["previous_capability"], "stock")
            self.assertNotIn(item, str(ctx.peer.seen))
            self.assertNotIn(item, str(ctx.audit))
            if excerpt:
                self.assertEqual(result["state"], "clarify")
                self.assertFalse(ctx.reads)
            else:
                self.assertEqual(result["state"], "read")
                self.assertEqual(ctx.reads, [("stock", dict(company="B", items=[{"name": item}],
                                                            quote=previous[0]["q"]))])
