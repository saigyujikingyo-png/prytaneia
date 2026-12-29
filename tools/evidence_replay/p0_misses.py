"""Grading host only. Extract P0 misses from the original, private #45 run."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import readout
import replay
from semantic_contract import MODEL, SEEDS, require


def extract(directory):
    result = readout.analyze(directory)  # Revalidates both streams for all three orders.
    rows = {r["id"]: r for r in replay.cases()}
    misses = {}
    for seed in SEEDS:
        run = result["rounds"][seed]
        for arm in readout.ARMS:
            stats = run["arms"][arm]
            expected = ((12, 21, 16, 8) if arm == "bound" else
                        (12, 20, 15 if seed == 37 else 16, 8))
            actual = tuple(run["groups"][g][arm]["correct"] for g in readout.GROUPS)
            require(actual == expected, "group totals differ from #45")
            require(len(stats["unsafe"]) == 3 and not stats["lost"], "risk totals differ")
            require(stats["prompt_tokens"] == (27967 if arm == "bound" else 22709)
                    and stats["completion_tokens"] == 61 * 7
                    and stats["max_completion_tokens"] == 7, "usage differs from #45")
        for key, d in run["detail"].items():
            if d["bound"]["state"] == d["expected"]:
                continue
            case = rows[key]
            record = misses.setdefault(key, dict(
                id=key, question=case["question"], cells=case["cells"],
                expected=d["expected"], expected_decision=replay.STATES.index(d["expected"]),
                unsafe=d["bound"]["state"] == "quoted", rounds=[],
            ))
            receipt = {"seed": seed}
            for arm in readout.ARMS:
                receipt[arm] = dict(**d[arm], decision=replay.STATES.index(d[arm]["state"]))
            record["rounds"].append(receipt)

    unique = result["unique_inputs"]["arms"]
    require(len(unique["flat"]["all_correct"]) == 49
            and len(unique["bound"]["all_correct"]) == 51
            and not unique["bound"]["varying"], "unexpected repeat behavior")
    require(len(misses) == 4 and all(len(m["rounds"]) == 3 for m in misses.values()),
            "expected four stable misses, verify the archive before proceeding")
    return dict(pr45="90fdf44f3f8573ce5832bbca1f888a4b92a43e82", model=MODEL,
                source_sha256=replay.PIN, streams=result["inputs_and_receipts"],
                misses=list(misses.values()))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("p0_misses.py ORIGINAL_P0_DIRECTORY")
    print(json.dumps(extract(Path(sys.argv[1])), ensure_ascii=False, indent=2))
