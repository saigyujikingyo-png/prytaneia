"""Measure a source change while all ten synthetic employees have open HTTP waits."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import statistics
import tempfile
from threading import Thread
import time

from bench_coordination import OWNERS, PEOPLE, setup
from office_authority import Office, Offline
from office_web import Server
from qa_backend import require
from qa_coordination import Client


def run(data):
    tokens, change, related = setup(data)
    app = Office(data, engine=Offline(), workers=0)
    svc = Server(0, app)
    thread = Thread(target=svc.serve_forever, args=(0.01,))
    thread.start()

    def client(person):
        c = Client({person: tokens[person]})
        c.port = svc.server_port
        return c

    try:
        with ThreadPoolExecutor(len(PEOPLE)) as pool:
            base = {}
            for person in PEOPLE:
                c = client(person)
                initial = c.call(person, "briefing")
                require(not initial["items"], "unresolved work before correction")
                c.call(
                    person,
                    "briefing.mark",
                    revision=initial["revision"],
                    nonce="evening",
                )
                base[person] = c.call(person, "briefing")

            def wait(person):
                view = client(person).call(
                    person, "briefing", since=base[person]["revision"], wait_ms=1500
                )
                return time.perf_counter_ns(), view

            jobs = {p: pool.submit(wait, p) for p in PEOPLE}
            deadline = time.monotonic() + 3
            while True:
                with app.cv:
                    if app._waiting == set(PEOPLE):
                        break
                require(
                    time.monotonic() < deadline, "ten pending waits were not observed"
                )
                time.sleep(0.001)
            issuer = client("quality")
            start = time.perf_counter_ns()
            issuer.call("quality", "field.set", **change, value="amended")
            write_ns = time.perf_counter_ns() - start
            records = []
            for person, job in jobs.items():
                end, view = job.result(4)
                items = view["items"]
                expected = (
                    set.union(*related.values())
                    if person == "quality"
                    else related.get(person, set())
                )
                require(
                    {v["doc"] for v in items} == expected
                    and len(items) == len(expected),
                    "wrong scope",
                )
                if person in OWNERS:
                    require(
                        all(
                            v["action"] == "recheck" and v["affected"] == ["scope"]
                            for v in items
                        ),
                        "wrong reminder",
                    )
                elif person == "quality":
                    require(
                        all(
                            v["action"] == "decide" and v["slot"] == "scope"
                            for v in items
                        ),
                        "wrong source",
                    )
                else:
                    require(
                        view == base[person],
                        "unrelated work changed this employee's view",
                    )
                require(
                    end > start and all("value" not in v for v in items),
                    "invalid time or content",
                )
                records.append(dict(role=person, work=len(items), ns=end - start))
            require(not app._waiting, "dangling waits")
            return dict(write_ns=write_ns, records=records)
    finally:
        svc.shutdown()
        thread.join()
        svc.server_close()
        app.stop()


def measure(rounds):
    batches = []
    for _ in range(rounds):
        with tempfile.TemporaryDirectory() as tmp:
            batches.append(run(Path(tmp) / "office"))
    observed = [r for b in batches for r in b["records"]]
    times = sorted(r["ns"] for r in observed if r["work"])
    return dict(
        mode="synthetic_http_model_off",
        rounds=rounds,
        documents_per_round=64,
        changed_per_round=32,
        concurrent_waiters=len(PEOPLE),
        affected=len(times),
        unchanged=len(observed) - len(times),
        interval="before field.set request to affected briefing parsed, same host",
        median_ms=statistics.median(times) / 1e6,
        p95_ms=times[(len(times) * 95 + 99) // 100 - 1] / 1e6,
        max_ms=times[-1] / 1e6,
        batches=batches,
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--rounds", type=int, choices=range(1, 31), default=10)
    args = cli.parse_args()
    stats = measure(args.rounds)
    with args.out.open("x") as stream:
        json.dump(stats, stream, indent=2)
        stream.write("\n")
    print(json.dumps({k: v for k, v in stats.items() if k != "batches"}))
