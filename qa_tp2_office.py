"""Opt-in loopback test of real stream withdrawal on a disposable synthetic Office."""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time

from central import encode
from inference import LocalChat
from office_authority import Office
from office_web import Server
from qa_backend import require
from qa_followup import COORDINATORS, inspect_desks, provision, ten_desks
from qa_host_load import transfer
from qa_model_candidates import TP2_SOURCES, parse
from qa_model_loopback import TokenStats


def synthetic_sheet():
    # A long, entirely fictional document. The queried release is in the middle.
    order = range(320)
    return "\n".join(
        f"item {i:03d} | approval {10000 + (719 * i + 3847) % 89999} | OK"
        for i in order
    )


def exercise(root, checkpoint, port, mib=250):
    require(checkpoint in parse(TP2_SOURCES.read_bytes()), "unknown checkpoint")
    require(type(port) is int and 0 < port < 65536, "loopback port")
    require(not root.exists(), "fresh synthetic authority required")
    root.mkdir(mode=0o700)
    client, _, _ = provision(root)
    clock = time.monotonic_ns
    elapsed = {}
    times = {}
    starts = Counter()
    pending = {p: threading.Event() for p in ("sales-b", "buyer")}
    release = threading.Event()
    usage = TokenStats(checkpoint)
    stream_results = {}
    version = {}
    jobs = {}

    def first(run, chunk):
        actor = run["owner"]
        times[actor + "_first"] = clock()
        if actor in pending:
            # Hold only this client's first fragment. The engine keeps running.
            pending[actor].set()
            if not release.wait(25):
                times[actor + "_timeout"] = clock()

    class MeasuredChat(LocalChat):
        def generate(self, run, current):
            who = run["owner"]
            starts[who] += 1
            times[who + "_begin"] = clock()
            try:
                answer = super().generate(
                    run,
                    current,
                    observe_tokens=usage.observe if who == "finance" else None,
                )
            except Exception as exc:
                stream_results[who] = type(exc).__name__
                raise
            else:
                stream_results[who] = "complete"
                return answer
            finally:
                times[who + "_end"] = clock()

    engine = MeasuredChat(
        f"http://127.0.0.1:{port}/v1",
        checkpoint,
        qwen_no_thinking=True,
        on_first_text=first,
    )
    office = Office(root, engine, workers=2)

    def intent(who, doc, text):
        jobs[who] = client.call(
            who,
            "watch",
            doc=doc,
            question=text,
            topics=[],
            selector="latest",
            pinned=None,
            ttl=180,
            budget=1,
            nonce=f"review-{who}",
        )["task"]

    def state(who):
        return client.call(who, "task", task=jobs[who])["state"]

    def document(who, text):
        identifier = client.call(who, "create", project="orders", title="Synthetic")[
            "doc"
        ]
        version[who] = client.issue(who, identifier, text)
        return identifier

    def during():
        intent("sales-b", a, "请逐条转写以下出货表，必须逐项写全。")
        intent("buyer", b, "请逐行按原顺序抄录全部的采购资料。")
        require(
            all(event.wait(12) for event in pending.values()), "no real first content"
        )
        intent(
            "finance",
            c,
            "仅返回 item 147 的五位 approval 编号。只写五位数字，不加其他文字。",
        )
        require(state("finance") == "queued", "two occupied workers")
        inspect_desks(ten_desks(client, elapsed=elapsed), COORDINATORS)
        # Deterministic work can still finish while both inference slots are busy.
        task = client.call(
            "finance",
            "field.follow",
            doc=c,
            topic="ready",
            confirmer="finance",
            ttl=300,
            budget=1,
            nonce="explicit-field",
        )["task"]
        jobs["field"] = task
        event = client.call(
            "finance",
            "field.set",
            doc=c,
            version=version["finance"],
            topic="ready",
            value="Friday",
            expected=0,
        )["event"]
        (mail,) = client.call("finance", "inbox", task=task)
        require(
            mail["evidence"] == [version["finance"], event]
            and mail["text"] == "Friday",
            "field result",
        )
        times["field"] = clock()
        times["revoke"] = clock()
        client.call("sales-a", "grant", active=False, **grant)
        times["revoked"] = clock()
        client.call("buyer", "cancel", task=jobs["buyer"], nonce="cancel-review")
        times["cancelled"] = clock()
        release.set()

    try:
        with Server(0, office) as server:
            worker = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}
            )
            worker.start()
            try:
                client.port = server.server_port
                lines = synthetic_sheet().splitlines()
                a = document("sales-a", "Dispatch\n" + "\n".join(lines[:80]))
                b = document("buyer", "Purchase\n" + "\n".join(lines[-80:]))
                c = document("finance", synthetic_sheet())
                grant = dict(doc=a, whom="p:sales-b", action="read", expires=None)
                client.call("sales-a", "grant", active=True, **grant)
                blob = transfer(client, root, times, mib, during)
                deadline = time.monotonic() + 40
                while (
                    state("finance") in {"queued", "running"}
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.04)
                require(
                    state("sales-b") == "blocked" and state("buyer") == "closed",
                    "terminal states",
                )
                for who in pending:
                    require(
                        not client.call(who, "inbox", task=jobs[who]),
                        "obsolete mail escaped",
                    )
                (answer,) = client.call("finance", "inbox", task=jobs["finance"])
                require(answer["evidence"] == [version["finance"]], "answer evidence")
            finally:
                release.set()
                server.shutdown()
                worker.join()
    finally:
        office.stop()

    audit = {}
    uri = (root / "ledger.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for k, t in jobs.items():
            [(outcome,)] = db.execute("SELECT state FROM attempts WHERE task=?", (t,))
            audit[k] = outcome
            require(
                db.execute("SELECT count(*) FROM mail WHERE task=?", (t,)).fetchone()
                == (int(k not in pending),),
                "unexpected persisted mail",
            )
    require(
        audit
        == {
            "sales-b": "obsolete",
            "buyer": "closed",
            "finance": "published",
            "field": "published",
        },
        "audit",
    )
    require(starts == {"sales-b": 1, "buyer": 1, "finance": 1}, "model call count")
    require(
        all(
            times["private_upload_paused"]
            < times[p + "_first"]
            < times["field"]
            <= times["revoke"]
            <= times["revoked"]
            <= times["cancelled"]
            <= times[p + "_end"]
            and p + "_timeout" not in times
            for p in pending
        ),
        "withdrawal order",
    )
    require(
        times["cancelled"] <= times["finance_begin"]
        and times["cancelled"] <= times["private_upload_resumed"],
        "queued order",
    )
    return dict(
        synthetic=True,
        checkpoint=checkpoint,
        starts=dict(starts),
        outcomes=audit,
        results=stream_results,
        withheld_mail=2,
        mail_after_loss=0,
        private_file=blob,
        clock_ns=times,
        desks_ns=elapsed,
        document_bytes=len(synthetic_sheet().encode()),
        answer_sha256=sha256(answer["text"].encode()).hexdigest(),
        exact=answer["text"].strip() == lines[147].split()[4],
        usage=usage.receipt(),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(mode=0o700, exist_ok=False)
    (args.out / "intent.json").write_text(
        encode({"checkpoint": args.checkpoint, "synthetic": True}) + "\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        result = exercise(Path(tmp) / "office", args.checkpoint, args.port)
        with (args.out / "result.json").open("x") as file:
            print(json.dumps(result, sort_keys=True), file=file)
