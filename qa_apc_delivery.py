"""Compare the offline 10-desk exercise to a measured Glimmer day.
This check never consumes business content and never controls the engine.
"""

import argparse
import json
from pathlib import Path

from office_apc import digest
from qa_apc_attribution import attest, quantiles, trace_index
from qa_glimmer_prefix_day import pairs
from qa_model_candidates import require


def read(path):
    return json.loads(path.read_text())


def rows(path):
    return map(json.loads, path.read_text().splitlines())


def result(reference, client, server):
    tasks = [meta for meta, _, _ in pairs()]
    book = read(client / "office-summary.json")
    metrics = read(reference / "day-layouts.json")["notes"]
    baseline = {
        i: r
        for w in rows(reference / "lead-10-notes.jsonl")
        for i, r in zip(w["wave"], w["rows"], strict=True)
    }
    full = range(len(tasks))
    require(
        book["verified"] == book["cases"] == len(tasks) == 240
        and book["private_checks"] == 2160,
        "incomplete",
    )
    answers = {}
    calls = {"read": {}, "answer": {}}
    seq = []
    for row in rows(client / "office-answers.jsonl"):
        i = row["i"]
        require(i in full and i not in answers, "unknown or duplicate delivery")
        t = row["timings"]
        require(
            t["steps"] == ["hestia_read"] and len(t["decisions_ns"]) == 2, "tool steps"
        )
        (r1, r2), (a1, a2) = t["decisions_ns"]
        require(
            row["submitted"]
            <= t["start_ns"]
            <= t["opened_ns"]
            <= r1
            <= r2
            <= a1
            <= a2
            <= t["ready_ns"]
            <= row["delivered"],
            "noncausal timeline",
        )
        require(
            row["exact"] == (row.get("hash") == digest(tasks[i]["gold"])),
            "score disagreement",
        )
        answers[i] = row
        seq += [(t["start_ns"], 1), (t["ready_ns"], -1)]
    for item in rows(server / "office-model.jsonl"):
        phase = item["phase"]
        i = item["i"]
        require(
            i in full and phase in calls and i not in calls[phase],
            "unknown or repeated call",
        )
        require(item["hit"] + item["prefill"] == item["n"], "input accounting")
        require(
            item["start"] <= item["first"] <= item["last"] <= item["end"],
            "noncausal engine time",
        )
        if phase == "answer":
            require(
                baseline[i]["token_ids"] == item["token_ids"]
                and item["n"] == metrics[i]["n"],
                "trial prompts differ",
            )
        else:
            require(item["hit"] == 0, "private read crossed scopes")
        calls[phase][i] = item
    wrong = sorted(i for i, r in answers.items() if not r["exact"])
    require(
        wrong == sorted(book["wrong"]) and book["exact"] == len(tasks) - len(wrong),
        "incorrect classification",
    )
    require(
        all(set(x) == set(full) for x in (answers, *calls.values())), "missing phase"
    )
    concurrency = peak = 0
    for _, change in sorted(seq):
        concurrency += change
        peak = max(peak, concurrency)
    require(
        peak <= book["peak"] <= book["slots"] and concurrency == 0, "excess workers"
    )
    parts = calls["answer"]
    stats = trace_index(server)
    hits = sum(r["hit"] for r in parts.values())
    direct, reused = (0, 0) if not hits else (None, None)
    if stats and any("segment" in row for row in stats.values()):
        direct, reused = attest(parts, metrics, tasks, stats)
        require(direct == hits, "inconsistent accounting")
    require(not read(server / "after.json")["compute"], "left a lab process active")

    def time_pair(fn):
        return quantiles(
            fn(answers[i], answers[i]["timings"]) / 1e6 for i in full if i not in wrong
        )

    return dict(
        **book,
        peak_intervals=peak,
        hits=hits,
        physical=direct,
        overlap=reused,
        logical=sum(r["n"] for a in calls.values() for r in a.values()),
        private_read=sum(r["n"] for r in calls["read"].values()),
        output=sum(r["output"] for a in calls.values() for r in a.values()),
        office_queue=time_pair(lambda r, t: t["start_ns"] - r["submitted"]),
        open_tool=time_pair(lambda r, t: t["decisions_ns"][0][0] - t["start_ns"]),
        read=time_pair(lambda r, t: t["decisions_ns"][0][1] - t["decisions_ns"][0][0]),
        answer=time_pair(
            lambda r, t: t["decisions_ns"][1][1] - t["decisions_ns"][1][0]
        ),
        delivery=time_pair(lambda r, t: r["delivered"] - r["submitted"]),
        engine_first_answer=quantiles(
            (r["first"] - r["start"]) / 1e6 for i, r in parts.items() if i not in wrong
        ),
        good_per_s=round(book["exact"] * 1e9 / book["elapsed"], 3),
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("reference", type=Path)
    cli.add_argument("client", type=Path)
    cli.add_argument("server", type=Path)
    args = cli.parse_args()
    print(json.dumps(result(args.reference, args.client, args.server)))
