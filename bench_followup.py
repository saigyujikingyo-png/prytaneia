"""Measure the priority of a single shared shortage across ten live HTTP desks."""

import argparse
import json
from pathlib import Path
import tempfile
import time

from bench_shared_work import p95
from qa_backend import require, server
from qa_followup import (
    COORDINATORS,
    inspect_desks,
    pointer,
    preview,
    provision,
    row,
    take,
)
from qa_shared_work import STAFF, ten_desks


def run():
    samples = []
    exits = []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        c, orders, _ = provision(root)
        with server(root, exits) as c.port:

            def measure(stage, urgent, baseline=None):
                elapsed = {}
                start = time.monotonic_ns()
                desks = ten_desks(c, elapsed=elapsed)
                wall = time.monotonic_ns() - start
                scores = inspect_desks(desks, urgent)
                require(set(desks) == set(STAFF), "incomplete wave")
                if baseline:
                    for who, day in desks.items():
                        old = baseline[who]
                        if who not in COORDINATORS:
                            require(day == old, "unrelated work changed")
                        else:
                            require(
                                row(old)["ref"] == row(day)["ref"], "comparison moved"
                            )
                            require(
                                [
                                    i
                                    for i in day["briefing"]["items"]
                                    if "shared" not in i
                                ]
                                == [
                                    i
                                    for i in old["briefing"]["items"]
                                    if "shared" not in i
                                ],
                                "another job changed",
                            )
                samples.append(
                    dict(stage=stage, priority=scores, ns=elapsed, round_ns=wall)
                )
                return desks

            for i, who in enumerate(["lead", "alternate"] * 2):
                original = measure("open", COORDINATORS)
                case = take(c, who, f"take-{i}")
                measure("handling", [who], original)
                c.call(
                    who,
                    "followup.wait",
                    **pointer(preview(c, who)),
                    doc=orders[i % 2]["doc"],
                    slot="supply",
                    nonce=f"wait-{i}",
                )
                measure("waiting", ["warehouse"], original)
                c.call(
                    who,
                    "followup.resume",
                    **pointer(preview(c, who)),
                    nonce=f"resume-{i}",
                )
                measure("resumed", [who], original)
                c.call(who, "followup.release", case=case, nonce=f"release-{i}")
                final = measure("released", COORDINATORS, original)
                require(final == original, "release masked an unchanged conflict")
    reads = [ns for wave in samples for ns in wave["ns"].values()]
    return dict(
        synthetic=True,
        model="off",
        service_exits=exits,
        desks=len(STAFF),
        reads=len(reads),
        p95_http_ns=p95(reads),
        p95_round_ns=p95([wave["round_ns"] for wave in samples]),
        p95_per_stage_ns={
            stage: p95(
                [v for s in samples if s["stage"] == stage for v in s["ns"].values()]
            )
            for stage in sorted({s["stage"] for s in samples})
        },
        samples=samples,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = run()
    with args.out.open("x") as f:
        json.dump(result, f, indent=2, sort_keys=True)
        f.write("\n")
    print(
        json.dumps({k: v for k, v in result.items() if k != "samples"}, sort_keys=True)
    )
