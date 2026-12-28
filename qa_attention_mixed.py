"""Score four rotated, synthetic ten-seat foreground and day replays offline."""

import argparse
from collections import defaultdict
import json
from pathlib import Path

from qa_attention_gpu import GROUPS, distribution, summarize
from qa_attention_overlap import workload
from qa_model_candidates import require


def sampled_load(samples, begin, end):
    """Approximate GPU work by trailing device utilisation, never by process count."""
    elapsed = [0.0, 0.0]
    covered = 0
    for a, b in zip(samples, samples[1:]):
        require(0 < b["s"] - a["s"] < 2, "bad sampling interval")
        dt = min(b["s"], end) - max(a["s"], begin)
        if dt <= 0:
            continue
        require(
            type(b.get("cards")) is list
            and all(
                type(row) is list
                and len(row) == 5
                and type(row[4]) is str
                and row[4].isascii()
                and row[4].isdecimal()
                for row in b["cards"]
            )
            and [row[0] for row in b["cards"]] == ["0", "1"],
            "device pair missing",
        )
        for i, row in enumerate(b["cards"]):
            util = int(row[4])
            require(0 <= util <= 100, "bad utilisation")
            elapsed[i] += dt * util / 100
        covered += dt
    require(
        0 < end - begin and covered >= 0.90 * (end - begin), "insufficient coverage"
    )
    return dict(device_s=elapsed, covered_s=covered, length_s=end - begin)


def evaluate(series):
    require(len(series) == len(GROUPS), "four rotated runs required")
    cases = [[row[0] for row in span] for span in workload()]
    per_arm = defaultdict(list)
    for i, (rows, samples) in enumerate(series):
        require(tuple(r["arm"] for r in rows) == GROUPS[i:] + GROUPS[:i], "rotation")
        for j, row in enumerate(rows):
            arm = row["arm"]
            thermal = "cold" if j == 0 else "warm"
            require(
                row["synthetic"] is True
                and row["version"] == 1
                and row["thermal"] == thermal,
                "band",
            )
            day = row["background"]["day"]
            cfg = day["config"]
            require(
                cfg["protocol"] == "attention.glimmer.scope.1"
                and cfg["arm"] == arm
                and cfg["thermal"] == thermal
                and cfg["suite"] == "day",
                "day mismatch",
            )
            audit = summarize([day])
            require(
                not audit["partial_writes"]
                and not audit["transport_failures"]
                and not audit["central_differences"],
                "day control failed",
            )
            require(
                row["open_ns"]
                <= row["background"]["open_ns"]
                < row["background"]["close_ns"]
                <= row["close_ns"],
                "day timeline",
            )
            last = row["open_ns"]
            for wave, ids in zip(row["waves"], cases, strict=True):
                require(
                    last <= wave["open_ns"] < wave["close_ns"] <= row["close_ns"],
                    "out of window",
                )
                require([e["id"] for e in wave["stream"]] == ids, "foreign row")
                for e in wave["stream"]:
                    require(
                        e["state"] == "returned"
                        and type(e["matched"]) is bool
                        and 0 <= e["client_wait_ns"]
                        and 0 < e["first_content_ns"] <= e["elapsed_ns"]
                        and e["client_wait_ns"] + e["elapsed_ns"]
                        <= wave["close_ns"] - wave["open_ns"],
                        "foreground incomplete",
                    )
                last = wave["close_ns"]
            load = sampled_load(samples, row["open_ns"] / 1e9, row["close_ns"] / 1e9)
            per_arm[arm].append((row, load))

    def score(batch):
        loads = [p[1] for p in batch]
        stream = [
            r for row, _ in batch for wave in row["waves"] for r in wave["stream"]
        ]
        days = [p[0]["background"]["day"] for p in batch]
        return dict(
            first_ms=distribution(
                e["client_wait_ns"] + e["first_content_ns"] for e in stream
            ),
            full_ms=distribution(e["client_wait_ns"] + e["elapsed_ns"] for e in stream),
            exact=sum(e["matched"] for e in stream),
            wrong=sorted(set(e["id"] for e in stream if not e["matched"])),
            foreground_tokens=sum(
                e["usage"][k]
                for e in stream
                for k in ["completion_tokens", "prompt_tokens"]
            ),
            background_requests=sum(d["model_requests"] for d in days),
            background_tokens=sum(d["tokens"] for d in days),
            peak_backlog=max(
                (
                    v
                    for d in days
                    if (v := d["shadow"]["stats"].get("peak_backlog")) is not None
                ),
                default=None,
            ),
            sampled_pair_gpu_s=round(sum(sum(s["device_s"]) for s in loads), 3),
            coverage=round(
                sum(s["covered_s"] for s in loads) / sum(s["length_s"] for s in loads),
                4,
            ),
            wall_s=round(sum(s["length_s"] for s in loads), 3),
        )

    return {
        k: {
            band: score([p for p in pairs if p[0]["thermal"] == band])
            for band in ["cold", "warm"]
        }
        | {"pooled": score(pairs)}
        for k, pairs in per_arm.items()
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folders", nargs=4, type=Path)
    args = ap.parse_args()

    def read(path):
        return list(map(json.loads, path.read_text().splitlines()))

    print(
        json.dumps(
            evaluate(
                [
                    (read(p / "overlap.jsonl"), read(p / "load.jsonl"))
                    for p in args.folders
                ]
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
