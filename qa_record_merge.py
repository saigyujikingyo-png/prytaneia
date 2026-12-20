"""Offline Office Git cross-check and ten-person drill. Requires Git for QA only."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import io
from itertools import count, product
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time

from central import encode
from office_authority import Offline, Office
from office_merge import RIGHTS, compare
from office_records import FORMAT
from qa_backend import require, server
from qa_coordination import Client


def git_cells(root):
    """Treat one field as a complete one-line file. No index, clone or repository."""
    alternatives = ("甲", "乙", "丙")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CEILING_DIRECTORIES": str(root.parent),
    }
    git = (
        subprocess.run(
            ["git", "--version"], cwd=root, env=env, check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )
    expected = {}
    for triple in product(alternatives, repeat=3):
        files = ("base", "draft", "current")
        for path, value in zip(files, triple, strict=True):
            (root / path).write_bytes((value + "\n").encode())
        p = subprocess.run(
            ["git", "merge-file", "-p", "current", "base", "draft"],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=4,
            check=False,
        )
        require(p.returncode in (0, 1), "Git comparison failed")
        expected[triple] = (
            None if p.returncode else p.stdout.decode().removesuffix("\n")
        )

    cases = conflicts = 0
    keys = ("date", "port", "note")
    for rows in product(expected, repeat=len(keys)):
        base, draft, current = (
            dict(zip(keys, column, strict=True)) for column in zip(*rows, strict=True)
        )
        fields = {k: expected[r] for k, r in zip(keys, rows, strict=True)}
        blocked = {k for k, v in fields.items() if v is None}
        changes, actual = compare(base, draft, current, ())
        require(
            {k for k, v in changes.items() if v == "conflict"} == blocked,
            "conflict set",
        )
        require(actual == (None if blocked else fields), "combined values")
        cases += 1
        conflicts += bool(blocked)
    return dict(
        version=git,
        one_field_calls=len(expected),
        combinations=cases,
        conflicting=conflicts,
        clean=cases - conflicts,
    )


# Nine concurrent draft authors, one synthetic reviewer. Each edits the same order.
ORIGINAL = dict(
    date="Mon",
    packaging="box",
    port="P1",
    shelf="G1",
    lot="L1",
    checks="four",
    terms="T1",
)
OFFICIAL = dict(ORIGINAL, date="Tue")
EDIT = {
    "sales": ("date", "Wed"),
    "planning": ("date", "Fri"),
    "supplier": ("date", "Tue"),
    "packing": ("packaging", "pallet"),
    "logistics": ("port", "P2"),
    "warehouse": ("shelf", "G2"),
    "production": ("lot", "L2"),
    "quality": ("checks", "six"),
    "finance": ("terms", "T2"),
}
REVIEWER = "manager"
READY = list(EDIT)[3:]


def record(fields):
    return encode(dict(format=FORMAT, id="synthetic", fields=fields))


def prepare(path):
    office = Office(path, Offline(), workers=0)
    try:
        people = [*EDIT, REVIEWER]
        tokens = office.seed(people, {"works": people})
        counter = count()

        def nonce():
            return f"seed-{next(counter)}"

        doc = office.create(REVIEWER, "works", "Synthetic order", nonce())["doc"]

        def submit(who, fields, base):
            raw = io.BytesIO(record(fields).encode())
            v = office.draft(who, doc, raw, base, "synthetic", nonce())["draft"]
            office.review(REVIEWER, doc, v, nonce())
            return v

        def publish(fields, parent):
            return office.publish(
                REVIEWER, doc, submit(REVIEWER, fields, parent), parent, nonce()
            )["version"]

        for who in EDIT:
            for permission in RIGHTS:
                office.rule(REVIEWER, doc, "p:" + who, permission, True, None, nonce())
        base = publish(ORIGINAL, None)
        branches = {
            who: submit(who, dict(ORIGINAL, **{k: v}), base)
            for who, (k, v) in EDIT.items()
        }
        head = publish(OFFICIAL, base)
        return Client(tokens), doc, base, branches, head
    finally:
        office.stop()


def together(pool, names, fn):
    start = threading.Barrier(len(names))

    def worker(name):
        start.wait(timeout=8)
        return name, fn(name)

    return dict(pool.map(worker, names))


def drill(path, rotation, exits, counts, times, *, eager):
    client, doc, base, branches, head = prepare(path)
    call = client.call
    plan_op, create_op = "record.merge.plan", "record.merge.create"
    expected = OFFICIAL.copy()
    queue = READY[rotation:] + READY[:rotation]

    def check(who):
        started = time.monotonic_ns()
        result = call(who, plan_op, doc=doc, draft=branches[who])
        times[plan_op].append(time.monotonic_ns() - started)
        return result

    def confirm(who, plan, nonce):
        args = dict(doc=doc, draft=branches[who], pin=plan["pin"], nonce=nonce)
        started = time.monotonic_ns()
        reply = call(who, create_op, **args)
        times[create_op].append(time.monotonic_ns() - started)
        started = time.monotonic_ns()
        replay = call(who, create_op, **args)
        times["receipt_retry"].append(time.monotonic_ns() - started)
        require(reply == replay, "changed receipt")
        return reply["draft"]

    def check_current():
        raw = call(REVIEWER, "read", doc=doc)["text"]
        require(raw == record(expected), "published fields")

    with server(path, exits) as client.port, ThreadPoolExecutor(len(EDIT)) as pool:
        for branch in branches.values():
            call(REVIEWER, "publish", 409, doc=doc, v=branch, expected=base)
            counts["old_publications_blocked"] += 1
        plans = together(pool, list(EDIT), check)
        for who, plan in plans.items():
            state = (
                "ready"
                if who in READY
                else "already_current"
                if who == "supplier"
                else "conflict"
            )
            require(
                plan["state"] == state and plan["head"] == head,
                "incorrect classification",
            )
            counts[state] += 1
            if who not in READY:
                call(
                    who,
                    create_op,
                    409,
                    doc=doc,
                    draft=branches[who],
                    pin=plan["pin"],
                    nonce="blocked",
                )

        # Both schedules check every original pin and require a fresh review.
        # Only the timing of creating and reviewing candidates differs.
        def review(candidate):
            call(REVIEWER, "publish", 409, doc=doc, v=candidate, expected=head)
            call(REVIEWER, "review", doc=doc, draft=candidate)
            counts["unreviewed_blocked"] += 1

        early = queue if eager else queue[:1]
        new = together(pool, early, lambda who: confirm(who, plans[who], "first"))
        require(len(set(new.values())) == len(early), "mixed owner")
        check_current()
        for candidate in new.values():
            review(candidate)
        initial = head
        for i, who in enumerate(queue):
            if not i:
                candidate = new[who]
            else:
                if eager:
                    call(
                        REVIEWER, "publish", 409, doc=doc, v=new[who], expected=initial
                    )
                call(
                    who,
                    create_op,
                    409,
                    doc=doc,
                    draft=branches[who],
                    pin=plans[who]["pin"],
                    nonce="obsolete",
                )
                counts["stale_confirmations_blocked"] += 1
                plan = check(who)
                require(
                    plan["state"] == "ready" and plan["head"] == head, "changed branch"
                )
                candidate = confirm(who, plan, "refresh")
                review(candidate)
            k, v = EDIT[who]
            expected[k] = v
            require(
                call(REVIEWER, "read", doc=doc, v=candidate)["text"]
                == record(expected),
                "wrong draft",
            )
            head = call(REVIEWER, "publish", doc=doc, v=candidate, expected=head)[
                "version"
            ]
            counts["reviewed_changes_published"] += 1
            check_current()

    office = Office(path, Offline(), workers=0)
    try:
        require(
            office.read(REVIEWER, doc).decode() == record(expected), "restart contents"
        )
        require(office.one("PRAGMA integrity_check")[0] == "ok", "integrity")
        require(not office.one("PRAGMA foreign_key_check"), "foreign key")
        n, reviewed, published = office.one(
            """SELECT count(*),count(r.draft),count(p.id) FROM versions v
               LEFT JOIN reviews r ON r.draft=v.id
               LEFT JOIN versions p ON p.doc=v.doc AND p.source=v.id AND p.kind='published'
               WHERE v.doc=? AND v.kind='draft' AND v.source LIKE 'merge:%'""",
            (doc,),
        )
        require(n == len(READY) + len(early) - 1, "duplicate or missing draft")
        require(n == reviewed and published == len(READY), "ledger disagreement")
        counts["distinct_candidates"] += n
        counts["new_reviews"] += reviewed
        counts["reviews_superseded_before_publication"] += reviewed - published
        counts["reopened_orders"] += 1
        settings = {
            k: office.one("PRAGMA " + k)[0]
            for k in ("journal_mode", "locking_mode", "synchronous")
        }
        return settings, office.read(REVIEWER, doc)
    finally:
        office.stop()


def run():
    def sample(ns):
        p95 = sorted(ns)[(95 * len(ns) + 99) // 100 - 1]
        return dict(n=len(ns), p95_ms=p95 / 1e6)

    modes = ("review_all_first", "review_at_publication")
    counts = {mode: Counter() for mode in modes}
    times = {
        mode: {"record.merge.plan": [], "record.merge.create": [], "receipt_retry": []}
        for mode in modes
    }
    exits = []
    settings = None
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        oracle = git_cells(root)
        for rotation in range(len(READY)):
            pair = []
            for mode in reversed(modes) if rotation % 2 else modes:
                config, contents = drill(
                    root / f"{mode}-{rotation}",
                    rotation,
                    exits,
                    counts[mode],
                    times[mode],
                    eager=mode == modes[0],
                )
                if settings is None:
                    settings = config
                require(settings == config, "different database configurations")
                pair.append(contents)
            require(pair[0] == pair[1], "different outcomes across review orders")
    return dict(
        scope="synthetic HTTP loopback with inference off, rotated first publisher and alternating schedules",
        git=oracle,
        people=len(EDIT) + 1,
        matched_final_orders=len(READY),
        service_exits=exits,
        sqlite=sqlite3.sqlite_version,
        settings=settings,
        observations=counts,
        successful_http={
            mode: {op: sample(ns) for op, ns in rows.items()}
            for mode, rows in times.items()
        },
    )


if __name__ == "__main__":
    print(json.dumps(run(), indent=2, sort_keys=True))
