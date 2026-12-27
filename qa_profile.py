"""Two synthetic documents through the real office CLI. Never accepts a live store."""

import argparse
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import time

from central import encode
from office_models import DEFAULT_PROFILE, PROFILES, model_argument, profile
from qa_backend import server, require
from qa_followup import provision


CASES = (
    ("sales-a", "sales-b", "81452"),
    ("finance", "finance", "23967"),
)


def exercise(path, port, *, key=DEFAULT_PROFILE.key, codex_bin=None):
    selected = profile(key)
    require(not path.exists(), "fresh synthetic store required")
    client, _, _ = provision(path)
    exits, jobs, answers = [], {}, {}
    with server(
        path, exits, fixture_port=port, profile=selected.key, codex_bin=codex_bin
    ) as api:
        client.port = api
        health = client.call("lead", "health")
        backend = selected.codex_adapter if codex_bin else selected.adapter
        require(
            health == {"backend": backend, "compute": {"status": "configured"}},
            "selected model",
        )
        for author, actor, expected in CASES:
            doc = client.call(author, "create", project="orders", title="Synthetic")[
                "doc"
            ]
            version = client.issue(author, doc, f"item 041 | approval {expected} | OK")
            if actor != author:
                grant = dict(doc=doc, whom="p:" + actor, action="read", expires=None)
                client.call(author, "grant", active=True, **grant)
            task = client.call(
                actor,
                "watch",
                doc=doc,
                question="仅返回 item 041 的五位 approval 编号。只写五位数字，不加其他文字。",
                topics=[],
                selector="latest",
                pinned=None,
                ttl=180,
                budget=1,
                nonce=selected.key + "-" + actor,
            )["task"]
            jobs[actor] = task, version, expected

        deadline = time.monotonic() + 100
        for actor, (task, version, expected) in jobs.items():
            while (state := client.call(actor, "task", task=task)["state"]) in (
                "queued",
                "running",
            ):
                require(time.monotonic() < deadline, "task timeout")
                time.sleep(0.05)
            require(state == "answered", f"{actor} task stopped in {state}")
            (row,) = client.call(actor, "inbox", task=task)
            require(row["evidence"] == [version], "wrong document version")
            require(
                not client.call("lead", "inbox", task=task), "mail visible across desks"
            )
            answers[actor] = dict(
                task=task,
                version=version,
                sha256=sha256(row["text"].encode()).hexdigest(),
                exact=row["text"].strip() == expected,
            )

        client.call("sales-a", "grant", active=False, **grant)
        old = client.call("sales-b", "inbox", task=jobs["sales-b"][0])
        require(
            old and all(x["text"] is None and not x["evidence"] for x in old),
            "stale mail",
        )
        (kept,) = client.call("finance", "inbox", task=jobs["finance"][0])
        require(
            sha256(kept["text"].encode()).hexdigest() == answers["finance"]["sha256"]
            and kept["evidence"] == [jobs["finance"][1]],
            "unrelated mail changed",
        )

    with closing(
        sqlite3.connect((path / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)
    ) as db:
        for task, _, _ in jobs.values():
            attempts = db.execute(
                "SELECT state FROM attempts WHERE task=?", (task,)
            ).fetchall()
            require(attempts == [("published",)], "missing or repeated attempt")
            require(
                db.execute("SELECT adapter FROM work WHERE task=?", (task,)).fetchone()
                == (backend,),
                "wrong persisted adapter",
            )
    return dict(
        synthetic=True,
        backend=backend,
        answers=answers,
        api_exit=exits,
        other_inboxes_empty=True,
        withdrawn_hidden=True,
        unaffected_readable=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--profile",
        type=model_argument,
        choices=tuple(PROFILES),
        default=DEFAULT_PROFILE.key,
    )
    parser.add_argument("--codex-bin", type=Path, help="Use the isolated Codex harness")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    require(0 < args.port <= 65535, "invalid loopback port")
    args.out.mkdir(mode=0o700, exist_ok=False)
    (args.out / "intent.json").write_text(
        encode(dict(model=profile(args.profile).served, synthetic=True)) + "\n"
    )
    with tempfile.TemporaryDirectory() as work:
        result = exercise(
            Path(work).resolve() / "authority",
            args.port,
            key=args.profile,
            codex_bin=args.codex_bin,
        )
    with (args.out / "result.json").open("x") as out:
        print(encode(result), file=out)
    require(
        all(x["exact"] for x in result["answers"].values()), "incorrect approval code"
    )


if __name__ == "__main__":
    main()
