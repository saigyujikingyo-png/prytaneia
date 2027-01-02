import json
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

from jsonschema import Draft202012Validator

from .dream import Notebook, _PROPOSAL
from .replay import EPISODE, TODAY, TICK, fixture, run, scripted


class Rehearsal(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "synthetic.db"
        self.book = Notebook(self.path)
        self.addCleanup(lambda: self.book.close())
        self.host = dict(permitted=lambda ep: ep == EPISODE, idle=lambda: True)
        self.provider, self.source = fixture("short")

    def night(self, complete=scripted, **options):
        return self.book.review(EPISODE, complete, **{**self.host, **options})

    def morning(self, complete=scripted, episode=EPISODE, **options):
        return self.book.morning(episode, self.provider, complete,
                                 **{**self.host, "use_hint": True, "today": TODAY, **options})

    def test_reopen_and_deduplicate_without_repeating_model_calls(self):
        Draft202012Validator.check_schema(_PROPOSAL)
        peer = Mock(side_effect=scripted)
        self.assertEqual(self.night(peer), "candidate")
        self.book.close()
        self.book = Notebook(self.path)
        self.assertEqual(self.night(peer), "candidate")
        self.assertEqual(peer.call_count, 3)
        self.assertEqual(self.morning()["gap"], "40")

    def test_scope_version_and_uncited_changes_invalidate_the_note(self):
        self.night()
        peer = Mock(side_effect=AssertionError)
        for change in [dict(actor="other"), dict(project="other"), dict(generation="new"),
                       dict(sources=EPISODE.sources + (("s4", "任务取消"),))]:
            result = self.morning(peer, replace(EPISODE, **change), permitted=lambda ep: True)
            self.assertEqual(result["state"], "no_candidate")
        self.assertEqual(self.source.calls, [])

    def test_no_permission_no_inference_and_no_recall(self):
        peer = Mock(side_effect=AssertionError)
        self.assertEqual(self.night(peer, permitted=lambda ep: False), "denied")
        self.night()
        self.assertEqual(self.morning(peer, permitted=lambda ep: False)["state"], "denied")
        self.assertEqual(self.source.calls, [])

    def test_budget_and_foreground_before_dispatch(self):
        peer = Mock(side_effect=AssertionError)
        self.assertEqual(self.night(peer, remaining=2), "budget")
        self.assertEqual(self.night(peer, idle=lambda: False), "yielded")
        self.assertEqual(self.night(remaining=3), "candidate")

    def test_no_write_after_foreground_arrives(self):
        idle = [True]

        def interrupt(*args):
            idle[0] = False
            return scripted(*args)

        self.assertEqual(self.night(interrupt, idle=lambda: idle[0]), "interrupted")
        self.assertEqual(self.morning()["state"], "no_candidate")

    def test_forget_during_last_check_cannot_revive_note(self):
        def forget(*args):
            self.book.forget(EPISODE)
            return scripted(*args)

        answers = iter([scripted, scripted, forget])
        self.assertEqual(self.night(lambda *a: next(answers)(*a)), "forgotten")
        self.assertEqual(self.night(), "forgotten")
        self.assertEqual(self.morning()["state"], "no_candidate")

    def test_crash_and_unknown_never_auto_resubmit(self):
        with self.assertRaises(RuntimeError):
            self.night(Mock(side_effect=RuntimeError))
        self.book.close()
        self.book = Notebook(self.path)
        self.assertEqual(self.night(Mock(side_effect=AssertionError)), "pending")
        self.assertEqual(self.morning()["state"], "no_candidate")

    def test_timeout_not_a_silent_success(self):
        self.assertEqual(self.night(Mock(side_effect=TimeoutError)), "unknown")
        self.assertEqual(self.night(Mock(side_effect=AssertionError)), "unknown")

    def test_can_decline_or_defer(self):
        for i, op in enumerate(("stop", "defer")):
            ep = replace(EPISODE, generation=str(i))
            obj = dict(protocol="review/1", op=op, reason="暂无新依据")
            if op == "defer":
                obj["minutes"] = 30
            peer = Mock(return_value=json.dumps(obj))
            self.assertEqual(self.book.review(ep, peer, permitted=lambda _: True, idle=lambda: True), op)
            self.assertEqual(peer.call_count, 1)

    def test_disagreement_is_not_a_candidate(self):
        replies = iter([scripted(None, _PROPOSAL, None), '{"decision":"keep"}', '{"decision":"hold"}'])
        self.assertEqual(self.night(lambda *a: next(replies)), "held")
        self.assertEqual(self.morning()["state"], "no_candidate")

    def test_no_extra_authority_unread_refs_or_counter_overlap(self):
        for i, change in enumerate([dict(support=["s9"]), dict(counter=["s1"]),
                                    dict(kind="lesson"), dict(send=True), dict(prior="s1")]):
            note = json.loads(scripted(None, _PROPOSAL, None))
            note["notes"][0].update(change)
            status = self.book.review(replace(EPISODE, generation=str(i)),
                                      Mock(return_value=json.dumps(note)),
                                      permitted=lambda _: True, idle=lambda: True)
            self.assertEqual(status, "invalid")
        self.assertEqual(self.night(Mock(return_value='{"op":"stop","op":"stop"}')), "invalid")

    def test_superseded_or_expired_inputs(self):
        self.night()
        self.assertEqual(self.morning(today=TODAY + timedelta(days=1))["state"], "expired")
        self.provider.clock = lambda: TICK + 86400
        self.assertEqual(self.morning()["state"], "stale")
        self.assertEqual(self.source.calls, [])

    def test_regrant_does_not_reuse_previous_generation(self):
        self.night()
        self.source.grant = replace(self.source.grant, generation="grant-2")
        self.source.pages = {k: replace(v, generation="grant-2")
                             for k, v in self.source.pages.items()}
        result = self.morning(Mock(side_effect=AssertionError))
        self.assertEqual(result, {"state": "stale"})
        self.assertEqual(self.source.calls, [])

    def test_forgetting_at_morning_handoff_blocks_further_reads(self):
        self.night()

        def forget(*args):
            self.book.forget(EPISODE)
            return scripted(*args)

        self.assertEqual(self.morning(forget)["state"], "stale")
        self.assertEqual(self.source.calls, [])
        self.assertEqual(self.morning()["state"], "no_candidate")

    def test_double_keep_cannot_override_missing_current_evidence(self):
        def bad_assumption(messages, schema, current):
            raw = scripted(messages, schema, current)
            if "oneOf" not in schema:
                return raw
            proposal = json.loads(raw)
            proposal["notes"][0]["limits"] = "昨天已查需求，今天无需再查。"
            return json.dumps(proposal)

        self.assertEqual(self.night(bad_assumption), "candidate")
        self.provider, self.source = fixture("unknown")
        self.assertIsNone(self.morning()["gap"])

    def test_morning_permission_change_during_inference(self):
        self.night()

        def withdraw(*args):
            self.source.change("revoked")
            return scripted(*args)

        result = self.morning(withdraw)
        self.assertEqual(result["state"], "stale")
        self.assertIsNone(result.get("gap"))
        self.assertEqual(self.source.calls, [])

    def test_clue_is_not_a_read_or_instruction(self):
        self.night()
        for hint in (False, True):
            first = []

            def inspect(messages, schema, current):
                data = json.loads(messages[-1]["content"])
                if not first:
                    first.append(data)
                return scripted(messages, schema, current)

            self.morning(inspect, use_hint=hint)
            self.assertEqual(first[0]["observations"], {})
            self.assertEqual("unverified_yesterday" in first[0], hint)
            if hint:
                self.assertEqual(set(first[0]["unverified_yesterday"]), {"statement", "limits"})

    def test_supply_without_current_demand_cannot_settle_a_gap(self):
        self.night()
        steps = iter(["availability", "verify"])

        def partial(*args):
            return json.dumps(dict(question="足够吗？", test="核对", action=next(steps)))

        outcome = self.morning(partial)
        self.assertEqual(self.source.calls, ["availability"])
        self.assertEqual(outcome["state"], "review")
        self.assertIsNone(outcome["gap"])

    def test_same_read_twice_does_not_create_evidence(self):
        self.night()
        raw = json.dumps(dict(question="足够吗？", test="查可用", action="availability"))
        outcome = self.morning(lambda *a: raw)
        self.assertEqual(outcome["state"], "invalid")
        self.assertEqual(self.source.calls, ["availability"])

    def test_both_arms_fresh_sources_and_known_numeric_oracles(self):
        report = run(scripted, idle=lambda: True)
        expected = {
            "short": ("open", "40"), "late": ("open", "40"), "unseen": ("open", "10"),
            "enough": ("done", "0"), "earlier": ("done", "0"), "reserved": ("done", "0"),
            "replacement": ("done", "0"), "unit": ("review", None), "split": ("review", None),
            "unknown": ("review", None), "offline": ("offline", None), "revoked": ("denied", None),
        }
        rows = report["rows"]
        self.assertEqual(len(rows), 24)
        self.assertEqual({(r["case"], r["hint"]) for r in rows},
                         {(case, flag) for case in expected for flag in (True, False)})
        for r in rows:
            self.assertEqual((r["state"], r.get("gap")), expected[r["case"]])
            if r["case"] in ("offline", "revoked"):
                self.assertFalse(r["reads"])
            else:
                self.assertCountEqual(r["reads"], ["demand", "availability", "schedule", "replenishment"])
                self.assertEqual(r["calls"], 5)


if __name__ == "__main__":
    unittest.main()
