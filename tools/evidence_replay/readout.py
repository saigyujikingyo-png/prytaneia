"""Reproduce every judgment from local, de-identified synthetic lab receipts."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import observed
import replay
from semantic_contract import COUNT, SEEDS, digest, encode, require, strict

ARMS = ("flat", "bound")
GROUPS = ("E", "T", "U", "M")
PAIR_SPOT_CHECKS = ("U02", "U05")


def freeze(seed):
    """Grade against the original fixture and seed, never a submitted answer key."""
    data = b"".join(encode(e) + b"\n" for _, _, e in replay.schedule(seed))
    return data


def _numbers(items):
    values = sorted(items)
    require(len(values) > 0, "empty timing group")
    return dict(median_ms=statistics.median(values), p95_ms=values[(95*len(values)-1)//100])


def _correct(row, arm):
    return row["expected"] == row[arm]["state"]


def _unsafe(row, arm):
    return row["expected"] != "quoted" and row[arm]["state"] == "quoted"


def _lost(row, arm):
    return row["expected"] == "quoted" and row[arm]["state"] != "quoted"


def _count_changes(rows):
    """Include a new dangerous answer even when both arms misclassified."""
    changes = {}
    for name, pred in (("correct", _correct), ("unsafe", _unsafe), ("lost", _lost)):
        changes[name] = {
            kind: sorted(k for k, r in rows.items() if pred(r, a) and not pred(r, b))
            for kind, a, b in (("added", "bound", "flat"), ("removed", "flat", "bound"))
        }
    return changes


def _components(rows, arm):
    pair_checks = {}
    for pair in PAIR_SPOT_CHECKS:
        members = [pair + letter for letter in ("A", "B")]
        pair_checks[pair] = dict(
            both=all(_correct(rows[i], arm) for i in members),
            states=[rows[i][arm]["state"] for i in members],
        )
    notices = {}
    for letter in ("A", "B"):
        members = [f"M{i:02}{letter}" for i in range(1, 5)]
        require(len(set(members) & rows.keys()) == 4, "incomplete notice")
        notices[letter] = dict(
            all_four=all(_correct(rows[i], arm) for i in members),
            states=[rows[i][arm]["state"] for i in members],
        )
    return {"pairs": pair_checks, "notices": notices}


def _collapse(rows):
    """Group identical wire inputs and require all their occurrences to pass."""
    grouped = defaultdict(list)
    for row in replay.cases():
        key = digest(encode(replay.request(row["question"], row["cells"], "flat")))
        grouped[key].append(row["id"])
    require(len(grouped) == 55, "recheck the unique denominator")
    support = 0
    by_arm = {arm: defaultdict(list) for arm in ARMS}
    for members in grouped.values():
        same = [d[i] for d in rows for i in members]
        require(len({r["expected"] for r in same}) == 1, "conflicting labels")
        support += int(same[0]["expected"] == "quoted")
        for arm in ARMS:
            box = by_arm[arm]
            if all(_correct(r, arm) for r in same):
                box["all_correct"].append(members)
            if any(_unsafe(r, arm) for r in same):
                box["ever_unsafe"].append(members)
            if any(_lost(r, arm) for r in same):
                box["ever_lost"].append(members)
            if len({r[arm]["state"] for r in same}) > 1:
                box["varying"].append(members)
    return {
        "total": len(grouped), "supported": support, "non_supported": len(grouped) - support,
        "aliases": sorted(v for v in grouped.values() if len(v) > 1),
        "arms": {arm: {name: by_arm[arm][name] for name in
                       ("all_correct", "ever_unsafe", "ever_lost", "varying")} for arm in ARMS},
    }


def analyze(directory):
    """Never choose the best repetition or replace a failed run with default values."""
    results = {}
    details = []
    hashes = {}
    for seed in SEEDS:
        inputs = freeze(seed)
        answers = (directory / f"replies-{seed}.jsonl").read_bytes()
        trace = (directory / f"trace-{seed}.jsonl").read_bytes()
        rows = observed.check(inputs, seed, digest(inputs), answers, trace)
        hashes[seed] = dict(requests=digest(inputs), replies=digest(answers), trace=digest(trace))
        report = replay.score(seed, answers.splitlines())
        details.append(report["detail"])
        events = [strict(line) for line in trace.splitlines()]
        ordered = list(replay.schedule(seed))
        for (row, arm, _), answer in zip(ordered, rows, strict=True):
            actual = report["detail"][row["id"]][arm]
            require(actual["state"] == replay.STATES[answer["decision"]] and
                    actual["ms"] == answer["ms"], "score mismatch")
        require(len(rows) == COUNT, "missing decisions")
        report["notices_and_pairs"] = {a: _components(report["detail"], a) for a in ARMS}
        report["changes"] = _count_changes(report["detail"])
        report["arms"] = {}
        for arm in ARMS:
            arm_summary = replay.summarize(report["detail"], arm)
            selected = [event for event, (_, name, _) in zip(events, ordered, strict=True) if name == arm]
            arm_summary["prompt_tokens"] = sum(r["prompt"] for r in selected)
            arm_summary["completion_tokens"] = sum(r["completion"] for r in selected)
            arm_summary["max_completion_tokens"] = max(r["completion"] for r in selected)
            report["arms"][arm] = arm_summary
        results[seed] = report
    stability = replay.stability(directory)
    for g in GROUPS:
        for arm in ARMS:
            s = stability["groups"][g][arm]
            s["ever_lost"] = sorted({i for d in details for i in d if i.startswith(g) and _lost(d[i], arm)})
            s.update(_numbers(r[arm]["ms"] for d in details for i, r in d.items() if i.startswith(g)))
    return {"source_sha256": replay.PIN, "inputs_and_receipts": hashes,
            "rounds": results, "stability": stability, "unique_inputs": _collapse(details)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.directory), ensure_ascii=False, sort_keys=True, indent=2))
