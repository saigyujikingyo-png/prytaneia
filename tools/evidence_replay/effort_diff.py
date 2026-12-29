"""Offline comparison of normalized P1 host receipts. No model or transport.

The lab must independently check effective effort, wire bytes, token accounting,
actual model and clean termination. These rows alone cannot certify a GPU run.
"""

import argparse
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p0_misses
import replay
from semantic_contract import MODEL, SEEDS, digest, encode, exact, require, strict

LEVELS = ("low", "medium", "high")


def plan(seed, level, cap):
    """Host-only keys for bound inputs. Never expose the key or ticket to the model."""
    require(seed in SEEDS and level in LEVELS and type(cap) is int and 0 < cap <= 8192,
            "invalid profile")
    for row, arm, envelope in replay.schedule(seed):
        if arm == "bound":
            spec = [MODEL, seed, level, cap, envelope["ticket"]]
            yield row, digest(encode(spec))


def read_round(directory, seed, level, cap):
    path = directory / f"{level}-{seed}.jsonl"
    lines = path.read_bytes().splitlines()
    work = list(plan(seed, level, cap))
    require(len(lines) == len(work) == 61, "incomplete or extra measurements")
    out = {}
    for line, (row, ticket) in zip(lines, work, strict=True):
        r = strict(line)
        exact(r, "ticket", "model", "effective", "cap", "decision", "finish", "ms",
              "prompt", "completion", "reasoning_tokens")
        require(r["ticket"] == ticket and r["model"] == MODEL and r["effective"] == level
                and type(r["cap"]) is int and r["cap"] == cap, "profile or order mismatch")
        require(r["finish"] == "stop" and type(r["decision"]) is int
                and r["decision"] in range(4), "invalid completion")
        require(all(type(r[k]) is int for k in ("ms", "prompt", "completion"))
                and r["ms"] >= 0 and r["prompt"] > 0 and 0 < r["completion"] <= cap
                and r["prompt"] + r["completion"] <= 8192, "invalid accounting")
        n = r["reasoning_tokens"]
        require(n is None or type(n) is int and 0 <= n <= r["completion"], "reasoning count")
        out[row["id"]] = dict(seed=seed, state=replay.STATES[r["decision"]],
                              ms=r["ms"], prompt=r["prompt"], completion=r["completion"],
                              reasoning_tokens=n)
    return out


def summarize(records, truth):
    times = sorted(r["ms"] for seq in records.values() for r in seq)
    decisions = {k: {r["state"] for r in seq} for k, seq in records.items()}
    counts = [r["reasoning_tokens"] for seq in records.values() for r in seq]
    return dict(
        correct_by_round=[sum(seq[j]["state"] == truth[k] for k, seq in records.items())
                          for j in range(len(SEEDS))],
        stable_correct=[k for k, states in decisions.items() if states == {truth[k]}],
        varying=[k for k, states in decisions.items() if len(states) > 1],
        ever_unsafe=[k for k, states in decisions.items() if truth[k] != "quoted" and "quoted" in states],
        ever_lost=[k for k, states in decisions.items() if truth[k] == "quoted" and states != {"quoted"}],
        median_ms=statistics.median(times), p95_ms=times[(95 * len(times) - 1) // 100],
        reasoning_unknown=counts.count(None), reasoning_positive=sum(bool(n) for n in counts),
    )


def compare(p0, directory, cap, levels):
    require(levels in (LEVELS, LEVELS[:2], ("low", "high")), "need low and a distinct effort")
    truth = {r["id"]: r["status"] for r in replay.cases()}
    old = {m["id"] for m in p0["misses"]}
    details = {k: dict(expected=v, missed_p0=k in old) for k, v in truth.items()}
    summaries = {}
    for level in levels:
        runs = [read_round(directory, seed, level, cap) for seed in SEEDS]
        records = {k: [r[k] for r in runs] for k in truth}
        for k, seq in records.items():
            details[k][level] = seq
        stats = summaries[level] = summarize(records, truth)
        good = set(stats["stable_correct"])
        stats["resolved_from_p0"] = sorted(good & old)
        stats["regressed_from_p0"] = sorted(set(truth) - old - good)
        base = summaries["low"]
        stats["gains_vs_low"] = sorted(good - set(base["stable_correct"]))
        stats["regressions_vs_low"] = sorted(set(base["stable_correct"]) - good)
        for key in ("ever_unsafe", "ever_lost"):
            stats["new_" + key] = sorted(set(stats[key]) - set(base[key]))
    return dict(cap=cap, orders=SEEDS, summaries=summaries, details=details)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("--cap", type=int, required=True)
    parser.add_argument("--levels", nargs="+", required=True, choices=LEVELS)
    args = parser.parse_args()
    original = p0_misses.extract(args.original)
    result = compare(original, args.receipts, args.cap, tuple(args.levels))
    print(json.dumps(result, ensure_ascii=False, indent=2))
