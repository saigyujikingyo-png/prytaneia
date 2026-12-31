"""Synthetic proposal checks for quoted names, comparison direction and replies."""
from unittest import IsolatedAsyncioTestCase

from office_semantic import converse
from test_semantic_directory import CALENDAR, CODES, SITES, Request, proposal
from test_semantic_followup import entities
from test_portable_semantic import ACCEPT, PRESENT, choose


def names(*items):
    intent = entities("A")
    intent["items"] = [entities("A", item)["items"][0] for item in items]
    return "entities", intent


class ReviewChecks(IsolatedAsyncioTestCase):
    async def evaluate(self, ctx, seconds=45):
        result = await converse(ctx, CALENDAR, None, organizations=SITES, org_codes=CODES,
                                audit=ctx.audit.append, timeout=seconds)
        self.assertNotIn("native", result)
        self.assertFalse(ctx.peer.steps)
        return result

    async def test_original_span_reaches_review_and_correction_before_one_read(self):
        full = "星星和月亮"
        ctx = Request("甲站的贴纸款式「星星和月亮」还有多少？", ("plan", choose("stock")),
                      names("月亮", "星星"), ("inspect", dict(verdict="revise", field="object")),
                      names(full), ("inspect", ACCEPT), ("review", PRESENT))
        self.assertEqual((await self.evaluate(ctx))["state"], "read")
        self.assertEqual(ctx.reads, [("stock", dict(company="A", items=[{"name": full}], quote=ctx.text))])
        for index in (2, 3):
            self.assertEqual(ctx.peer.seen[index][1]["evidence"]["original_span"], full)
        self.assertNotIn("original_span", ctx.peer.seen[4][1]["evidence"])
        self.assertNotIn(full, str(ctx.audit))

    async def test_parallel_items_stay_separate_in_a_single_read(self):
        ctx = Request("请查甲站毛笔、墨盘的库存。", ("plan", choose("stock")),
                      names("毛笔", "墨盘"), ("inspect", ACCEPT), ("review", PRESENT))
        self.assertEqual((await self.evaluate(ctx, 12))["state"], "read")
        self.assertEqual(ctx.peer.seen[2][1]["evidence"]["original_span"], "毛笔、墨盘")
        self.assertEqual(len(ctx.reads), 1)
        self.assertEqual(ctx.reads[0][1]["items"], [{"name": "毛笔"}, {"name": "墨盘"}])

    async def test_ambiguous_or_long_spans_do_not_supply_an_excerpt(self):
        for span, included in (("云" + "白" * 118 + "帆", True), ("云" + "白" * 119 + "帆", False),
                               ("云、帆、云", False), ("云、雨", False)):
            with self.subTest(size=len(span), included=included):
                ctx = Request("甲站的" + span + "还有吗？", ("plan", choose("stock")),
                              names("云", "帆"), ("inspect", dict(verdict="clarify", field="object")))
                self.assertEqual((await self.evaluate(ctx))["state"], "clarify")
                evidence = ctx.peer.seen[2][1]["evidence"]
                self.assertEqual(evidence.get("original_span"), span if included else None)
                self.assertFalse(ctx.reads)

    async def test_span_uses_temporary_references_only(self):
        first, second = "ALP-SO-065", "ALP-SO-079"
        aliases = ("〔本轮编号A〕", "〔本轮编号B〕")
        ctx = Request(f"请核对甲站{first}和{second}。", ("plan", choose("document")),
                      names(*aliases), ("inspect", ACCEPT), ("review", PRESENT))
        self.assertEqual((await self.evaluate(ctx))["state"], "read")
        self.assertEqual(ctx.peer.seen[2][1]["evidence"]["original_span"], "和".join(aliases))
        self.assertEqual(ctx.reads[0][1]["items"], [{"name": first}, {"name": second}])
        for original in (first, second):
            self.assertNotIn(original, str(ctx.peer.seen))
            self.assertNotIn(original, str(ctx.audit))

    async def test_monthly_correction_preserves_company_period_and_category(self):
        for phrase, initial, corrected in (("上月比本月更多吗", "gt", "lt"),
                                            ("上月比本月更少吗", "lt", "gt")):
            with self.subTest(direction=corrected):
                args = dict(proposal("orders", "B")[1], kind="purchase",
                            window="comparable_months", compare=initial)
                ctx = Request("乙站同期的采购订单张数，" + phrase + "？", ("plan", choose("orders")),
                              ("scope", args), ("inspect", dict(verdict="revise", field="comparison")),
                              ("scope", dict(args, compare=corrected)), ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual((await self.evaluate(ctx))["state"], "read")
                self.assertIn("revise/comparison", ctx.peer.seen[2][1]["policy"])
                self.assertEqual(ctx.peer.seen[3][1]["evidence"]["review_field"], "comparison")
                self.assertIn("上月更多对应 lt", ctx.peer.seen[3][1]["policy"])
                self.assertEqual(ctx.reads, [("orders", dict(
                    source="orders", company="B", kind="purchase", date_field="order_date", where="all",
                    period=["2040-02-01", "2040-02-06"], prior=["2040-01-01", "2040-01-06"],
                    compare=corrected))])

    async def test_single_party_exposes_the_omission_and_allows_revision(self):
        for chosen, other in (("A", "B"), ("B", "A")):
            with self.subTest(chosen=chosen):
                ctx = Request("两站今天的订单总共几张？", ("plan", choose("orders")),
                              proposal("orders", chosen), ("inspect", dict(verdict="revise", field="company")),
                              proposal("orders", "both"), ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual((await self.evaluate(ctx))["state"], "read")
                first, revision, second = [payload for _, payload in ctx.peer.seen[2:5]]
                self.assertIn("完全排除 " + other, first["evidence"]["meaning"]["company"])
                self.assertIn("revise/company", first["policy"])
                self.assertIn("保留排除与改口", revision["policy"])
                self.assertNotIn("完全排除", second["evidence"]["meaning"]["company"])
                self.assertEqual([args["company"] for _, args in ctx.reads], ["AB"])

    async def test_matching_exclusion_keeps_one_party(self):
        ctx = Request("只看甲站的待办，不查乙站。", ("plan", choose("todos")),
                      proposal("todos", "A"), ("inspect", ACCEPT), ("review", PRESENT))
        self.assertEqual((await self.evaluate(ctx, 12))["state"], "read")
        self.assertIn("完全排除 B", ctx.peer.seen[2][1]["evidence"]["meaning"]["company"])
        self.assertEqual([(t, a["company"]) for t, a in ctx.reads], [("todos", "A")])

    async def test_unregistered_promises_do_not_survive_a_qualifier(self):
        for seconds in (12, 45):
            for reply in ("只在余量不足时通知你。", "我仅负责跟进。", "不用跟进色号。只在缺纸时提醒你。",
                          "我只在颜料用完时才会告知你。", "不计样本，其余有变化就通知你。"):
                with self.subTest(seconds=seconds, reply=reply):
                    ctx = Request("写一句说明。", ("plan", choose("answer")),
                                  ("compose", dict(kind="answer", text=reply)))
                    result = await self.evaluate(ctx, seconds)
                    self.assertEqual(result["state"], "clarify")
                    self.assertIn("尚未登记", result["text"])
                    self.assertNotIn(reply, result["text"])
                    self.assertFalse(ctx.reads)
                    self.assertEqual([e["action"] for e in ctx.audit if e["type"] == "host"], ["answer"])

    async def test_conditional_denials_are_not_follow_up_promises(self):
        for text in ("在完成登记前，我不会自动提醒您。", "如果条件尚未明确，我不会主动联系你。"):
            ctx = Request("说明当前状态。", ("plan", choose("answer")),
                          ("compose", dict(kind="answer", text=text)))
            self.assertEqual(await self.evaluate(ctx, 12), dict(state="answer", text=text))
            self.assertFalse(ctx.reads)

    async def test_simple_negation_does_not_mask_a_later_promise(self):
        for seconds in (12, 45):
            plain = "没有登记，我不会自动通知你。"
            for reply in (plain, plain + "有结果，我会自动通知你。"):
                ctx = Request("概括目前的状态。", ("plan", choose("answer")),
                              ("compose", dict(kind="answer", text=reply)))
                result = await self.evaluate(ctx, seconds)
                self.assertEqual(result["state"] == "answer", reply == plain)
                self.assertEqual(result["text"] == reply, reply == plain)
                self.assertFalse(ctx.reads)
