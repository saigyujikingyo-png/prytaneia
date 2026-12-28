"""Score evidence layout and prove physical origin independently of speed."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import mean

from qa_glimmer_prefix_day import pairs
from qa_model_candidates import require


def quantiles(samples):
    s = sorted(samples)
    return (
        [round(s[math.ceil(p * len(s)) - 1], 2) for p in (0.50, 0.95)]
        if s
        else [None, None]
    )


def trace_index(folder):
    path = folder / "scheduler-events.jsonl"
    table = defaultdict(dict)
    if not path.exists():
        return table
    for line in path.read_text().splitlines():
        event = json.loads(line)
        mode = event["kind"]
        require(
            mode not in ("private_fallback", "preempt", "reset", "error"),
            "perturbed origin",
        )
        if mode not in ("lookup", "borrowed", "returned", "segment"):
            continue
        reference = event["trace"][1:]
        require(mode not in table[reference], "duplicate observation")
        table[reference][mode] = event
    return table


def attest(times, metrics, tasks, table):
    """Require identical page AND native hash for each group. A lookup is
    evidence of sharing only when that many aligned tokens had a proven source.
    Never add both ranks, layers, groups or earlier attempts into the hit count.
    """
    by_origin = defaultdict(list)
    received = 0
    overlap = 0
    for i, row in times.items():
        record = table[row["trace"]]
        m = metrics[i]
        require(record["lookup"]["hit"] == row["hit"], "wire differs from scheduler")
        if not tasks[i]["public"]:
            require(not row["hit"] and "segment" not in record, "private page borrowed")
            continue
        require(record["segment"]["end"] == m["eligible"], "boundary changed")
        for phase in ("borrowed", "returned"):
            require(len(record[phase]["pages"]) == 4, "TP2 cache groups")
        returned = record["returned"]
        by_origin[tasks[i]["scope"]].append((i, returned))
    for i, row in times.items():
        hit = row["hit"]
        if not hit:
            continue
        record = table[row["trace"]]
        need = hit // 64
        require(
            need * 64 == hit and hit <= metrics[i]["eligible"], "unapproved segment"
        )
        borrowed = record["borrowed"]
        candidates = []
        for j, producer in by_origin[tasks[i]["scope"]]:
            # A second query can arrive while the first one is decoding.
            # Require the very same page and key on ALL groups, a source
            # with a prior cold lookup, and a distinct, authorized reader.
            if (
                tasks[i]["desk"] == tasks[j]["desk"]
                or times[j]["hit"]
                or table[times[j]["trace"]]["lookup"]["t"] >= borrowed["t"]
            ):
                continue
            if hit > metrics[j]["eligible"]:
                continue
            if all(
                len(blocks) == need and all(blocks) and blocks == other[:need]
                for blocks, other in zip(
                    borrowed["pages"], producer["pages"], strict=True
                )
            ):
                candidates.append(j)
        require(bool(candidates), ("unattested cross-reader pages", i))
        require(len(candidates) == 1, "ambiguous origin")
        if table[times[candidates[0]]["trace"]]["returned"]["t"] >= borrowed["t"]:
            overlap += hit
        received += hit
    return received, overlap


def panel(path, metrics, tasks, table):
    waves = [json.loads(x) for x in path.read_text().splitlines()]
    times = {}
    for wave in waves:
        for i, row in zip(wave["wave"], wave["rows"], strict=True):
            require(
                i not in times and metrics[i]["id"] == i, "duplicate or reordered key"
            )
            require(
                metrics[i]["n"] == row["n"] == row["hit"] + row["prefill"],
                "input accounting",
            )
            require(
                0 <= row["hit"] <= metrics[i]["eligible"] // 64 * 64, "private boundary"
            )
            times[i] = row
    require(set(times) == set(range(len(tasks))), "incomplete trial")

    def totals(key):
        return sum(r[key] for r in times.values())

    logical = totals("n")
    actual = totals("hit")
    opportunities = sum(x["opportunity"] for x in metrics)
    require(actual <= opportunities, "impossible cross-reader count")
    verified = 0 if not actual else None
    overlap = verified
    if table and any("segment" in rec for rec in table.values()):
        verified, overlap = attest(times, metrics, tasks, table)
        require(verified == actual, "missing physical origins")
    active = sum((w["end"] - w["start"]) / 1e9 for w in waves)
    wrong = sorted(i for i, r in times.items() if not r["ok"])
    good = [r for r in times.values() if r["ok"]]

    def effective(key):
        return quantiles((r[key] - r["start"]) / 1e6 for r in good)

    output = totals("output")
    system = sum(
        min(r["hit"], metrics[i]["system"] // 64 * 64) for i, r in times.items()
    )
    decode = [
        (r["output"] - 1) * 1e9 / (r["last"] - r["first"])
        for r in times.values()
        if r["output"] > 1 and r["last"] > r["first"]
    ]
    return dict(
        run=path.stem,
        total=len(tasks),
        valid=sum(r["grade"]["valid"] for r in times.values()),
        exact=len(good),
        wrong=wrong,
        hits=actual,
        hit_requests=sum(r["hit"] > 0 for r in times.values()),
        logical=logical,
        prefill=totals("prefill"),
        opportunity=opportunities,
        attributed=verified,
        in_flight=overlap,
        system_aligned=system if verified is not None else None,
        cross_including_evidence=actual - system if verified is not None else None,
        seconds=round(active, 3),
        first=effective("first"),
        delivery=effective("end"),
        out=output,
        tps=round(output / active, 3),
        good_per_s=round(len(good) / active, 3),
        per_request_decode=quantiles(decode),
        avg_decode=round(mean(decode), 3) if decode else None,
    )


def score(folder):
    meta = [m for m, _, _ in pairs()]
    layout = json.loads((folder / "day-layouts.json").read_text())
    table = trace_index(folder)
    return [
        panel(p, layout[p.stem.split("-")[-1]], meta, table)
        for p in sorted(folder.glob("*-*-*.jsonl"))
        if p.stem.split("-")[-1] in layout
    ]


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directories", nargs="+", type=Path)
    for folder in cli.parse_args().directories:
        print(
            json.dumps(
                dict(folder=folder.parent.name, rows=score(folder)),
                separators=(",", ":"),
            )
        )
