"""Compare version handoff in ordinary APC and in an otherwise identical TP2 hold."""

import json
from concurrent.futures import ThreadPoolExecutor

from qa_glimmer_pressure import plain
from qa_model_candidates import require


def _packet(revision, pad):
    label = {12: "71245", 13: "71246"}[revision]
    return {
        "body": plain(
            "Review only the latest release at the end. "
            + "Other rows are pending. " * pad
            + f"Revision V{revision}. The released approval is {label}. Only output the five digits of the released approval."
        )
    }


def handoff(bench, rounds=1, pressure=0, pad=65):
    root = bench.out / ("contest" if pressure else "handoff")
    root.mkdir(mode=0o700)
    launch = json.loads((bench.out / "launch.json").read_text())
    stage = launch["stage"]
    require(stage in ("B", "C"), "private cache only")
    runs = []
    with (
        ThreadPoolExecutor(max_workers=10) as pool,
        (root / "data.jsonl").open("x") as sink,
    ):

        def wave(i, tag, jobs, revision=12, protect=False):
            def check(_, value):
                return {
                    "exact": value.strip() == ("71245" if revision == 12 else "71246")
                }

            rows = bench.wave(pool, sink, [i, tag], jobs, score=check, protect=protect)
            require(all(r["ok"] for r in rows), "incorrect or stale approval")
            if tag != "next":
                require(not any(r["hit"] for r in rows), "cross-purpose cache hit")
            return rows[0]

        for i in range(rounds):
            task = f"handoff-{pad}-{pressure}-{i}"
            lease = bench.lease(task, 0)
            old = wave(i, "initial", [(lease, _packet(12, pad))], protect=True)
            for offset in range(0, pressure, 2):
                wave(
                    i,
                    f"busy-{offset}",
                    [
                        (bench.lease(task, j + 1), _packet(12, 260))
                        for j in range(offset, min(offset + 2, pressure))
                    ],
                )
            current = wave(i, "next", [(lease, _packet(13, pad))], revision=13)
            wave(i, "regrant", [(bench.lease(task, 0, acl=2), _packet(12, pad))])
            runs.append([old["hit"], current["hit"]])
            bench.report(
                "version",
                trial=i,
                stage=stage,
                pressure=pressure,
                n=old["n"],
                reused=current["hit"],
            )
    if stage == "C":
        traces = [
            json.loads(line)
            for line in (bench.out / "scheduler-events.jsonl").read_text().splitlines()
        ]
        held = [e for e in traces if e["kind"] == "hold"]
        used = [e for e in traces if e["kind"] == "handoff"]
        require(len(held) == len(used) == rounds, "incomplete snapshot proof")
        require(
            all(e["bound"] == e["hit"] > 0 for e in used),
            "unverified handoff or missed prefix",
        )
        require(
            [r[1] for r in runs] == [e["bound"] for e in used],
            "worker or API disagreement",
        )
        require(
            [e["held"] for e in traces if e["kind"] == "release"][-1] == 0,
            "protection leaked",
        )


def contest(bench):
    handoff(bench, 3, 12)
