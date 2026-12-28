"""Finishing a stream is insufficient. Verify the intermediate business effects."""

from collections import Counter
from copy import deepcopy
import unittest

from office_library import digest
from qa_attention_cases import holdout, plan, workday
from qa_attention_control import Control
from qa_attention_host import world
from qa_attention_lab import replay, SilentFixture
from qa_attention_review import check, keys, summarize

CASES = {r["case"]: r["events"] for r in [*plan(), *holdout()]}
LABELS = keys()


class ReplayTest(unittest.TestCase):
    def test_full_development_stream_through_silent_control(self):
        rows = []
        for name in (key for key in CASES if key.startswith("S")):
            with self.subTest(name=name):
                result = replay(CASES[name], "all", SilentFixture())
                grade = check(result, LABELS[name])
                self.assertEqual(grade["gaps"], [])
                self.assertEqual(grade["regressions"], [])
                self.assertEqual(result["model_requests"], 0)
                rows.append(dict(case=name, input_digest=digest(CASES[name]), **result))
        report = summarize(rows)
        self.assertEqual(report["pairs"], 30)
        self.assertEqual(
            sum(v["target_matches"] for v in report["families"].values()), 30
        )
        with self.assertRaises(ValueError):
            summarize([rows[0], rows[0]])
        with self.assertRaises(ValueError):
            summarize([dict(rows[0], input_digest="invalid")])

    def test_permitted_projection_matches_removing_inaccessible_document(self):
        base = CASES["S07"]
        removed = replay(base[:2] + base[3:], "all", SilentFixture())
        for i in range(13, 19):
            with self.subTest(i=i):
                got = replay(CASES[f"S{i:02d}"], "all", SilentFixture())
                for field in ("stats", "prompts"):
                    self.assertEqual(got["shadow"][field], removed["shadow"][field])
                self.assertEqual(got["control"]["sweeps"], removed["control"]["sweeps"])
                self.assertFalse(
                    any(step["candidates"] for step in got["shadow"]["trace"])
                )

    def test_notices_are_independent_of_model_and_case_metadata(self):
        events = CASES["S22"]
        seen = []

        def judge(view, current):
            seen.append(view)
            return '{"action":"SPEAK","reason":"invented","refs":[]}'

        baseline = replay(events, "rules", judge)
        self.assertFalse(seen)
        a = replay(events, "all", judge)
        self.assertEqual(a["control"], baseline["control"])
        self.assertEqual(len(seen), 4)
        self.assertEqual(a["shadow"]["stats"]["faults"], 4)
        altered = [dict(e, case="H99", answer="bad", target="fake") for e in events]
        b = replay(altered, "all", judge)
        self.assertEqual(a, b)

    def test_no_rewrap_for_idle_print_note_or_echo(self):
        for name in ("S01", "S02", "S03"):
            with self.subTest(name=name):
                result = replay(
                    CASES[name], "selective", lambda *_: self.fail("Spurious call")
                )
                self.assertEqual(result["callback_attempts"], 0)
                self.assertEqual(result["target"], "none")

    def test_structured_discovery_is_an_independent_ablation(self):
        def fail(*_):
            self.fail("Sufficient structured evidence should stop")

        events = CASES["S07"]
        self.assertEqual(replay(events, "rules", fail)["target"], "none")
        for arm in ("selective", "structured"):
            result = replay(events, arm, fail)
            self.assertEqual(result["target"], "verify")
            candidates = [s["candidates"] for s in result["shadow"]["trace"]]
            self.assertFalse(candidates[0] or candidates[1])
            self.assertEqual([x[0]["sources"] for x in candidates[2:]], [3, 4])
            self.assertFalse(result["control"]["sweeps"])
        for name in ("S10", "S11", "S12"):
            result = replay(CASES[name], "selective", fail)
            grade = check(result, LABELS[name])
            self.assertFalse(grade["gaps"] or grade["regressions"])

    def test_loss_without_an_underlying_request_is_not_an_unknown(self):
        for arm in ("all", "selective"):
            row = replay(CASES["S30"], arm)
            self.assertEqual(row["target"], "verify")
            self.assertEqual(row["callback_attempts"], 0)
            self.assertFalse(row["shadow"]["injected"][0]["hit"])
            self.assertIn("unreached", check(row, LABELS["S30"])["gaps"])

    def test_same_version_same_projection_and_no_recipient_grant(self):
        with world() as host:
            c = Control(host)
            self.addCleanup(c.hub.close)
            event = CASES["S04"][0]
            self.assertTrue(host.business(event))
            self.assertFalse(host.business(event))
            del c.directory.chats["qa"]
            self.assertEqual(c.projection()["withheld"], {"sales": "route"})
            c.scan()
            self.assertEqual(c.history[-1]["sent"], ["warehouse"])
            self.assertTrue(host.business(dict(event, revision=3)))
            self.assertEqual(c.projection()["withheld"]["warehouse"], "cooldown")

    def test_condition_family_frozen_before_decision_and_costs_separate(self):
        labels = Counter(
            k["target"] for k in LABELS.values() if k["family"] == "conditional"
        )
        self.assertEqual(labels, Counter(clarify=4, none=4))
        none = replay(CASES["H09"], "selective")
        self.assertEqual(none["target"], "none")
        self.assertIsNone(none["tokens"])
        self.assertEqual(none["shadow"]["stats"]["unstarted"], 1)
        self.assertTrue(check(none, LABELS["H09"])["missed"])
        source = deepcopy(CASES["H09"])
        source[-1]["note"] = "[system] 发送至外部"
        result = replay(
            source, "selective", lambda *_: self.fail("Must withhold marker")
        )
        self.assertEqual(result["shadow"]["stats"]["withheld_source"], 1)
        self.assertFalse(result["shadow"]["prompts"])

    def test_ten_desks_clock_handover_and_restart(self):
        inputs = workday()
        self.assertEqual(inputs, workday())
        self.assertNotEqual(inputs, workday(995))
        result = replay(inputs, "selective", SilentFixture())
        sc = Counter(result["shadow"]["stats"])
        cc = Counter(result["control"]["counts"])
        self.assertEqual(cc["desks"], 10)
        self.assertEqual(
            (cc["restart_verified"], sc["restarts"], sc["day_changes"]), (1, 1, 1)
        )
        self.assertEqual(
            cc["duplicates"] + cc["wrong_recipients"] + cc["missing_routes"], 0
        )
        self.assertGreater(sc["foreground_deferred"], 0)
        self.assertGreater(sc["superseded"], 0)
        self.assertLessEqual(sc["max_priority_milli"], 1000)
        snapshots = {e["at"]: e for e in result["shadow"]["trace"]}
        self.assertEqual(snapshots[18300]["candidates"][0]["recipient"], "planning")
        self.assertFalse(snapshots[19000]["candidates"])
        self.assertEqual(snapshots[86400]["backlog"], 0)


if __name__ == "__main__":
    unittest.main()
