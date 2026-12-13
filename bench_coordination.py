"""Synthetic ten-person morning handover, with and without a changed source."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import itertools
import json
from pathlib import Path
import statistics
import tempfile
import threading
import time

from office_authority import Office, Offline
from qa_backend import require, server
from qa_coordination import Client

OWNERS = tuple(f"desk-{i}" for i in range(8))
PEOPLE = (*OWNERS, "quality", "scheduler")


def setup(data):
    app = Office(data, engine=Offline(), workers=0)
    commands = itertools.count()

    def nonce():
        return "initial-" + str(next(commands))

    def publish(actor, doc, basis=None):
        draft = app.draft(
            actor, doc, BytesIO(b"generic example"), None, "manual", nonce()
        )["draft"]
        app.review(actor, doc, draft, nonce(), basis=basis)
        return app.publish(actor, doc, draft, None, nonce())["version"]

    try:
        tokens = app.seed(
            PEOPLE,
            {"sales": OWNERS, "plant": PEOPLE[-2:]},
            [
                ("review", "sales", OWNERS),
                ("team", "sales", OWNERS),
                ("quality-team", "plant", ["quality"]),
                ("dates", "plant", ["scheduler"]),
            ],
        )
        origins = {}
        for slot, actor, topic in [
            ("a", "quality", "scope"),
            ("b", "quality", "scope"),
            ("date", "scheduler", "date"),
        ]:
            doc = app.create(actor, "plant", "source", nonce())["doc"]
            v = publish(actor, doc)
            event = app.set_field(actor, doc, topic, v, "initial " + slot, 0, nonce())[
                "event"
            ]
            origins[slot] = dict(doc=doc, version=v, expected=event, topic=topic)
        related = {actor: set() for actor in OWNERS}
        for person in OWNERS:
            for key in ("a", "b"):
                template = app.create(person, "sales", "order", nonce())["doc"]
                inputs = [
                    dict(
                        slot="scope",
                        topic="scope",
                        source=origins[key]["doc"],
                        team="quality-team",
                    ),
                    dict(
                        slot="date",
                        topic="date",
                        source=origins["date"]["doc"],
                        team="dates",
                    ),
                ]
                app.configure_release(
                    "local-operator",
                    template,
                    "quote",
                    "review",
                    "team",
                    inputs,
                    {"plant": "maker", "sales": "seller"},
                    nonce(),
                    reusable=True,
                )
                docs = [template] + [
                    app.open_release(person, template, "new order", nonce())["doc"]
                    for _ in range(3)
                ]
                for doc in docs:
                    if key == "a":
                        related[person].add(doc)
                    for who, src in [
                        ("quality", origins[key]),
                        ("scheduler", origins["date"]),
                    ]:
                        app.attest(
                            who,
                            doc,
                            src["topic"],
                            src["doc"],
                            src["version"],
                            src["expected"],
                            0,
                            True,
                            time.time() + 3600,
                            nonce(),
                        )
                    basis = app.basis(person, doc)["basis"]
                    publish(person, doc, basis)
        return tokens, origins["a"], related
    finally:
        app.stop()


def run(data):
    tokens, changed, related = setup(data)
    clients = {p: Client({p: tokens[p]}) for p in PEOPLE}
    all_changed = set.union(*related.values())
    exits = []
    with server(data, exits) as port, ThreadPoolExecutor(len(PEOPLE)) as workers:
        for who, client in clients.items():
            client.port = port
            require(client.actions(who) == [], "unexpected initial actions")

        def handover(person, barrier):
            client = clients[person]
            barrier.wait(timeout=6)
            started = time.perf_counter_ns()
            result = client.call(person, "handover")
            elapsed = time.perf_counter_ns() - started
            items = result["items"]
            require(result["after"] is None, "unexpected pagination")
            expected = (
                all_changed if person == "quality" else related.get(person, set())
            )
            require(
                {row["doc"] for row in items} == expected
                and len(items) == len(expected),
                "wrong audience or dependency",
            )
            for row in items:
                require("value" not in row, "disclosed body")
                if person == "quality":
                    require(
                        row["action"] == "decide" and row["slot"] == "scope",
                        "wrong reapproval",
                    )
                else:
                    require(
                        row["action"] == "recheck" and row["affected"] == ["scope"],
                        "wrong impact",
                    )
            return dict(
                person=person,
                count=len(items),
                ns=elapsed,
                connect_ns=client.calls[-1]["connect_ns"],
            )

        t = time.perf_counter_ns()
        clients["quality"].call("quality", "field.set", **changed, value="corrected")
        write_ns = time.perf_counter_ns() - t
        batches = []
        for _ in range(12):
            gate = threading.Barrier(len(PEOPLE) + 1)
            jobs = [workers.submit(handover, p, gate) for p in PEOPLE]
            started = time.perf_counter_ns()
            gate.wait(timeout=6)
            rows = [job.result(timeout=8) for job in jobs]
            batches.append(dict(ns=time.perf_counter_ns() - started, rows=rows))
    sample = sorted(row["ns"] for batch in batches for row in batch["rows"])
    require(len(sample) == 120, "sample count")
    return dict(
        backend="off",
        scope="loopback",
        documents=64,
        affected=len(all_changed),
        unrelated=64 - len(all_changed),
        change_ns=write_ns,
        requests=len(sample),
        median_ms=statistics.median(sample) / 1e6,
        p95_ms=sample[113] / 1e6,
        max_ms=sample[-1] / 1e6,
        batches=batches,
        service_exits=exits,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        report = run(Path(tmp) / "ledger")
    with args.out.open("x") as f:
        json.dump(report, f, sort_keys=True, indent=2)
        f.write("\n")
    print({k: v for k, v in report.items() if k != "batches"})
