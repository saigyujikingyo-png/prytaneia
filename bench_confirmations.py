"""Exact field propagation cost on fresh, synthetic Office ledgers. Standard library."""

import argparse
import hashlib
import io
import json
import math
import platform
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from central import Rejected
from office_authority import Office, Offline

TOPICS = ["delivery"] + ["other" + str(i) for i in range(15)]
READERS = ["reader" + str(i) for i in range(8)]
ORDER = ("AB", "BA", "BA", "AB")
MODULES = [
    "central",
    "inference",
    "office_authority",
    "office_fields",
    "office_files",
    "office_schema",
    "office_storage",
    "office_tools",
    "bench_confirmations",
]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked(condition, message):
    if not condition:
        raise AssertionError(message)


class CountedOffice(Office):
    probe = None

    def _refresh(self, task, event):
        if self.probe is not None and self.probe[0] == threading.get_ident():
            self.probe[1].append(task)
        return super()._refresh(task, event)


class Disabled(Offline):
    calls = 0

    def generate(self, run, current):
        self.calls += 1
        raise AssertionError("Inference requested on a manual path")


def make_formal(a, doc, parent, label):
    draft = a.draft("buyer", doc, io.BytesIO(label.encode()), parent, "fixture", label)[
        "draft"
    ]
    a.review("buyer", doc, draft, label)
    return a.publish("buyer", doc, draft, parent, label)["version"]


def measure(a):
    a.seed(
        ["buyer", "outside", *READERS],
        {"project": ["buyer", *READERS], "other": ["outside"]},
        [("sales", "project", READERS)],
    )
    doc = a.create("buyer", "project", "Synthetic confirmation", "new")["doc"]
    version = make_formal(a, doc, None, "v1")
    a.rule("buyer", doc, "g:sales", "read", True, None, "right")
    tasks = {}
    for person in READERS:
        tasks[person] = {
            topic: a.follow_field(person, doc, topic, "buyer", 3600, 32, topic)["task"]
            for topic in TOPICS
        }
    all_tasks = {i for table in tasks.values() for i in table.values()}
    target = {table["delivery"] for table in tasks.values()}
    checked(len(all_tasks) == 128 and len(target) == 8, "invalid enrollment")
    try:
        a.get_field("outside", doc, "delivery")
    except Rejected as exc:
        checked(exc.status == 404, "outside reader got existence signal")
    else:
        raise AssertionError("outside reader got the record")

    samples = []
    events = {}
    cursors = dict.fromkeys(READERS, 0)
    last_content = dict.fromkeys(READERS, None)
    changes = 0
    semantic = []
    total_messages = 0
    for cycle in range(1, 17):
        kinds = ["confirm", "unrelated", "informal"]
        if cycle % 4 == 0:
            kinds.append("withdraw")
        for kind in kinds:
            topic = "other.unwatched" if kind == "unrelated" else "delivery"
            value = None if kind == "withdraw" else "fixture-" + str(cycle)
            expected = events.get("informal" if kind == "informal" else topic, 0)
            nonce = kind + str(cycle)
            visits = []
            a.probe = (threading.get_ident(), visits)
            start = time.perf_counter_ns()
            if kind == "informal":
                result = a.fact("buyer", doc, topic, value, expected, nonce)
            else:
                result = a.set_field(
                    "buyer", doc, topic, version, value, expected, nonce
                )
            elapsed = time.perf_counter_ns() - start
            a.probe = None
            event = result["event"]
            checked(event > expected, "event cursor did not advance")
            events["informal" if kind == "informal" else topic] = event
            matched = kind in ("confirm", "withdraw")
            distinct = set(visits)
            needed = target if matched else set()
            checked(
                needed <= distinct <= all_tasks, "missed subscription or unknown task"
            )
            samples.append(
                dict(
                    cycle=cycle,
                    kind=kind,
                    ns=elapsed,
                    visits=len(visits),
                    distinct=len(distinct),
                    unrelated=len(distinct - needed),
                )
            )
            changes += int(matched)
            outcomes = []
            for person in READERS:
                task = tasks[person]["delivery"]
                mail = a.messages(person, cursors[person])
                checked(len(mail) == int(matched), "wrong mail count")
                if not matched:
                    continue
                message = mail[0]
                checked(
                    message["task"] == task
                    and message["replaces"] == last_content[person],
                    "broken chain",
                )
                if value is None:
                    checked(
                        message["kind"] == "withdrawn"
                        and message["evidence"] == []
                        and "field" not in message,
                        "withdrawal exposed evidence",
                    )
                else:
                    checked(
                        message["field"]
                        == dict(
                            doc=doc,
                            version=version,
                            event=event,
                            author="buyer",
                            topic="delivery",
                        ),
                        "wrong attestation",
                    )
                    checked(message["evidence"] == [version, event], "wrong receipt")
                    want = "answer" if last_content[person] is None else "correction"
                    checked(message["kind"] == want, "wrong kind")
                    last_content[person] = message["id"]
                checked(message["text"] == value, "wrong content")
                total_messages += 1
                cursors[person] = message["id"]
                outcomes.append(
                    [
                        person,
                        message["kind"],
                        message["text"],
                        message["replaces"],
                        message["id"],
                    ]
                )
            with a.cv:
                states = [
                    tuple(r)
                    for r in a.db.execute(
                        "SELECT id,state,version FROM tasks ORDER BY id"
                    )
                ]
            expected_state = "waiting" if changes % 5 == 0 else "answered"
            checked(len(states) == 128, "missing subscriptions")
            for task, state, revision in states:
                wanted = (
                    (expected_state, 1 + changes) if task in target else ("waiting", 1)
                )
                checked((state, revision) == wanted, "unrelated or stale task changed")
            semantic.append([cycle, kind, event, states, outcomes])
    with a.cv:
        attempts = a.one("SELECT count(*) FROM attempts WHERE state='published'")[0]
        checked(
            attempts == a.one("SELECT count(*) FROM attempts")[0] == 128,
            "wrong budget use",
        )
        checked(
            a.one("SELECT count(*) FROM observations")[0] == 128, "wrong evidence count"
        )
    checked(total_messages == 160, "wrong message count")
    # Independent controls after the measured window.
    a.set_field("buyer", doc, "delivery", version, "new", events["delivery"], "post")
    a.membership("local-operator", READERS[0], "sales", False)
    checked(
        all(m["text"] is None for m in a.messages(READERS[0])),
        "revocation did not redact",
    )
    checked(a.messages(READERS[1])[-1]["text"] == "new", "sibling lost rights")
    make_formal(a, doc, version, "v2")
    for person in READERS:
        checked(
            all(m["text"] is None for m in a.messages(person)),
            "old value survived new head",
        )
    checked(a.engine.calls == 0, "inference")
    return dict(
        samples=samples,
        semantic_sha256=digest(json.dumps(semantic, separators=(",", ":")).encode()),
        timed_messages=total_messages,
        attempts=attempts,
        model_calls=a.engine.calls,
        fixture=digest(doc.encode()),
    )


def statistics(samples):
    ordered = sorted(row["ns"] for row in samples)
    values = [row["distinct"] for row in samples]
    return dict(
        n=len(ordered),
        p50_ns=ordered[math.ceil(len(ordered) * 0.50) - 1],
        p95_ns=ordered[math.ceil(len(ordered) * 0.95) - 1],
        min_tasks=min(values),
        max_tasks=max(values),
        refresh_calls=sum(row["visits"] for row in samples),
        unrelated_tasks=sum(row["unrelated"] for row in samples),
    )


def analyze(base):
    records = {
        arm: [json.loads((base / f"{arm}{i}.json").read_text()) for i in range(1, 5)]
        for arm in "AB"
    }
    runs = records["A"] + records["B"]
    checked(len({r["fixture"] for r in runs}) == 8, "reused database")
    checked(len({r["semantic_sha256"] for r in runs}) == 1, "different results")
    checked(
        all(
            r["attempts"] == 128
            and r["timed_messages"] == 160
            and r["model_calls"] == 0
            and len(r["samples"]) == 52
            for r in runs
        ),
        "failed controls",
    )
    checked(
        len({r["sources"]["bench_confirmations"] for r in runs}) == 1,
        "different harness",
    )
    results = {}
    for arm in "AB":
        group = records[arm]
        checked(
            all(r["sources"] == group[0]["sources"] for r in group),
            "mixed code in an arm",
        )
        results[arm] = {}
        for kind in ("confirm", "withdraw", "unrelated", "informal"):
            rows = [s for r in group for s in r["samples"] if s["kind"] == kind]
            if arm == "B":
                checked(all(s["unrelated"] == 0 for s in rows), "unexpected fanout")
            results[arm][kind] = statistics(rows)
    return dict(
        results=results,
        semantic_sha256=runs[0]["semantic_sha256"],
        protocol_order=ORDER,
    )


def run():
    base = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as temp:
        app = CountedOffice(Path(temp) / "test", engine=Disabled(), workers=1)
        try:
            data = measure(app)
        finally:
            app.stop()
    data.update(
        sources={
            name: digest((base / (name + ".py")).read_bytes()) for name in MODULES
        },
        python=platform.python_version(),
        sqlite=sqlite3.sqlite_version,
    )
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--analyze", type=Path)
    args = parser.parse_args()
    if (
        args.out.resolve().is_relative_to(Path(__file__).resolve().parent)
        or args.out.exists()
    ):
        parser.error("Choose a new file outside the source directory")
    result = analyze(args.analyze) if args.analyze else run()
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(result, f, indent=2, sort_keys=True)
        f.write("\n")
    print(
        json.dumps(
            result.get("results", {"semantic_sha256": result["semantic_sha256"]}),
            sort_keys=True,
        )
    )
