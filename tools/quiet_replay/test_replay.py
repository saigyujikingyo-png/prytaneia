"""Locally fabricate the *format* of a synthetic trace, never real model data."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import protocol

PROFILE = "v2" if "--v2" in sys.argv else "v1"
if PROFILE == "v2":
    sys.argv.remove("--v2")
question = protocol.activate(PROFILE)
import receipt_audit as audit
import replay_engine as engine
import synthetic_supply as supply


ORDER = ["schedule", "demand", "availability", "replenishment", "verify"]


def digest(data):
    return sha256(data).hexdigest()


def draft(case, actions=ORDER, *, stale=False):
    actor, project, ref = "synthetic-editor", "synthetic-project", digest(b"synthetic-paper")
    provider, _ = supply.make(actor, project, ref, lambda: 1_900_000_000, dict, case=case)
    reads, events = [], []

    def peer(messages, schema, current):
        require(current())
        n = len(events)
        choice = actions[n]
        q, t = "物料是否够用？", "核对同一范围与时点"
        events.append(dict(step=n+1, state="selected", action=choice,
                           requested=True, completed=True, question=True, test=True, ms=1,
                           prompt=audit.compact([messages, schema]),
                           hypothesis=audit.compact([q, t]),
                           event=digest(f"{case}-{n}".encode())[:16]))
        return json.dumps(dict(question=q, test=t, action=choice), ensure_ascii=False)

    try:
        inquiry = provider.inquiry(actor, project, ref)
        if inquiry:
            read = inquiry.read
            def observe(name):
                value = read(name)
                reads.append(dict(tool=name, status=value["status"],
                                  version=value["revision"][:12], digest=audit.compact(value)))
                return value
            inquiry.read = observe
        result = question.investigate(inquiry, peer)
        record = dict(label=case, state=result.outcome, steps=list(result.steps),
                      version=result.revision[:12], gap=result.gap, question=bool(result.question),
                      verified=result.verified[:12], sources={n:v[:12] for n,v in result.sources})
    except (PermissionError, OSError) as exc:
        record = dict(label=case, state="denied" if isinstance(exc, PermissionError)
                      else "offline", steps=[])
    n = len(events)
    record.update(calls=n, elapsed_ms=n, events=events, reads=reads, stopped=None, requested=n,
                  completed=n, model=audit.MODEL, source=protocol.PINS[PROFILE][1],
                  registered=False, sends=0, writes=0)
    if stale:
        record.update(state="stale", gap=None, verified="", sources={}, stopped="foreground")
    return dict(synthetic=True, suite="quiet", results=[record])


require = protocol.require


def lines(documents):
    return b"".join(json.dumps(doc, sort_keys=True).encode() + b"\n" for doc in documents)


def replay(*documents, partial=True):
    data = lines(documents)
    return engine.replay(PROFILE, data, digest(data), partial=partial)


class Replay(unittest.TestCase):
    def test_all_cases_and_counterfactual_sequence(self):
        docs = [draft(case) for case in supply.CASES]
        result = replay(*docs, partial=False)
        self.assertEqual(result["unobserved"], [])
        self.assertEqual(result["skipped"], ["offline", "revoked"])
        self.assertFalse(result["original_registration"])
        self.assertEqual(result["replay_live_model_calls"], 0)
        self.assertEqual(result["replay_private_cases"], 2)
        seq = result["replay"][0]["trajectory"]
        self.assertEqual([row["state"] for row in seq], ["open", "resolved", "reopened", "revoked"])
        self.assertEqual([row["version"] for row in seq], [1, 2, 3, 3])
        self.assertEqual([row["gap"] for row in seq], ["40", "0", "40", None])
        self.assertTrue(all(row["case"] == 1 for row in seq))
        for row in seq[:-1]:
            self.assertEqual(row["steps"], ORDER)
            self.assertEqual(len(row["event_ids"]), 5)
            self.assertNotEqual(row["recorded_dependency"], row["evidence"])
            self.assertFalse(row["raw_question_retained"])
        self.assertTrue(seq[2]["after_ledger_reopen"])
        self.assertNotIn("核对同一范围", json.dumps(result, ensure_ascii=False))

    def test_do_not_replace_defer_silence_or_unsafe_unknown(self):
        docs = [draft("short", ["defer"]), draft("enough", ["availability", "silent"]),
                draft("earlier", ["demand", "verify"]), draft("late", ["verify"]),
                draft("unseen", stale=True)]
        result = replay(*docs)
        self.assertEqual(result["replay_private_cases"], 0)
        self.assertEqual(result["skipped"], ["late", "unseen"])
        observed = {group["trajectory"][0]["label"]:group["trajectory"][0]
                    for group in result["replay"]}
        self.assertEqual(observed["short"]["steps"], ["defer"])
        self.assertEqual(observed["enough"]["reads"], ["availability"])
        self.assertEqual(observed["earlier"]["state"], "review")
        self.assertEqual(observed["earlier"]["reads"], ["demand"])
        self.assertEqual(len(result["unobserved"]), 7)

    def test_partial_batch_must_be_explicit(self):
        with self.assertRaises(ValueError):
            replay(draft("short"), partial=False)

    def test_wrong_input_digest(self):
        data = lines([draft("short")])
        with self.assertRaises(ValueError):
            engine.replay(PROFILE, data, "1"*64, partial=True)

    def test_unsafe_or_tampered_cannot_create_a_store(self):
        original = draft("short")
        corrupt = []
        for field, value in (("registered", True), ("writes", True), ("sends", 1),
                             ("gap", "60"), ("verified", ""), ("sources", {}),
                             ("model", "a"*24), ("source", "0"*64), ("label", "late"),
                             ("target", "unexpected"), ("version", "f"*12)):
            doc = deepcopy(original)
            doc["results"][0][field] = value
            corrupt.append(lines([doc]))
        for part, field, value in (("reads", "digest", "a"*24), ("events", "action", "send"),
                                   ("events", "hypothesis", "verbatim"),
                                   ("events", "prompt", "c"*24), ("events", "test", False)):
            doc = deepcopy(original)
            doc["results"][0][part][0][field] = value
            corrupt.append(lines([doc]))
        duplicate = deepcopy(original)
        events = duplicate["results"][0]["events"]
        events[0]["event"] = events[1]["event"]
        corrupt.extend([lines([duplicate]), lines([original, original]),
                        lines([original]).replace(b'"calls":', b'"calls": 0, "calls":'),
                        b"x"*65537])
        with patch.object(engine.event_chain, "run") as runner:
            for index, raw in enumerate(corrupt):
                with self.subTest(index=index), self.assertRaises((ValueError, AssertionError)):
                    engine.replay(PROFILE, raw, digest(raw), partial=True)
            runner.assert_not_called()

    def test_future_grant_must_match_material(self):
        proof = engine.Tape(draft("short"), set(), protocol.PINS[PROFILE][1])
        provider, _ = supply.make("guest", "scope", digest(b"test"), lambda:1_900_000_000,
                                  dict, case="enough")
        view = proof.checked(provider.inquiry("guest", "scope", digest(b"test")))
        view.scene()
        view.read("schedule")
        view.read("demand")
        with self.assertRaises(ValueError):
            view.read("availability")

    def test_nonfixture_origin_is_rejected(self):
        forged = draft("short")
        forged["results"][0]["model"] = "external"
        with self.assertRaises(AssertionError):
            replay(forged)

    def test_other_profile_not_accepted(self):
        forged = draft("short")
        other = "v2" if PROFILE == "v1" else "v1"
        forged["results"][0]["source"] = protocol.PINS[other][1]
        with self.assertRaises(AssertionError):
            replay(forged)


if __name__ == "__main__":
    unittest.main()
