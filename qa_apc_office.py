"""Offline 10-desk Codex/Office exercise. The lab receives only indices and prompt
digests. All prompts are computed independently from the sealed synthetic panel.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import contextlib
from io import BytesIO
from hashlib import sha256
from qa_apc_access import Reviewed, Roster
from itertools import groupby
import json
from pathlib import Path
import queue
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic_ns as clock

from central import Obsolete
from office_apc import digest
from office_apc_public import answer_body
from office_authority import Office
from office_codex import CodexChat, Evidence, Turn, drive
from office_hestia import instructions, source_review_required
from qa_apc_batches import packet
from qa_apc_day import desk, front, ordered, pairs, setup, task, unpack
from qa_apc_probe import one
from qa_model_candidates import require


def employee(m):
    return "c" + str(m["desk"][0]) + "-" + desk(m)


def prompt(row, phase):
    meta, old, common = row
    if phase == "read":
        _, view = Evidence(
            dict(question=old["question"], topics=["document"], facts=old["evidence"])
        ).prompt()
        return view
    if phase != "answer":
        raise ValueError("unsupported turn")
    return common if meta["public"] and front("notes", old) else old


def pin(row, phase):
    return digest(answer_body(prompt(row, phase), measure=True))


def serve(bench):
    # A parent process connects both ends with private anonymous pipes.
    # No TCP API, no user-supplied messages and no RPC that can execute Office actions.
    import select

    rows = list(pairs())
    authority, entries = setup(bench, rows)
    factory = packet(bench.host, "packet")
    scheduled = set()
    ready = set()
    lock = threading.Lock()
    ledger = bench.out / "office-model.jsonl"

    def reply(i, phase, key):
        try:
            meta = rows[i][0]
            if phase == "read":
                lease = bench.lease(f"read-{i}", employee(meta), adapter="tool-read")
                run = {"body": answer_body(prompt(rows[i], phase), measure=False)}
            else:
                lease, run = task(bench, authority, entries, rows[i], "notes", "office")
            stats, text = one(bench.port, bench.host, lease, run, factory=factory)
            allowed = meta["public"] and phase == "answer"
            require(allowed or stats["hit"] == 0, "private cache crossed scope")
            # The remote QA runner checks the read request as well as the
            # independent Office/Codex interpreter at the other end.
            choice = json.loads(text)
            if phase == "read":
                require(
                    choice == {"read": [1]} and type(choice["read"][0]) is int,
                    "missing read",
                )
            else:
                require(unpack(text, meta["gold"])["valid"], "wrong action")
            with lock:
                if phase == "read":
                    ready.add(i)
                print(
                    json.dumps(dict(i=i, phase=phase, **stats)), file=sink, flush=True
                )
                print(
                    json.dumps(dict(event="rpc", i=i, phase=phase, key=key, text=text)),
                    flush=True,
                )
        except Exception as exc:
            with lock:
                print(
                    json.dumps(
                        dict(
                            event="refused",
                            i=i,
                            phase=phase,
                            key=key,
                            error=type(exc).__name__,
                        )
                    ),
                    flush=True,
                )

    with ledger.open("x") as sink, ThreadPoolExecutor(max_workers=10) as pool:
        bench.report("office_armed", panel=len(rows))
        while True:
            if not select.select([sys.stdin], [], [], 240)[0]:
                raise TimeoutError("missing lab supervisor")
            raw = sys.stdin.buffer.raw.readline(165)
            if raw == b"done\n":
                break
            i, phase, key = json.loads(raw)
            require(
                type(i) is int
                and 0 <= i < len(rows)
                and phase in ("read", "answer")
                and key == pin(rows[i], phase),
                "unknown ticket",
            )
            with lock:
                require((i, phase) not in scheduled, "repeated step")
                require(phase == "read" or i in ready, "no receipt")
                scheduled.add((i, phase))
            pool.submit(reply, i, phase, key)
    bench.report("office_model_done", calls=len(scheduled), read=len(ready))


class Pipe:
    def __init__(self, child):
        self.child = child
        self.pending = {}
        self.lock = threading.Lock()
        self.armed = threading.Event()
        self.reader = threading.Thread(target=self.drain, daemon=True)
        self.reader.start()

    def drain(self):
        try:
            for line in self.child.stdout:
                msg = json.loads(line)
                if msg["event"] in ("rpc", "refused"):
                    with self.lock:
                        self.pending[msg["i"], msg["phase"]].put(msg)
                else:
                    print(json.dumps(msg), flush=True)
                    if msg["event"] == "office_armed":
                        self.armed.set()
        finally:
            with self.lock:
                for slot in self.pending.values():
                    slot.put(None)

    def infer(self, i, phase, key):
        target = (i, phase)
        with self.lock:
            require(
                self.armed.is_set()
                and self.reader.is_alive()
                and target not in self.pending,
                "private link unavailable",
            )
            inbox = self.pending[target] = queue.Queue()
            self.child.stdin.write((json.dumps([i, phase, key]) + "\n").encode())
            self.child.stdin.flush()
        msg = inbox.get(timeout=130)
        require(
            msg and msg["key"] == key and msg["event"] == "rpc", "unconfirmed decision"
        )
        return msg["text"]


class Reader(CodexChat):
    def __init__(self, binary, infer, rows):
        super().__init__("http://127.0.0.1:1/v1", "glimmer", binary)
        self.invoke = infer
        self.rows = rows
        self.allowed = {}
        self.receipts = {}
        self.gate = threading.Lock()
        self.active = self.peak = 0

    def generate(self, run, current):
        # Only synthetic source identity, plus the exact authorized Office version.
        started = clock()

        def check():
            if (
                clock() - started > 225_000_000_000
                or not current()
                or not self.configured()
            ):
                raise Obsolete("obsolete offline turn")

        check()
        identity = (run["owner"], run["_v"])
        with self.gate:
            require(
                identity in self.allowed and identity not in self.receipts,
                "not an enrolled attempt",
            )
            i = self.allowed[identity]
            receipt = dict(
                id=i, attempt=run["attempt"], start_ns=started, decisions_ns=[]
            )
            self.receipts[identity] = receipt
            self.active += 1
            self.peak = max(self.active, self.peak)
        try:
            (fact,) = run["facts"]
            m, old, _ = row = self.rows[i]
            require(
                employee(m) == identity[0]
                and fact["id"] == identity[1]
                and fact["audience"] == "private"
                and fact["text"] == old["evidence"][0]["text"]
                and run["question"] == old["question"]
                and run["topics"] == ["document"]
                and not source_review_required(fact["text"]),
                "out of scope",
            )
            self.review(i)
            turn = Turn(run)

            def infer(system, view):
                check()
                phase = "read" if not receipt["decisions_ns"] else "answer"
                require(
                    view == (prompt(row, "read") if phase == "read" else old)
                    and instructions(view)
                    == system
                    == instructions(prompt(row, phase)),
                    "unexpected role, evidence or action",
                )
                origin = clock()
                self.review(i)
                raw = self.invoke(i, phase, pin(row, phase))
                self.review(i)
                receipt["decisions_ns"].append([origin, clock()])
                check()
                return raw

            with self.runtime.session() as (proc, channel):
                receipt["opened_ns"] = clock()
                draft = drive(turn, proc, channel, infer, check)
            check()
            run["_codex_steps"] = receipt["steps"] = tuple(turn.steps)
            require(
                receipt["steps"] == ("hestia_read",)
                and len(receipt["decisions_ns"]) == 2,
                "unapproved tool loop",
            )
            receipt["ready_ns"] = clock()
            return draft
        finally:
            with self.gate:
                self.active -= 1


def exercise(binary, invoke, folder, slots=10, limit=None):
    from qa_glimmer_office import _codex_receipts

    require(slots in (2, 10), "reviewed workers")
    rows = list(pairs())
    group = defaultdict(list)
    docs = {}
    for i, (m, _, _) in enumerate(rows):
        group[m["scope"]].append(i)

    def project(k):
        return f"org{k[0]}-doc{k[1]}"

    acl = {project(k): [employee(rows[i][0]) for i in ids] for k, ids in group.items()}
    people = sorted({x for users in acl.values() for x in users})
    require(len(people) == 10 and len(acl) == 102, "panel")
    engine = Reader(binary, invoke, rows)
    answers = []
    with (
        TemporaryDirectory() as tmp,
        (folder / "office-answers.jsonl").open("x") as sink,
    ):
        app = Office(Path(tmp) / "office", engine, workers=slots)
        try:
            app.seed(people, acl, [])
            width = 10
            approvals = []
            for k, ids in group.items():
                owner = acl[project(k)][0]
                ref = project(k)
                doc = app.create(owner, ref, ref, "c-" + ref)["doc"]
                body = rows[ids[0]][1]["evidence"][0]["text"].encode()
                draft = app.draft(
                    owner, doc, BytesIO(body), None, "synthetic", "d-" + ref
                )["draft"]
                app.review(owner, doc, draft, "r-" + ref)
                version = app.publish(owner, doc, draft, None, "p-" + ref)["version"]
                docs[k] = doc, version
                for i in ids:
                    a = employee(rows[i][0])
                    if a != owner:
                        for action in ("discover", "read"):
                            app.rule(
                                owner,
                                doc,
                                "p:" + a,
                                action,
                                True,
                                None,
                                f"g-{i}-{action}",
                            )
                    require(app.read(a, doc, version) == body, "publication differs")
                    engine.allowed[a, version] = i

                if rows[ids[0]][0]["public"]:
                    approvals.append(
                        Reviewed(
                            doc,
                            owner,
                            str(k[0]),
                            ref,
                            frozenset(acl[ref]),
                            "approved-shared-note",
                            app.attachment(owner, doc).revision,
                            sha256(body).hexdigest(),
                        )
                    )
            roster = Roster(app, approvals)

            def review(i):
                meta, old, _ = rows[i]
                k = meta["scope"]
                doc, version = docs[k]
                if meta["public"]:
                    roster.validate(
                        doc,
                        employee(meta),
                        str(k[0]),
                        project(k),
                        version,
                        old["evidence"][0]["text"],
                    )
                else:
                    with app.cv:
                        require(
                            app.version(employee(meta), doc)["id"] == version,
                            "expired private document",
                        )

            engine.review = review

            def issue(i):
                m, old, _ = rows[i]
                doc, version = docs[m["scope"]]
                a = employee(m)
                query = (a, doc, old["question"], "latest", None, [], 240, 1, f"w-{i}")
                start = clock()
                task_id = app.watch(*query)["task"]
                require(app.watch(*query)["task"] == task_id, "duplicate request")
                while (state := app.report(a, task_id)["state"]) in (
                    "running",
                    "queued",
                ):
                    require(clock() - start < 235_000_000_000, "delivery timeout")
                    threading.Event().wait(0.01)
                end = clock()
                for other in people:
                    if a != other:
                        require(
                            not app.messages(other, task=task_id),
                            "private receipt crossed",
                        )
                record = engine.receipts.get((a, version), {})
                outcome = dict(
                    i=i,
                    submitted=start,
                    delivered=end,
                    state=state,
                    exact=False,
                    timings={
                        k: v for k, v in record.items() if k not in ("attempt", "id")
                    },
                )
                if state == "answered":
                    (reply,) = app.messages(a, task=task_id)
                    require(reply["evidence"] == [version], "wrong evidence version")
                    outcome.update(
                        exact=reply["text"].strip() == m["gold"],
                        hash=digest(reply["text"]),
                    )
                return outcome

            plan = ordered(rows)
            if limit:
                plan = plan[:limit]
            begin = clock()
            with ThreadPoolExecutor(max_workers=width) as pool:
                for _, wave in groupby(plan, key=lambda i: rows[i][0]["at"]):
                    for result in pool.map(issue, wave):
                        answers.append(result)
                        print(json.dumps(result), file=sink, flush=True)
            elapsed = clock() - begin
        finally:
            app.stop()
        verified = _codex_receipts(tmp, engine, engine.receipts)
        require(len(answers) == len(engine.receipts) == len(plan), "incomplete")
        report = dict(
            cases=len(answers),
            verified=verified,
            private_checks=len(answers) * 9,
            exact=sum(r["exact"] for r in answers),
            peak=engine.peak,
            slots=slots,
            elapsed=elapsed,
            wrong=[r["i"] for r in answers if not r["exact"]],
        )
        (folder / "office-summary.json").write_text(json.dumps(report))
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--slots", type=int, choices=[2, 10], default=10)
    parser.add_argument(
        "--server", type=Path, help="Local Python with the sealed TP2 lab installed"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("server_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    args.out.mkdir(mode=0o700)
    if args.dry_run:
        # Stub validates only the Office transaction and real Codex driver.
        rows = list(pairs())

        def fake(i, phase, key):
            require(key == pin(rows[i], phase), "protocol")
            return json.dumps(
                {"read": [1]} if phase == "read" else {"answer": rows[i][0]["gold"]}
            )

        print(exercise(args.codex, fake, args.out, args.slots, limit=12))
        return
    if args.server_args[:1] == ["--"]:
        args.server_args = args.server_args[1:]
    if not args.server or args.server_args.count("--action") != 1:
        parser.error("require a sealed offline lab or --dry-run")
    action = args.server_args[args.server_args.index("--action") + 1 :][:1]
    if (
        action not in (["office"], ["compact"])
        or any(v.startswith("--action=") for v in args.server_args)
        or "--serve-synthetic" not in args.server_args
    ):
        parser.error("require one synthetic office or compact lab")
    if action == ["compact"]:
        from qa_apc_dialogue import run_connected as runner
    else:
        runner = run_connected
    import subprocess

    argv = [
        str(args.server),
        "-ISB",
        str(Path(__file__).with_name("qa_apc_lab.py")),
        *args.server_args,
    ]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        runner(child, args.codex, args.out, args.slots)


def run_connected(child, binary, out, slots):
    pipe = Pipe(child)
    try:
        require(pipe.armed.wait(300), "model did not arm")
        print(json.dumps(exercise(binary, pipe.infer, out, slots)), flush=True)
    finally:
        with contextlib.suppress(OSError):
            child.stdin.write(b"done\n")
            child.stdin.close()
    require(child.wait(timeout=180) == 0, "lab exit")


if __name__ == "__main__":
    main()
