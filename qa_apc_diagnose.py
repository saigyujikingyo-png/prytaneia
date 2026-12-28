"""Replay complete synthetic waves. Never persist response text or real inputs."""

from concurrent.futures import ThreadPoolExecutor
import json
from qa_glimmer import request, workloads, row_check
from qa_model_workload import grade
from qa_model_candidates import require


def repeated(bench):
    diagnose(bench, full=True)


def diagnose(bench, full=False):
    names = ("c10", "structured", "capacity") if full else ("c10", "structured")
    for name in names:
        cases, _, width, schema = workloads()[name]
        require(full or width == 10, "wave alignment")
        with (
            ThreadPoolExecutor(max_workers=width) as pool,
            (bench.out / (name + "-review.jsonl")).open("x") as sink,
        ):
            for offset in (
                range(0, len(cases), width) if full else [60, 70, 80, 100, 120]
            ):
                batch = cases[offset : offset + width]
                jobs = [
                    (bench.lease(f"{name}-{offset + i}", i, adapter=name), request(r))
                    for i, (r, _, _) in enumerate(batch)
                ]

                def assess(i, text, batch=batch, name=name):
                    if name == "capacity":
                        status = row_check(batch[i], text)
                        return status | dict(exact=status["status"] == "matched")
                    marks = grade(text, batch[i][1])
                    if marks["format"]:
                        reply = json.loads(text)
                        marks["observed_action"] = reply["action"]
                        marks["observed_gap"] = reply["gap"]
                    return marks

                cold, warm = (
                    bench.wave(
                        pool, sink, [offset, phase], jobs, schema=schema, score=assess
                    )
                    for phase in ("cold", "warm")
                )
                require(all(r["hit"] == 0 for r in cold), "unexpected independent hit")
                require(
                    all((r["hit"] > 0) == bool(bench.host) for r in warm),
                    "missing control",
                )
                bench.report(
                    "diagnostic",
                    panel=name,
                    first_case=offset + 1,
                    differing=[
                        offset + idx + 1
                        for idx, (c, w) in enumerate(zip(cold, warm))
                        if c["answer"] != w["answer"]
                    ],
                )
