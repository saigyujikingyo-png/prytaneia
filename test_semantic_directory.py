"""Synthetic directory and scripted proposals. No service, transport or model."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from office_semantic import converse
from office_semantic_scope import Limit
from office_semantic_sources import terminology
from test_portable_semantic import ACCEPT, PRESENT, choose
from test_semantic_followup import CALENDAR, Context, entities


SITES = ("甲站", "乙站")
CODES = ("ALP", "BRV")
SAMPLE = "米白线轴"
RESULT = "示例记录有两项。"


def proposal(tool, company, item=SAMPLE):
    if tool == "orders":
        return "scope", dict(company=company, kind="all", where="all", compare="none",
                             window="today", extra="")
    if tool in ("todos", "activity"):
        return "personal", dict(company=company, kind="all", window="today", extra="")
    return "entities", entities(company, item)


class Request(Context):
    async def read(self, tool, args):
        if not self.authorized or tool not in ("stock", "orders", "activity", "todos", "document"):
            raise AssertionError("Read outside the synthetic authority")
        self.reads.append((tool, args))
        effective = {k: v for k, v in args.items() if k != "quote"}
        return dict(state="ok", text=RESULT, effective=effective,
                    evidence={"count": 2}, revision="example-v2")


class DirectoryChecks(IsolatedAsyncioTestCase):
    async def evaluate(self, ctx, *, default="AB", codes=CODES, seconds=45):
        result = await converse(ctx, replace(CALENDAR, default_company=default), None,
                                organizations=SITES, org_codes=codes, timeout=seconds,
                                audit=ctx.audit.append)
        self.assertNotIn("native", result)
        self.assertFalse(ctx.peer.steps)
        return result

    def assert_unread(self, ctx, result):
        self.assertEqual(result["state"], "clarify")
        self.assertNotIn(RESULT, result["text"])
        self.assertFalse(ctx.reads)
        self.assertFalse([e for e in ctx.audit if e["type"] == "host"])

    async def test_directory_reference_blocks_even_an_accepted_default(self):
        cases = (("stock", "甲站的米白线轴还剩多少？"),
                 ("orders", "请核对 bRv 今天的订单。"),
                 ("todos", "今天在（ALP）有哪些待办？"),
                 ("activity", "请列出我今天在乙站办过的事项。"))
        for seconds in (45, 12):
            for tool, text in cases:
                for default in ("AB", "A", ""):
                    with self.subTest(tool=tool, default=default, seconds=seconds):
                        ctx = Request(text, ("plan", choose(tool)), proposal(tool, "default"),
                                      ("inspect", ACCEPT))
                        result = await self.evaluate(ctx, default=default, seconds=seconds)
                        self.assert_unread(ctx, result)
                        self.assertIn("公司", result["text"])
                        blocked = [e for e in ctx.audit if e["type"] == "blocked"]
                        self.assertEqual([(e["tool"], e["reason"]) for e in blocked],
                                         [(tool, "unresolved_reference")])
                        self.assertNotIn(text, str(ctx.audit))

    async def test_unknown_or_missing_prior_never_means_unrestricted(self):
        for tool, phrase in (("orders", "那一方今天的订单有哪些？"),
                             ("orders", "备注有乙站，今天要核对哪方订单？"),
                             ("stock", "那里的米白线轴有多少？"),
                             ("todos", "那边今天的待办呢？")):
            for company in ("unknown", "same"):
                with self.subTest(tool=tool, company=company):
                    ctx = Request(phrase, ("plan", choose(tool)), proposal(tool, company),
                                  ("inspect", ACCEPT))
                    self.assert_unread(ctx, await self.evaluate(ctx))

    async def test_mention_cannot_select_a_party_or_override_a_negation(self):
        cases = (("乙站之外那一站今天的订单", "A", "A"),
                 ("两站都列，先列甲站今天的订单。", "both", "AB"),
                 ("只看乙站今天的订单，甲站仅是备注。", "B", "B"))
        for text, company, expected in cases:
            with self.subTest(company=company):
                ctx = Request(text, ("plan", choose("orders")), proposal("orders", company),
                              ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual(await self.evaluate(ctx), dict(state="read", text=RESULT))
                self.assertEqual([(t, a["company"]) for t, a in ctx.reads], [("orders", expected)])
                self.assertEqual(ctx.reads[0][1]["kind"], "all")

    async def test_only_a_rechecked_correction_can_replace_the_default(self):
        for final in ("B", "default"):
            with self.subTest(final=final):
                last = [("review", PRESENT)] if final == "B" else []
                ctx = Request("只核对 BRV 今天的订单。", ("plan", choose("orders")),
                              proposal("orders", "default"),
                              ("inspect", dict(verdict="revise", field="company")),
                              proposal("orders", final), ("inspect", ACCEPT), *last)
                result = await self.evaluate(ctx)
                if final == "B":
                    self.assertEqual(result["state"], "read")
                    self.assertEqual([a["company"] for _, a in ctx.reads], ["B"])
                else:
                    self.assert_unread(ctx, result)
                self.assertEqual([p for p, _ in ctx.peer.seen].count("inspect"), 2)

    async def test_ambiguous_review_stops_even_with_a_matching_directory_name(self):
        ctx = Request("备注说甲站，今天查哪边的订单？", ("plan", choose("orders")),
                      proposal("orders", "A"), ("inspect", dict(verdict="clarify", field="company")))
        self.assert_unread(ctx, await self.evaluate(ctx))
        self.assertNotIn("unresolved_reference", str(ctx.audit))

    async def test_ordinary_queries_use_configured_defaults_after_review(self):
        for tool, text in (("stock", "米白线轴的库存有多少？"),
                           ("orders", "今天的订单概况如何？"),
                           ("todos", "我今天有哪些待办？")):
            with self.subTest(tool=tool):
                ctx = Request(text, ("plan", choose(tool)), proposal(tool, "default"),
                              ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual((await self.evaluate(ctx))["state"], "read")
                self.assertEqual([(t, a["company"]) for t, a in ctx.reads], [(tool, "AB")])
                plan, extract, inspect, _ = [payload for _, payload in ctx.peer.seen]
                self.assertIn(CALENDAR.describe(), plan["policy"])
                for step in (extract, inspect):
                    self.assertIn(CALENDAR.describe(include_default=False), step["policy"])
                    self.assertNotIn("未指定范围时按", step["policy"])
                self.assertIn("同时查 A 与 B", inspect["evidence"]["meaning"]["company"])
                for value in CODES + SITES:
                    self.assertNotIn(value, str(ctx.peer.seen))

    async def test_unconfigured_default_requires_clarification(self):
        ctx = Request("今天有哪些订单？", ("plan", choose("orders")), proposal("orders", "default"),
                      ("inspect", ACCEPT))
        self.assert_unread(ctx, await self.evaluate(ctx, default=""))

    async def test_complete_identifiers_are_distinct_from_material_substrings(self):
        for item in ("XALP", "BRV7", "FALP6", "3bRvQ"):
            with self.subTest(item=item):
                ctx = Request("查看" + item + "的库存", ("plan", choose("stock")),
                              proposal("stock", "default", item), ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual((await self.evaluate(ctx, default="A"))["state"], "read")
                self.assertEqual(ctx.reads, [("stock", dict(company="A", items=[{"name": item}],
                                                            quote=ctx.text))])

    async def test_masked_document_prefix_does_not_select_an_organization(self):
        document = "ALP-SO-045"
        ctx = Request("核对单号" + document, ("plan", choose("document")),
                      proposal("document", "default", "〔本轮编号A〕"),
                      ("inspect", ACCEPT), ("review", PRESENT))
        self.assertEqual((await self.evaluate(ctx, default="B"))["state"], "read")
        self.assertEqual(ctx.reads, [("document", dict(company="B", items=[{"name": document}]))])
        self.assertNotIn(document, str(ctx.peer.seen))
        self.assertNotIn(document, str(ctx.audit))

    async def test_ordinary_language_with_a_directory_reference_never_starts_a_read(self):
        for seconds in (12, 45):
            answer = "在甲站见。"
            ctx = Request("把“我们到甲站碰面吧”改得简短些。", ("plan", choose("answer")),
                          ("compose", dict(kind="answer", text=answer)))
            self.assertEqual(await self.evaluate(ctx, seconds=seconds), dict(state="answer", text=answer))
            self.assertEqual(ctx.peer.seen[-1][1]["tools"], {})
            self.assertFalse(ctx.reads)
            self.assertNotIn("unresolved_reference", str(ctx.audit))

    async def test_directory_does_not_grant_access_after_revocation(self):
        ctx = Request("只看乙站今天的订单。", ("plan", choose("orders")), proposal("orders", "B"),
                      ("inspect", ACCEPT), expire="inspect")
        self.assertEqual((await self.evaluate(ctx))["state"], "refused")
        self.assertFalse(ctx.reads)
        self.assertEqual(ctx.audit[-1]["reason"], "revoked")

    async def test_proposal_cannot_replace_the_host_directory(self):
        plan = dict(choose("stock"), org_codes=["XX", "YY"])
        ctx = Request("查看甲站的米白线轴", ("plan", plan))
        self.assertEqual((await self.evaluate(ctx))["state"], "degraded")
        self.assertFalse(ctx.reads)
        self.assertEqual(ctx.audit[-1]["reason"], "invalid_output")

    async def test_directory_cannot_resolve_an_unspecified_order_category(self):
        profile, args = proposal("orders", "B")
        ctx = Request("只看乙站今天其中一类订单。", ("plan", choose("orders")),
                      (profile, dict(args, kind="other")), ("inspect", ACCEPT))
        self.assertEqual((await self.evaluate(ctx))["state"], "degraded")
        self.assertFalse(ctx.reads)
        self.assertEqual(ctx.audit[-1]["reason"], "unsupported")

    async def test_malformed_host_directory_stops_before_inference(self):
        for codes in (("ALP",), ("B", "ALP"), ("甲站", "BRV"), ("ALP|ZZZ", "BRV"), list(CODES)):
            with self.subTest(codes=codes):
                ctx = Request("查看库存")
                with self.assertRaises(Limit):
                    await self.evaluate(ctx, codes=codes)
                self.assertFalse(ctx.peer.seen)
                self.assertFalse(ctx.reads)

    async def test_two_subjects_are_checked_individually_before_one_read(self):
        for names, first in (("甲站与乙站", "A"), ("brv 和甲站", "B")):
            with self.subTest(names=names):
                ctx = Request(f"分别汇总{names}今天的订单。", ("plan", choose("orders")),
                              proposal("orders", first), ("inspect", dict(verdict="revise", field="company")),
                              proposal("orders", "both"), ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual((await self.evaluate(ctx))["state"], "read")
                self.assertEqual([(t, a["company"]) for t, a in ctx.reads], [("orders", "AB")])
                for profile, payload in ctx.peer.seen:
                    if profile in ("scope", "inspect"):
                        self.assertIn("逐家", payload["policy"])
                        self.assertIn("company=both" if profile == "scope" else "revise/company",
                                      payload["policy"])

    async def test_second_name_can_be_excluded_and_repeated_aliases_count_once(self):
        for phrase, two in (("只看乙站，排除甲站", True), ("只看乙站（BRV）", False)):
            with self.subTest(phrase=phrase):
                ctx = Request(f"{phrase}的米白线轴库存。", ("plan", choose("stock")),
                              proposal("stock", "B"), ("inspect", ACCEPT), ("review", PRESENT))
                self.assertEqual((await self.evaluate(ctx, seconds=12))["state"], "read")
                self.assertEqual([a["company"] for _, a in ctx.reads], ["B"])
                for profile, payload in ctx.peer.seen:
                    if profile in ("entities", "inspect"):
                        self.assertEqual("逐家" in payload["policy"], two)

    async def test_short_answer_guidance_keeps_the_citation_and_desk_policy(self):
        sources = terminology()
        ref = next(k for k, title in sources.index().items() if title == "线边仓")
        for timeout in (12, 45):
            for profile in ("compose", "explain"):
                with self.subTest(timeout=timeout, profile=profile):
                    if profile == "compose":
                        ctx = Request("给手工课写一句邀请。", ("plan", choose("answer")),
                                      ("compose", dict(kind="answer", text="欢迎一起做风筝。")))
                    else:
                        ctx = Request("请简述线边仓。", ("plan", choose("knowledge")),
                                      ("knowledge", dict(refs=[ref], coverage="complete")),
                                      ("explain", dict(refs=[ref], sufficient="yes", text="供生产线就近取料。")))
                    result = await converse(ctx, CALENDAR, sources, timeout=timeout)
                    self.assertEqual(result["state"], "answer")
                    self.assertEqual("依据：线边仓" in result["text"], profile == "explain")
                    policy = ctx.peer.seen[-1][1]["policy"]
                    self.assertIn("120 个汉字或 60 个英语单词" if timeout == 12 else "420 个汉字", policy)
                    self.assertEqual("2 到 4 句" in policy, timeout == 12)
                    self.assertFalse(ctx.reads)
