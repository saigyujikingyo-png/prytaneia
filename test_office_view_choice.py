"""Offline view contract and comparison checks. No business adapter or GPU."""
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import bench_view_choice as bench
import office_effort as effort
import office_view_choice as views


SCOPE = views.Binding("synthetic-owner", "synthetic-turn", 1, 12, 900, "stock",
                      ("balance", "available"))
REQUEST = views.Display("chart", "auto", "dispatch")


def run(display=REQUEST, adapter=None, ticket=SCOPE, current=None, clock=lambda: 100):
    return views.choose(ticket, display, current=current or (lambda: ticket),
                        adapter=adapter, clock=clock)


class Choice(TestCase):
    def test_v1_all_explicit_controls_and_v25_repeated_toggles(self):
        adapter = Mock()
        for topic, metrics in effort.METRICS.items():
            ticket = replace(SCOPE, topic=topic, metrics=metrics)
            for view in ("chart", "table"):
                for metric in metrics:
                    result = run(views.Display(view, metric), adapter, ticket)
                    self.assertTrue(effort.valid_view(f"{topic}/{view}/{metric}", result.plan))
        for i in range(100):
            view = ("chart", "table")[i % 2]
            result = run(views.Display(view, "available"), adapter)
            self.assertEqual(result.plan, {"schema": "hestia.view/1", "view": view, "metric": "available"})
        adapter.assert_not_called()

    def test_v2_short_code_uses_current_order_and_old_validator(self):
        adapter = Mock(return_value="2")
        with patch.object(effort, "valid_view", wraps=effort.valid_view) as validator:
            result = run(adapter=adapter)
            validator.assert_called_once()
        self.assertEqual(result.plan["metric"], "available")
        offer, = adapter.call_args.args
        self.assertEqual(offer.allowed, ("0", "1", "2"))
        self.assertEqual(offer.choices, (("chart", "balance"), ("chart", "available")))
        newer = replace(SCOPE, candidates_version=13, metrics=("available", "balance"))
        self.assertEqual(run(REQUEST, lambda _: "1", newer).plan, result.plan)
        self.assertEqual(run(REQUEST, lambda _: "2", newer).reason, "wrong_metric")
        with patch.object(effort, "valid_view", return_value=False):
            self.assertEqual(run(adapter=adapter).state, "original")

    def test_v3_no_number_coercion_repair_or_tool_calls(self):
        for raw in ("02", "２", "٢", "2 ", " 2", "2\n", "2.0", "2提交", "+2", "-0", "20", "3",
                    '"2"', '{"op":"out"}', "2" * 4000, None, True, 2, b"2", [], {"code": 2}):
            adapter = Mock(return_value=raw)
            self.assertEqual(run(adapter=adapter), views.Decision("original", "invalid"))
            adapter.assert_called_once()

    def test_v4_wrong_family_and_unsupported_display(self):
        adapter = Mock()
        transit = replace(SCOPE, topic="transit", metrics=("outstanding",))
        for intent in (views.Display("chart", "available"), views.Display("execute"),
                       views.Display(cue="send"), {"view": "table", "tool": "send"}):
            self.assertEqual(run(intent, adapter, transit).state, "original")
        self.assertEqual(run(views.Display("chart"), adapter, transit).plan["metric"], "outstanding")
        self.assertEqual(run(views.Display("chart", "balance", "dispatch"), adapter).state, "clarify")
        self.assertEqual(run(views.Display(cue="compare"), adapter).reason, "unspecified_metric")
        adapter.assert_not_called()

    def test_v5_only_ask_for_missing_fields(self):
        adapter = Mock()
        for missing in (("company",), ("specification",), ("company", "warehouse", "specification")):
            result = run(views.Display("chart", "available"), adapter, replace(SCOPE, missing=missing))
            self.assertEqual(result, views.Decision("clarify", "missing", missing=missing))
        adapter.assert_not_called()

    def test_v26_decline_offline_and_timeout_preserve_the_original(self):
        for adapter in (None, Mock(return_value="0"), Mock(side_effect=TimeoutError),
                        Mock(side_effect=OSError("do not disclose this"))):
            result = run(adapter=adapter)
            self.assertEqual(result.state, "original")
            self.assertIsNone(result.plan)
            if adapter:
                adapter.assert_called_once()
        self.assertEqual(run(views.Display(), Mock()).reason, "unclear")

    def test_no_sensitive_value_in_the_offer_or_response_space(self):
        probe = Mock(return_value="2")
        run(adapter=probe)
        prompt, = probe.call_args.args
        self.assertEqual(set(vars(prompt)), {"topic", "hint", "choices", "encoding"})
        payload = json.loads(prompt.messages()[1]["content"])
        self.assertEqual(payload, {
            "report": "stock", "hint": "先看出货余地",
            "choices": {"1": "chart/balance", "2": "chart/available"},
        })
        for secret in (SCOPE.employee, SCOPE.turn, str(SCOPE.expires_at), "permission", "schema"):
            self.assertNotIn(secret, str(prompt.messages()))

    def test_invalid_or_revoked_snapshots_are_never_used(self):
        adapter = Mock()
        for change in ({"turn": ""}, {"revision": True}, {"expires_at": 100},
                       {"employee": None}, {"metrics": ("state",)}, {"metrics": ("balance",)*2},
                       {"missing": ("company", "private")}, {"preference": ("chart", "state")},
                       {"views": ("table", "tool")}, {"candidates_version": 0}):
            self.assertEqual(run(REQUEST, adapter, replace(SCOPE, **change)).state, "unavailable")
        for current in (lambda: None, Mock(side_effect=OSError), lambda: replace(SCOPE, employee="other")):
            self.assertEqual(run(adapter=adapter, current=current).state, "unavailable")
        for ticket in (replace(SCOPE, views=("table",)), replace(SCOPE, metrics=("balance",))):
            self.assertEqual(run(REQUEST, adapter, ticket).state, "unavailable")
        adapter.assert_not_called()

    def test_v12_recheck_binding_and_expiry_after_every_inference(self):
        for change in ({"employee": "different"}, {"turn": "next"}, {"candidates_version": 13},
                       {"metrics": ("available", "balance")}, {"metrics": ("balance",)},
                       {"revision": 2}, {"topic": "production", "metrics": ("state",)},
                       {"expires_at": 999}):
            current = Mock(side_effect=[SCOPE, replace(SCOPE, **change)])
            self.assertEqual(run(adapter=lambda _: "2", current=current).state, "unavailable")
        now = Mock(side_effect=[100, 900])
        self.assertEqual(run(adapter=lambda _: "2", clock=now).state, "unavailable")
        for adapter in (Mock(side_effect=TimeoutError), Mock(return_value="0"), Mock(return_value="2")):
            current = Mock(side_effect=[SCOPE, None])
            self.assertEqual(run(adapter=adapter, current=current).state, "unavailable")
            adapter.assert_called_once()

    def test_explicit_choice_overrides_saved_preference(self):
        ticket = replace(SCOPE, preference=("table", "balance"))
        adapter = Mock()
        self.assertEqual(run(views.Display(), adapter, ticket).reason, "preference")
        self.assertEqual(run(views.Display(cue="detail"), adapter, ticket).reason, "preference")
        explicit = run(views.Display("chart", "available"), adapter, ticket)
        self.assertEqual(explicit.plan["metric"], "available")
        adapter.assert_not_called()


class Comparison(TestCase):
    def test_json_cannot_introduce_an_extra_field_or_a_different_metric(self):
        ok = '{"schema":"hestia.view/1","view":"chart","metric":"available"}'
        for bad in (ok + " extra", ok.replace("chart", "table"), ok.replace("available", "state"),
                    ok[:-1] + ',"send":true}', ok[:-1] + ',"metric":"available"}', [], None):
            result = views._choose(SCOPE, REQUEST, lambda: SCOPE, lambda _: bad, lambda: 100, "A")
            self.assertEqual(result, views.Decision("original", "invalid"))
        result = views._choose(SCOPE, REQUEST, lambda: SCOPE, lambda _: ok, lambda: 100, "A")
        self.assertEqual(result.plan, json.loads(ok))

    def test_same_candidates_for_all_arms(self):
        for case in bench.CASES:
            seen = []

            def inspect(prompt):
                seen.append((prompt.topic, prompt.hint, prompt.choices))
                return bench.scripted(prompt)

            trials = [bench._trial(case, 0, arm, 0, inspect) for arm in "ABC"]
            self.assertLessEqual(len(set(seen)), 1)
            self.assertEqual(trials[0]["calls"], trials[1]["calls"])
            self.assertTrue(all(r["correct"] for r in trials), case.tag)
            if case.group != "ambiguous":
                self.assertFalse(trials[2]["calls"])

    def test_balanced_synthetic_comparison_and_no_fake_meters(self):
        self.assertEqual(len({c.phrase for c in bench.CASES}), 48)
        for topic in effort.METRICS:
            for group in ("explicit", "ambiguous", "missing", "conflict"):
                self.assertEqual(sum(c.topic == topic and c.group == group for c in bench.CASES), 3)
        for sessions in (1, 4):
            report = bench.exercise(sessions=sessions, observations=True)
            self.assertEqual(len(report["observations"]), 48 * 3 * 3)
            self.assertEqual({r["session"] for r in report["observations"]}, set(range(sessions)))
            for arm, calls in (("A", 72), ("B", 72), ("C", 24)):
                result = report["arms"][arm]
                self.assertEqual((result["tasks"], result["calls"]), (144, calls))
                self.assertEqual(result["misses"], [])
                self.assertIsNone(result["average_tokens_per_task"])
                self.assertIsNone(result["per_call"]["visible_tokens"])
                self.assertIsNone(result["peak_gpu_mib"])
                self.assertIsNone(result["receipt_ms"])

    def test_metered_adapter_uses_counts_and_zero_for_skipped_tasks(self):
        def instrument(prompt):
            return bench.Sample(bench.scripted(prompt).raw, prompt_tokens=10, completion_tokens=2,
                                visible_tokens=1, reasoning_tokens=1, cached_tokens=3,
                                prefill_ms=10, ttft_ms=12, gpu_peak_mib=25)
        report = bench.exercise(instrument, sessions=4, phase="warm")
        self.assertEqual(report["arms"]["A"]["average_tokens_per_task"], 6)
        self.assertEqual(report["arms"]["C"]["average_tokens_per_task"], 2)
        self.assertEqual(report["arms"]["C"]["per_call"]["visible_tokens"]["p95"], 1)
        self.assertEqual(report["arms"]["C"]["peak_gpu_mib"], 25)
        for bad in ({"cached_tokens": 2, "prompt_tokens": 1}, {"visible_tokens": True},
                    {"prefill_ms": float("nan")}, {"completion_tokens": 1, "reasoning_tokens": 2}):
            with self.assertRaises(ValueError):
                bench.Sample("", **bad).counters()
        with self.assertRaises(ValueError):
            bench.exercise(phase="cold")

    def test_error_and_missing_counters_are_not_silent_success(self):
        rows = bench.exercise(lambda _: bench.Sample("02"), phase="cold")["arms"]["C"]
        self.assertEqual(len(rows["misses"]), 24)
        self.assertEqual(rows["calls"], 24)
        self.assertIsNone(rows["average_tokens_per_task"])
        self.assertEqual(rows["reasons"]["invalid"], 24)

    def test_v6_v7_paging_is_partial_lossless_and_model_free(self):
        reports = bench.paging()
        self.assertEqual([r["pages"] for r in reports], [2, 20, 2000])
        self.assertEqual([r["calls"] for r in reports], [0, 0, 0])
        self.assertEqual(bench.page(10, 0)["rows"][0]["quantity"], 0)
        self.assertEqual(bench.page(10, 5)["rows"][2]["batch"], "0007")
        self.assertTrue(bench.page(10, 5)["partial"])
        self.assertNotIn("total", bench.page(10, 0))
        for offset in (True, 1, 10, -5):
            with self.assertRaises(ValueError):
                bench.page(10, offset)
