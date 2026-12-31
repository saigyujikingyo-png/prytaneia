"""Replay only recorded choices against fresh, synthetic evidence.

Require a digest obtained separately from a trusted receipt. A digest checks
byte identity. It is not a signature, a proof of model origin or a business grant.
Original prompt and hypothesis text never enter this file or the local ledger.
"""
from hashlib import sha256
import json
import re

import event_chain
import office_inquiry as inquiry
from clock_runtime import require
from protocol import PINS, activate
import receipt_audit as audit


TIMELINE = ("short", "earlier", "late")
REPLAYABLE = {"open", "done", "review", "defer", "silent"}


def _same_material(actual, expected):
    """A separate synthetic QA grant produces its own revision. Match all else."""
    require(actual == {**expected, "revision": actual["revision"]},
            "Unexpected material or expiry in replay")


class CheckedView:
    """Verify each read before it can influence the next step or registration."""

    def __init__(self, view, tape):
        self.view = view
        self.tape = tape
        self.n = 0

    def valid(self):
        return self.view.valid()

    def scene(self):
        result = self.view.scene()
        if self.n == 0:
            _same_material(result, self.tape.scene)
        return result

    def read(self, name):
        require(self.n < len(self.tape.reads) and name == self.tape.reads[self.n])
        value = self.view.read(name)
        _same_material(value, self.tape.observed[name])
        self.n += 1
        return value

    def verify(self, readings):
        require(self.tape.steps[-1] == "verify" and tuple(readings) == self.tape.reads)
        facts = self.view.verify(readings)
        require(facts["state"] == self.tape.state and facts.get("gap") == self.tape.gap)
        if facts["state"] in ("open", "done"):
            require(self.tape.summary["grade"] == "checked")
        return facts


class Tape:
    def __init__(self, doc, seen, source):
        summary, self.scene, self.observed = audit.inspect(doc, seen, source)
        self.summary = summary
        self.state = summary["state"]
        self.label = summary["label"]
        self.gap = summary["gap"]
        self.steps = summary["steps"]
        self.reads = tuple(summary["reads"])
        d, = doc["results"]
        self.events = d["events"]
        self.i = 0
        self.previous = None
        if self.state in REPLAYABLE:
            require(self.scene and len(self.events) == len(self.steps) > 0)
            require(all(event["state"] == "selected" for event in self.events))
            require(len(self.events) == d["completed"] == d["requested"])
            require(tuple(self.observed) == self.reads)
        if self.state in ("done", "open"):
            require(summary["grade"] == "checked")

    def checked(self, view):
        return CheckedView(view, self)

    def select(self, messages, schema, current):
        # Match every visible observation in the original order. The actual
        # question/test text was not recorded, so only the first input digest
        # can be reproduced. All later previous fields are marked placeholders.
        i = self.i
        require(current() is True and i < len(self.events))
        event = self.events[i]
        viewed = {name: self.observed[name] for name in self.reads[:i]}
        tools = {k: v for k, v in inquiry.TOOLS.items() if k not in viewed}
        require(messages == inquiry._prompt(self.scene, self.previous, viewed, tools))
        require(schema == inquiry._schema([*tools, "verify", "defer", "silent"]))
        if i == 0:
            require(audit.compact([messages, schema]) == event["prompt"])
        action = event["action"]
        require(action == self.steps[i] and action in schema["properties"]["action"]["enum"])
        marker = event["hypothesis"]
        self.previous = {
            "question": ("合成回放疑点摘要" + marker) if event["question"] else "",
            "test": "原核实方法未留文字，仅有联合摘要" if event["test"] else "",
        }
        self.i += 1
        return json.dumps({**self.previous, "action": action}, ensure_ascii=False)

    def accept(self, row):
        require(self.i == len(self.events) and row["label"] == self.label)
        require(row["steps"] == self.steps and tuple(row["reads"]) == self.reads)
        require(row["state"] in {"open": {"open", "reopened"},
                                  "done": {"resolved", "covered"}}.get(self.state, {self.state}))
        # A covered scene without a preceding issue does not preserve a gap.
        require(row["gap"] == (None if row["state"] == "covered" else self.gap))
        if self.state != "open" and row["state"] != "resolved":
            require(row["case"] is None)
        row["recorded_dependency"] = self.scene["revision"][:12]
        row["method_reference"] = self.events[-1]["hypothesis"]
        row["action_trace"] = audit.compact(self.events)
        row["event_ids"] = [e["event"] for e in self.events if "event" in e]
        row["raw_question_retained"] = False


class Peer:
    """One finite, already validated stream. No solver or fallback."""
    def use(self, tape):
        require(tape.i == 0)
        self.tape = tape

    def __call__(self, messages, schema, current):
        return self.tape.select(messages, schema, current)


def _bad_number(_):
    raise ValueError("Non-finite data")


def replay(profile, data, expected, *, partial=False):
    require(activate(profile) is inquiry)
    require(type(data) is bytes and 0 < len(data) <= 65536)
    require(type(expected) is str and re.fullmatch("[0-9a-f]{64}", expected))
    require(sha256(data).hexdigest() == expected, "Untrusted receipt")
    _, source = PINS[profile]
    seen, tapes = set(), {}
    for line in data.splitlines():
        require(1 <= len(line) <= 8000)
        doc = json.loads(line.decode("utf-8"), object_pairs_hook=audit.strict,
                         parse_constant=_bad_number)
        tape = Tape(doc, seen, source)
        require(tape.label not in tapes)
        tapes[tape.label] = tape
    missing = sorted(set(audit.EXPECTED) - tapes.keys())
    require(tapes and (partial is True or not missing), "Missing labels")
    # Inspect the entire receipt before opening a single temporary Office store.
    groups = []
    eligible = {k for k, tape in tapes.items() if tape.state in REPLAYABLE}
    if all(k in eligible and tapes[k].summary["grade"] == "checked" for k in TIMELINE):
        groups.append(TIMELINE)
        eligible.difference_update(TIMELINE)
    groups.extend((k,) for k in sorted(eligible))
    results = []
    for group in groups:
        trajectory = event_chain.run(Peer(), group, tapes=tapes)
        require(trajectory[-1]["state"] == "revoked")
        sequence = len(group) == 3
        if sequence:
            require([r["state"] for r in trajectory] == ["open", "resolved", "reopened", "revoked"])
            require([r["version"] for r in trajectory] == [1, 2, 3, 3])
            require(all(r["case"] == 1 for r in trajectory))
        results.append(dict(group=len(results)+1, staged_sequence=sequence,
                            replay_scope="isolated_synthetic", trajectory=trajectory))
    return dict(synthetic=True, recorded_sha256=expected, profile=profile,
                unobserved=missing, original_registration=False,
                original=[tape.summary for tape in tapes.values()],
                original_writes=0, original_sends=0, replay_external_sends=0,
                replay_live_model_calls=0, replay_business_writes=0, user_turns=0,
                late_prompts="placeholder_previous_only",
                replay_private_cases=sum(r["state"] == "open" for g in results for r in g["trajectory"]),
                skipped=sorted(t.label for t in tapes.values() if t.state not in REPLAYABLE),
                replay=results)
