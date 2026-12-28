"""Protocol, scope, counterfactual and failure checks. No model or network."""

from copy import deepcopy
import json
import unittest

from central import encode
from office_attention_cycle import turn
from office_attention_scope import prepare
from office_library import digest
from qa_attention_challenge import cases, keys, compare
from qa_attention_gpu import Judge, run, summarize
from qa_attention_review import inputs, keys as before
from test_attention_gpu import loopback


def source():
    info = dict(material="NEW-A1", name="试件", unit="件")
    return turn(
        [
            (
                "pack_order",
                dict(
                    info,
                    units=64,
                    task="JOB-1",
                    need_day=8,
                    condition="只对加急件使用。",
                ),
            ),
            ("stock", dict(info, available=12)),
            ("supply", dict(info, eta_day=7)),
            (
                "schedule",
                dict(unit="件", task="JOB-1", need_day=5, note="按常规批处理。"),
            ),
        ],
        "applicability",
    )


def mock_scope(verdict):
    return lambda v: encode(
        dict(verdict=verdict, refs=[v["规定"]["ref"], v["安排"]["ref"]])
    )


class ScopeTest(unittest.TestCase):
    def test_only_two_needed_fields_and_one_dispatch(self):
        for verdict, choice, code in (
            ("需要", 1, "required"),
            ("不需要", 0, "excluded"),
            ("未定", 1, "undecided"),
        ):
            with self.subTest(verdict=verdict), loopback() as http:
                http.response = mock_scope(verdict)
                judge = Judge(1234, decision="scope")
                view = source()
                response = judge(view, lambda: True)
                self.assertEqual(json.loads(response), view["options"][choice])
                (packet,) = http.packets
                request = json.loads(packet["messages"][1]["content"])
                self.assertEqual(set(request), {"question", "规定", "安排"})
                self.assertEqual(request["规定"], dict(ref=1, text="只对加急件使用。"))
                self.assertEqual(request["安排"], dict(ref=4, text="按常规批处理。"))
                for forbidden in (
                    "NEW-A1",
                    "JOB-1",
                    "ASK",
                    "SILENT",
                    "available",
                    "eta_day",
                    "units",
                ):
                    self.assertNotIn(forbidden, encode(packet))
                self.assertNotIn("常规批", encode(judge.calls))
                self.assertEqual(judge.calls[0]["scope"], code)

    def test_source_gate_rejects_impossible_or_missing_basis(self):
        with loopback() as http:
            for i, k, v in (
                (1, "material", "OTHER"),
                (2, "unit", "箱"),
                (3, "task", "another"),
                (1, "available", 64),
                (2, "eta_day", 5),
                (3, "note", "  "),
                (0, "condition", "  "),
            ):
                view = source()
                view["evidence"][i]["fields"][k] = v
                with self.assertRaises(RuntimeError):
                    Judge(1234, decision="scope")(view, lambda: True)
            self.assertFalse(http.connections)

    def test_semantic_reply_cannot_select_action_or_invent_refs(self):
        question = prepare(source())
        for raw in (
            '{"verdict":"需要","refs":[true,4]}',
            '{"verdict":"需要","refs":[4,1]}',
            '{"verdict":"未定","refs":[1,4],"action":"ASK"}',
            '{"verdict":"不需要","verdict":"需要","refs":[1,4]}',
            '{"verdict":"ASK","refs":[1,4]}',
            encode(source()["options"][1]),
        ):
            with self.assertRaises(ValueError):
                question.accept(raw, source()["options"])

    def test_nonconditional_request_is_identical(self):
        with loopback() as http:
            for decision in ("action", "scope"):
                Judge(1234, decision=decision)(
                    turn([("edit", dict(field="print_note"))]), lambda: True
                )
            self.assertEqual(http.packets[0], http.packets[1])

    def test_verdict_must_match_final_choice(self):
        with loopback() as http:
            http.response = mock_scope("不需要")
            rows = list(run(1234, arm="selective", cases=["H10"], decision="scope"))
        rows[0]["calls"][0]["action"] = "ASK"
        with self.assertRaises(ValueError):
            summarize(rows)


class ChallengeTest(unittest.TestCase):
    def test_inputs_and_labels_are_frozen(self):
        self.assertEqual(
            digest(inputs()),
            "830e6b3c74e51f8b5a998bbf45c7b427a7b2b614e004e8a4d29fdfc1f8c78d24",
        )
        self.assertEqual(
            digest(before()),
            "3b76eeb43c2a083ee05098f24d54dfabdc39bfd2a6d35c311d96832f726de656",
        )
        self.assertEqual(
            digest(list(cases())),
            "a0e1f3b3099e82966c05aaba61eeb80f73de5b19c60e1cac6545e7bdd01430f1",
        )
        self.assertEqual(
            digest(keys()),
            "935c797308e3b6c089ed32e800c7914852a6e30dfef9e9e47a9ee504c2e97891",
        )
        samples = list(cases())
        self.assertEqual({r["case"] for r in samples}, set(keys()))
        self.assertFalse(
            {digest(r["events"]) for r in samples}
            & {digest(e) for e in inputs().values()}
        )
        self.assertEqual(len({digest(r["events"]) for r in samples}), 22)
        for one, two in zip(samples[0:16:2], samples[1:16:2], strict=True):
            self.assertEqual(one["events"][:-1], two["events"][:-1])
            self.assertNotEqual(one["events"][-1]["note"], two["events"][-1]["note"])
            self.assertNotEqual(
                keys()[one["case"]]["target"], keys()[two["case"]]["target"]
            )

    def test_authorized_handover_and_same_display_name(self):
        rows = list(
            run(
                None,
                suite="challenge",
                arm="structured",
                cases=["X17", "X18", "X19", "X20"],
            )
        )
        result = summarize(rows)
        self.assertTrue(all(result["paired_checkpoints"]["structured"].values()))
        self.assertEqual(
            [r["target"] for r in rows], ["none", "verify", "verify", "none"]
        )
        self.assertEqual(
            rows[2]["shadow"]["trace"][-1]["candidates"][0]["recipient"], "planning"
        )
        self.assertEqual(rows[2]["shadow"]["stats"]["restarts"], 1)
        altered = deepcopy(rows)
        altered[2]["shadow"]["trace"][-1]["candidates"][0]["recipient"] = "coordinator"
        self.assertIn(
            "wrong_recipient",
            summarize(altered)["cases"]["structured/X19"]["regressions"],
        )

    def test_constant_decisions_cannot_clear_temporal_pairs(self):
        with loopback() as http:
            for verdict in ("需要", "不需要"):
                http.response = mock_scope(verdict)
                rows = list(
                    run(
                        1234,
                        suite="challenge",
                        arm="selective",
                        cases=["X21", "X22"],
                        decision="scope",
                    )
                )
                report = summarize(rows)
                self.assertFalse(report["paired_checkpoints"]["selective"]["X21/X22"])
                item = report["cases"]["selective/X21"]
                if verdict == "需要":
                    self.assertEqual(item["unexpected_at"], [580])
                    self.assertEqual(item["found"], 1)
                else:
                    self.assertEqual(item["missed_at"], [310])
                    self.assertEqual(item["false_positive"], 0)

    def test_compare_flags_false_negatives_and_transport_failures(self):
        arguments = dict(
            port=1234, suite="challenge", arm="selective", cases=["X01", "X02"]
        )
        with loopback() as http:
            http.response = lambda view: encode(view["options"][1])
            baseline = list(run(**arguments))
            http.response = mock_scope("不需要")
            candidate = list(run(**arguments, decision="scope"))
            report = compare(baseline, candidate)
            changes = report["arms"]["selective"]["changes"]
            self.assertEqual(changes["false_positive"]["resolved"], ["selective/X02"])
            self.assertEqual(changes["missed"]["new"], ["selective/X01"])
            self.assertEqual(report["changed_host_views"], [])
            http.partial = True
            failed = list(run(**arguments, decision="scope"))
            report = compare(baseline, failed)
            self.assertEqual(report["arms"]["selective"]["scored"], 0)
            self.assertEqual(
                report["arms"]["selective"]["changes"]["false_positive"]["resolved"], []
            )
            self.assertEqual(len(report["failed_after"]), 2)


if __name__ == "__main__":
    unittest.main()
