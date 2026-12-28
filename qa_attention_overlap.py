"""Isolated TP2 replay with ten waiting employees. No credentials or write tools."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from time import monotonic_ns

from central import encode
from office_models import GLIMMER
from qa_attention_gpu import run, GROUPS
from qa_glimmer import adapter, request
from qa_model_candidates import require
from qa_model_loopback import measure_one
from qa_model_workload import grade, panel


def workload():
    rows = list(panel())[::6][:30]
    require(len(rows) == len({r[0]["id"] for r in rows}) == 30, "panel changed")
    return [
        [(r["id"], request(r), mask) for r, mask, _ in rows[i : i + 10]]
        for i in range(0, 30, 10)
    ]


def window(port, arm, thermal, *, scenario=run, measure=measure_one):
    """Timers include local scheduling and receipt. Foreground sees no shared conversation history."""
    require(arm in GROUPS and thermal in ("cold", "warm"), "invalid arm")
    panels = workload()
    factory = adapter(None)

    def background():
        begin = monotonic_ns()
        (day,) = scenario(port, suite="day", arm=arm, decision="scope", thermal=thermal)
        return {"open_ns": begin, "close_ns": monotonic_ns(), "day": day}

    start = monotonic_ns()
    waves = []
    with ThreadPoolExecutor(max_workers=11) as pool:
        task = pool.submit(background)
        for cases in panels:
            stamp = monotonic_ns()
            jobs = [
                pool.submit(
                    measure, key, query, port, GLIMMER.served, stamp, True, factory
                )
                for key, query, _ in cases
            ]
            events = []
            for index, job in enumerate(jobs):
                event, answer = job.result()
                require(event["id"] == cases[index][0], "foreign response")
                events.append(
                    dict(
                        event,
                        matched=bool(grade(answer, cases[index][2]).get("exact"))
                        if answer
                        else False,
                    )
                )
            waves.append(dict(open_ns=stamp, close_ns=monotonic_ns(), stream=events))
        observed = task.result()
    return dict(
        version=1,
        synthetic=True,
        open_ns=start,
        close_ns=monotonic_ns(),
        arm=arm,
        thermal=thermal,
        waves=waves,
        background=observed,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", required=True, type=int)
    ap.add_argument("--rotate", choices=range(len(GROUPS)), type=int, default=0)
    ap.add_argument("--cold-first", action="store_true")
    args = ap.parse_args()
    for i, arm in enumerate(GROUPS[args.rotate :] + GROUPS[: args.rotate]):
        print(
            encode(
                window(args.port, arm, "cold" if args.cold_first and not i else "warm")
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
