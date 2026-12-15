"""A ten-login loopback exercise. Pace the author below the normal service limit."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
from pathlib import Path
import tempfile
import threading
import time

from central import encode
from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from qa_backend import require
from qa_coordination import Client, loopback
from qa_records import OLD, provision


USERS = {f"desk{i}": (("date",) if i < 4 else ("date", "packing")) for i in range(8)}


def p95(values):
    return sorted(values)[ceil(0.95 * len(values)) - 1]


def exercise(client, source, targets):
    people = [*USERS, "lead", "planner"]
    head = None
    calls = client.call

    def publish(i):
        nonlocal head
        order = dict(OLD, note=f"internal/{i}")
        if i == 101:
            order["packing"] = "crates"
        text = encode(dict(id="SO-7", format="prytaneia.record.v1", fields=order))
        head = client.issue("planner", source, text, parent=head)
        require(client.calls[-1]["operation"] == "publish", "wrong time boundary")
        return client.calls[-1]["ns"]

    publish(0)
    events = {
        k: calls(
            "planner",
            "field.set",
            doc=source,
            topic=k,
            version=head,
            value=OLD[k],
            expected=0,
        )["event"]
        for k in ("date", "packing")
    }
    for user, topics in USERS.items():
        doc = targets[user]
        for name in topics:
            offer = calls("planner", "basis.inspect", doc=doc, slot=name)
            require(offer["anchor"], "missing initial check")
            calls(
                "planner",
                "basis.decide",
                doc=doc,
                slot=name,
                source=source,
                version=head,
                event=events[name],
                expected=0,
                active=True,
                expires=time.time() + 900,
                anchor=offer["anchor"],
            )
        view = calls(user, "basis.get", doc=doc)
        summary = encode({row["slot"]: row["value"] for row in view["inputs"]})
        client.issue(user, doc, summary, basis=view["basis"])

    def sample(user):
        reader = Client({user: client.tokens[user]})
        reader.port = client.port
        gate.wait(5)
        response = reader.call(user, "briefing")
        return response, reader.calls[0]["ns"]

    publication = []
    batches = []
    with ThreadPoolExecutor(len(people)) as pool:
        initial = {}
        for n in range(102):
            if n:
                # Three HTTP writes per second. Keep the production limiter intact.
                time.sleep(1)
                publication.append(dict(revision=n, ns=publish(n)))
            if n not in {0, 10, 50, 100, 101}:
                continue
            for repeat in range(5):
                gate = threading.Barrier(len(people))
                reads = dict(zip(people, pool.map(sample, people)))
                if not initial:
                    initial = {p: r["revision"] for p, (r, _) in reads.items()}
                changed = [
                    p for p, (r, _) in reads.items() if r["revision"] != initial[p]
                ]
                impacted = list(USERS)[4:] if n == 101 else []
                require(
                    changed
                    == impacted
                    + (["lead"] if impacted else [])
                    + (["planner"] if n else []),
                    "unexpected briefing change",
                )
                for role, (body, _) in reads.items():
                    if role == "planner":
                        expected = ["confirm"] * len(impacted)
                    elif role == "lead":
                        expected = ["recheck"] * len(impacted)
                    else:
                        expected = ["recheck"] if role in impacted else []
                    require(
                        [item["action"] for item in body["items"]] == expected,
                        "wrong work items",
                    )
                    require(
                        all(
                            row.get("affected") == ["packing"]
                            for row in body["items"]
                            if row["action"] == "recheck"
                        ),
                        "wrong field",
                    )
                batches.append(
                    dict(
                        revision=n,
                        repeat=repeat,
                        changed=changed,
                        ns={p: t for p, (_, t) in reads.items()},
                    )
                )
    times = {
        n: p95([t for b in batches if b["revision"] == n for t in b["ns"].values()])
        for n in (0, 10, 50, 100, 101)
    }
    return dict(
        fixture_only=True,
        model="off",
        users=len(people),
        publish=publication,
        briefings=batches,
        p95_briefing_ns=times,
        p95_note_publish_ns=p95([p["ns"] for p in publication[:100]]),
    )


def run():
    with tempfile.TemporaryDirectory() as root:
        a = Office(Path(root) / "office", engine=Offline(), workers=0)
        try:
            client, source, targets = provision(a, USERS)
            sink = LocalFixtureSink(Path(root) / "inbox")
            with loopback(a, client, sink):
                result = exercise(client, source, targets)
            result["checks"] = dict(
                a.db.execute(
                    "SELECT outcome,count(*) FROM record_checks GROUP BY outcome"
                )
            )
            require(
                result["checks"] == dict(issued=12, unchanged=1208, changed=4),
                "wrong trace count",
            )
            require(not list(sink.root.iterdir()), "unexpected effect")
            return result
        finally:
            a.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run()
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True, indent=2)
        stream.write("\n")
    print(
        json.dumps(
            {k: v for k, v in result.items() if k not in ("briefings", "publish")}
        )
    )
