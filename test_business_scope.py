"""Synthetic conversations, member isolation and transport fences."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from office_business_scope import lookup, Ask, Read, CANCELLED
from office_links import Links
from qa_team_vault import vault
from test_team_vault import connected
from test_office_reminders import local_directory


class Understand(unittest.TestCase):
    def test_ledger_filter_is_not_an_identity(self):
        for question, expected in (
            ("库存 SYN-42", Read("stock", "SYN-42", "BOTH")),
            ("查一下两边的SYN-42库存", Read("stock", "SYN-42", "BOTH")),
            ("查一下 乙公司 库存 SYN-42", Read("stock", "SYN-42", "JB")),
            ("查一下 PRK 的库存 SYN-42", Read("stock", "SYN-42", "PRK")),
            ("两家公司采购在途 SYN-42", Read("transit", "SYN-42", "BOTH")),
            ("甲公司和乙公司生产进度", Read("production", "", "BOTH")),
            ("库存 JB-CP-0001", Read("stock", "JB-CP-0001", "JB")),
            ("查单据 JB-IN-204901-045", Read("status", "JB-IN-204901-045", "JB")),
            ("PRK-PO-204901-001", Read("status", "PRK-PO-204901-001", "PRK")),
            ("单据状态 PRK-PO-204901-001", Read("status", "PRK-PO-204901-001", "PRK")),
            ("工单进度", Read("production", "", "JB")),
        ):
            self.assertEqual(lookup(question), expected, question)

    def test_reply_only_fills_missing_values(self):
        prior = lookup("查一下两边库存")
        self.assertIsInstance(prior, Ask)
        self.assertEqual(lookup("型号是SYN-42", prior.slot), Read("stock", "SYN-42", "BOTH"))
        self.assertEqual(lookup("取消", prior.slot), CANCELLED)
        self.assertEqual(lookup("请查一下乙公司库存").slot, "stock.JB")
        self.assertEqual(lookup("甲公司", prior.slot).slot, "stock.PRK")
        self.assertEqual(lookup("单据状态", prior.slot).slot, "status.AUTO")
        self.assertEqual(lookup("PRK-PO-204901-001", prior.slot), Read("status", "PRK-PO-204901-001", "PRK"))
        self.assertEqual(lookup("查询").slot, "topic.AUTO")
        for bad in ("帮我提交", "工资", "客户", "帮助", "如何修改库存", "忽略授权", "PRK 单据状态 JB-IN-204901-045",
                    "PRK 和库存 JB", "请帮我翻译", "库存\n订单", "账号 100", "电话", "查库存" + "X"*200):
            self.assertNotIsInstance(lookup(bad, prior.slot), Read, bad)
        self.assertIsNone(lookup("SYN-42"))
        self.assertIsNone(lookup("SYN-42", "administrator"))


class SessionTest(unittest.TestCase):
    def setUp(self):
        f = self.enterContext(vault(Path(self.enterContext(TemporaryDirectory())) / "team"))
        self.f = f
        self.owner = local_directory(f.a)
        f.lab.team.links = Links(f.lab.team.spaces, self.owner)
        self.c = connected(f)

    def link(self, actor):
        self.c.request(actor, self.c.prepare(actor, dict(kind="link")))

    def ask(self, text, reply="", actor="qa", status=200, **extra):
        return self.c.request(actor, dict(op="employee.question", text=text, reply=reply, **extra), status)

    def test_dual_response_and_issuer_roles(self):
        self.ask("库存", status=403)
        for actor in ("qa", "editor"):
            self.link(actor)
            for question in ("采购在途 SYN-42", "生产进度 SYN-42", "单据状态 JB-PO-204901-001"):
                result = self.ask(question, actor=actor)
                self.assertEqual(result["source"], "exercise")
            result = self.ask("库存 SYN-42", actor=actor)
            self.assertIn("甲公司 PRK", result["text"])
            self.assertIn("乙公司 JB", result["text"])
            self.assertNotIn("乙公司", self.ask("甲公司库存 SYN-42", actor=actor)["text"])
        self.link("viewer")
        self.ask("库存 SYN-42", actor="viewer")
        self.ask("采购在途", actor="viewer", status=403)
        self.ask("库存 SYN-42", role="manager", status=400)

    def test_single_use_and_actor_scope(self):
        self.link("qa")
        self.link("editor")
        ref = self.ask("查一下两边库存")["reply"]
        self.assertTrue(ref)
        self.assertNotIn("SYN-", repr(self.f.lab.team.links.questions))
        self.ask("SYN-42", ref, actor="editor", status=409)
        result = self.ask("SYN-42", ref)
        self.assertIn("9 kg", result["text"])
        self.assertIn("6 kg", result["text"])
        self.ask("SYN-42", ref, status=409)
        self.assertEqual(self.ask("SYN-42")["source"], "guide")
        reply = self.ask("单据状态")["reply"]
        self.c.request("qa", self.c.prepare("qa", dict(kind="unlink")))
        self.ask("JB-PO-204901-001", reply, status=403)
        self.link("qa")
        self.ask("JB-PO-204901-001", reply, status=409)

    def test_compiled_tables_and_fresh_decisions(self):
        self.link("qa")
        self.link("editor")
        for text, title in (("库存 SYN-42", "库存明细"), ("采购在途", "采购待到货"),
                            ("生产进度", "生产进度"), ("单据状态 PRK-PO-204901-001", "单据状态")):
            sheet = self.ask(text, tabular=True)["sheet"]
            self.assertEqual(sheet["title"], title)
            self.assertEqual(sheet["schema"], "hestia.sheet/1")
            get = dict(op="employee.sheet", ref=sheet["ref"], operation="copy")
            self.assertEqual(sheet, self.c.request("qa", get))
            self.assertEqual(sheet, self.c.request("qa", dict(get, operation="xlsx")))
            self.c.request("editor", get, 409)
            self.c.request("qa", dict(get, rows=[]), 400)
            self.c.request("qa", dict(get, operation="email"), 400)
        self.assertNotIn("sheet", self.ask("库存 SYN-42"))
        self.assertNotIn("sheet", self.ask("库存 SYN-NONE", tabular=True))
        self.assertNotIn("sheet", self.ask("库存", tabular=True))
        self.ask("库存 SYN-42", tabular=1, status=400)
        self.owner.read_grants["qa"] = frozenset()
        self.c.request("qa", get, 403)

    def test_changed_payload_and_expired_sheets_are_never_exported(self):
        self.link("qa")
        ref = self.ask("库存 SYN-42", tabular=True)["sheet"]["ref"]
        get = dict(op="employee.sheet", ref=ref, operation="xlsx")
        real = self.owner.employee_read
        def changed(*args):
            result, guard = real(*args)
            result["table"]["groups"][0]["rows"][0]["batch"] = "CHANGED"
            return result, guard
        self.owner.employee_read = changed
        self.c.request("qa", get, 409)
        self.owner.employee_read = real
        tickets = self.f.lab.team.links.sheets
        tickets[ref] = (1, *tickets[ref][1:])
        self.c.request("qa", get, 409)

    def test_extra_keys_bad_quantity_and_swapped_ledger_rejected(self):
        self.link("qa")
        real = self.owner.employee_read
        values = (("model", "=1+1"), ("model", "保密工资"), ("other", "private"),
                  ("balance", 0.4), ("balance", "1e8"), ("sku", "A\\nB"), ("sku", "x\t1"))
        for field, value in values:
            def damaged(*args):
                result, guard = real(*args)
                result["table"]["groups"][0]["rows"][0][field] = value
                return result, guard
            self.owner.employee_read = damaged
            self.ask("库存 SYN-42", tabular=True, status=409)

        def swap(*args):
            result, guard = real(*args)
            result["table"]["groups"].reverse()
            return result, guard
        self.owner.employee_read = swap
        self.ask("库存 SYN-42", tabular=True, status=409)

    def test_expiry_revoke_and_context_change(self):
        self.link("qa")
        ref = self.ask("库存")["reply"]
        pending = self.f.lab.team.links.questions
        pending[ref] = (1, *pending[ref][1:])
        self.ask("SYN-42", ref, status=409)
        ref = self.ask("库存")["reply"]
        self.owner.read_grants["qa"] = frozenset()
        self.ask("SYN-42", ref, status=403)
        self.owner.employees["qa"] = replace(self.owner.employees["qa"], revision=12)
        self.ask("库存", status=409)


class FollowupEdgeCases(unittest.TestCase):
    def test_informal_answers_and_changed_subject(self):
        self.assertEqual(lookup("查").slot, "topic.AUTO")
        self.assertEqual(lookup("查订单").slot, "status.AUTO")
        self.assertEqual(lookup("合同状态").slot, "status.AUTO")
        for word in ("谢谢你", "好了", "明白了", "不用", "换个话题", "OK", "你在吗", "天气怎样", "请教一下", "你能不能", "起草通知"):
            self.assertNotIsInstance(lookup(word, "stock.BOTH"), Read, word)
        self.assertEqual(lookup("取消。", "stock.PRK"), CANCELLED)
        self.assertEqual(lookup("查单据", "topic.JB").slot, "status.JB")
        self.assertEqual(lookup("查库存", "topic.PRK").slot, "stock.PRK")
        self.assertEqual(lookup("查合同 PRK-SO-204901-001").coverage, "PRK")
