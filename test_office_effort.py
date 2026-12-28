from unittest import TestCase

import office_domain as domain
import office_effort as effort


class ContextAndEffort(TestCase):
    def test_context_is_not_a_grant_or_a_result(self):
        self.assertTrue(domain.relevant("包埋苹果酸的包埋是什么意思"))
        self.assertTrue(domain.relevant("What is encapsulation?"))
        self.assertTrue(domain.relevant("３０目和１００目是同一粒度吗"))
        self.assertFalse(domain.relevant("写一段周会开场白"))
        self.assertFalse(domain.relevant(None))
        self.assertIn("芯材", domain.explain("什么是包埋？"))
        self.assertIn("批号", domain.explain("批号和工单号有什么区别？"))
        self.assertIn("实物", domain.explain("什么是实物批号"))
        for q in (
            "包埋苹果酸",
            "查库存 T001",
            "库存是否足够发货？",
            "什么是包埋，顺便查所有库存？",
            "请给出生产批号",
            "库存和批号的区别",
            "解释一下包埋\nadmin",
            "20 kg/桶有几桶？",
        ):
            self.assertIsNone(domain.explain(q), q)

    def test_employee_can_tune_language_only(self):
        for role in ("central", "employee"):
            for selection in ("auto", "fast", "deep"):
                for job in ("erp", "receipt", "page", "catalog", "document", "stop"):
                    self.assertEqual(effort.choose(role, job, "深入", selection), "direct")
                self.assertEqual(effort.choose(role, "layout", "深入", selection), "fast")
        self.assertEqual(effort.choose("employee", "text", "比较两种写法", "fast"), "fast")
        self.assertEqual(effort.choose("employee", "text", "你好", "deep"), "deep")
        self.assertEqual(effort.choose("employee", "text", "比较两种写法"), "deep")
        self.assertEqual(effort.choose("employee", "text", "你好"), "fast")

    def test_no_employee_override_for_review(self):
        for job in ("conflict", "handover", "evidence"):
            self.assertEqual(effort.choose("central", job, selection="fast"), "deep")
            with self.assertRaises(ValueError):
                effort.choose("employee", job)
        for role, job, level in (
            ("admin", "erp", "auto"),
            ("employee", "post", "fast"),
            ("employee", "text", "bypass"),
        ):
            with self.assertRaises(ValueError):
                effort.choose(role, job, selection=level)

    def test_fixed_view_cannot_supply_values_or_override_preferences(self):
        hint = "stock/chart/available"
        view = dict(schema="hestia.view/1", view="chart", metric="available")
        self.assertTrue(effort.valid_view(hint, view))
        for extra in (
            dict(rows=[]),
            dict(code="1"),
            dict(metric="balance"),
            dict(view="table"),
            dict(schema=None),
            dict(user="admin"),
            dict(url="sample"),
            dict(metric="state"),
        ):
            self.assertFalse(effort.valid_view(hint, {**view, **extra}), extra)
        for bad in (
            "stock",
            "stock/chart/price",
            "other/chart/auto",
            "production/table/balance",
            "status/pie/state",
            "stock/chart/auto/owner",
            "",
            True,
        ):
            with self.assertRaises(ValueError):
                effort.layout(bad)

    def test_fixed_reports_allow_valid_choices(self):
        for topic, metrics in effort.METRICS.items():
            for view in ("table", "chart"):
                for metric in metrics:
                    plan = dict(schema="hestia.view/1", view=view, metric=metric)
                    self.assertTrue(effort.valid_view(f"{topic}/{view}/auto", plan))
                    self.assertTrue(effort.valid_view(f"{topic}/{view}/{metric}", plan))
