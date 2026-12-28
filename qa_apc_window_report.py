"""Compare synthetic pressure waves only when their wire payloads are identical."""

import argparse
import json
from pathlib import Path
from qa_apc_attribution import quantiles
from qa_model_candidates import require


def wave_metrics(folder):
    events = [
        json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()
    ]
    require(
        events[-1]["event"] == "closed"
        and events[-1]["idle"]
        and events[-1]["code"] == 0,
        "incomplete run",
    )
    signatures, result = {}, {}
    for raw in (folder / "pressure.jsonl").read_text().splitlines():
        w = json.loads(raw)
        label = w["wave"]
        require(label not in result, "repeated wave")
        rows = w["rows"]
        signature = []
        for r in rows:
            require(r["ok"] == (r["answer"] == r["expected"]), "answer")
            require(
                w["start"]
                <= r["submitted"]
                <= r["start"]
                <= r["first"]
                <= r["last"]
                <= r["end"]
                <= w["end"],
                "timeline",
            )
            require(
                0 <= r["hit"] < r["n"] and r["hit"] + r["prefill"] == r["n"],
                "hit accounting",
            )
            require("hot" in label or r["hit"] == 0, "unexpected reuse")
            signature.append(
                [r[k] for k in ("owner", "i", "n", "input_hash", "expected")]
            )
        signatures[label] = signature
        monitor = json.loads(
            (
                folder / (label.replace("-", "_") + ".samples") / "scheduler.json"
            ).read_text()
        )
        change = monitor["change"]
        require(
            not monitor["monitor_errors"]
            and change["request_success_total"] == len(rows),
            "metrics disagree",
        )
        require(
            change["request_queue_time_seconds_count"] == len(rows),
            "missing queue times",
        )

        def times(col, subset):
            return quantiles([(r[col] - r["submitted"]) / 1e6 for r in subset])

        shorts = [r for r in rows if r["n"] <= 531]
        result[label] = dict(
            n=len(rows),
            ok=sum(r["ok"] for r in rows),
            hits=sum(r["hit"] for r in rows),
            seconds=round((w["end"] - w["start"]) / 1e9, 3),
            host_admission_ms=times("start", rows),
            first_ms=times("first", rows),
            total_ms=times("end", rows),
            short_first_ms=times("first", shorts),
            short_total_ms=times("end", shorts),
            queue_mean_ms=round(
                change["request_queue_time_seconds_sum"] * 1e3 / len(rows), 2
            ),
            evicted=change["num_preemptions_total"],
            sampled_peak=round(monitor["sampled_peak"]["kv_cache_usage_perc"], 5),
        )
    require(len(signatures) > 0, "no requests")
    return signatures, result


def compare(runs):
    baseline = None
    for folder in runs:
        inputs, metrics = wave_metrics(folder)
        if baseline is None:
            baseline = inputs
        require(inputs == baseline, "not a paired observation")
        yield metrics


if __name__ == "__main__":
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("folders", type=Path, nargs="+")
    args = p.parse_args()
    print(json.dumps(list(compare(args.folders)), sort_keys=True))
