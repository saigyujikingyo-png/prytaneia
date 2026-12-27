"""Synthetic 3 x 10 x 320-line exercise through the real Office queue."""

import argparse
from contextlib import closing
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time

from office_authority import Office
from office_codex import CodexChat
from office_models import DEFAULT_PROFILE, ProfileChat
from qa_model_candidates import require
from qa_model_loopback import TokenStats
from qa_tp2_capacity import sheets


def run_wave(app, wave, batch, calls):
    docs = {}
    for idx, (key, run, asked, expected) in enumerate(batch):
        actor = run["owner"]
        doc = app.create(actor, "sheets", run["subject"], "create" + str(wave))["doc"]
        body = run["facts"][0]["text"].encode()
        require(len(body.splitlines()) == 320, "synthetic sheet size")
        draft = app.draft(actor, doc, BytesIO(body), None, "test", "draft" + str(wave))[
            "draft"
        ]
        app.review(actor, doc, draft, "review" + str(wave))
        version = app.publish(actor, doc, draft, None, "pub" + str(wave))["version"]
        docs[actor] = (
            key,
            doc,
            version,
            run["question"],
            asked,
            expected,
            sha256(body).hexdigest(),
        )
    gate = threading.Barrier(11, timeout=12)
    clock = time.monotonic_ns

    def issue(actor):
        key, doc, version, question, asked, want, sheet = docs[actor]
        gate.wait()
        t0 = clock()
        request = (
            actor,
            doc,
            question,
            "latest",
            None,
            [],
            240,
            1,
            "watch" + str(wave),
        )
        job = app.watch(*request)["task"]
        require(app.watch(*request)["task"] == job, "duplicate submission")
        while (state := app.report(actor, job)["state"]) in ("running", "queued"):
            require(clock() - t0 < 180 * 10**9, "work timed out")
            time.sleep(0.01)
        ended = clock()
        count = 0
        for other in docs:
            if other != actor:
                require(not app.messages(other, task=job), "cross-desk delivery")
                count += 1
        row = dict(
            wave=wave,
            desk=actor,
            id=key,
            requested_row=asked,
            state=state,
            exact=False,
            isolated=count,
            submitted_ns=t0,
            delivered_ns=ended,
        )
        if state == "answered":
            (reply,) = app.messages(actor, task=job)
            require(reply["evidence"] == [version], "stale evidence")
            row.update(
                exact=reply["text"].strip() == want,
                returned_sha256=sha256(reply["text"].encode()).hexdigest(),
            )
        record = calls.get((actor, version))
        if record:
            require(record["sheet"] == sheet, "wrong evidence at model")
            row.update(record)
        return row

    with ThreadPoolExecutor(max_workers=10) as pool:
        tasks = [pool.submit(issue, k) for k in docs]
        queued = clock()
        gate.wait()
        rows = [future.result() for future in tasks]
    seconds = (max(r["delivered_ns"] for r in rows) - queued) / 1e9
    return dict(wave=wave, elapsed=seconds, rows=rows)


def _codex_receipts(tmp, engine, calls):
    """Match each synthetic Codex attempt to its committed tool receipt, even on a wrong answer."""
    path = Path(tmp) / "office" / "ledger.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        attempts = db.execute(
            "SELECT a.id, a.task, a.state, a.detail, a.evidence, t.owner, w.adapter "
            "FROM attempts a JOIN work w ON w.task=a.task JOIN tasks t ON t.id=a.task"
        ).fetchall()
    by_id = {
        row["attempt"]: (actor, version, row) for (actor, version), row in calls.items()
    }
    require(
        len({v[1] for v in attempts}) == len(attempts) == len(by_id) == len(calls),
        "missing or repeated attempt",
    )
    reads = 0
    for attempt, _, state, detail, evidence, owner, backend in attempts:
        require(attempt in by_id and backend == engine.name, "wrong attempt or model")
        actor, selected, record = by_id[attempt]
        require(
            actor == owner and json.loads(evidence) == [selected],
            "wrong owner or document version",
        )
        if state == "published":
            require(
                json.loads(detail) == {"tools": ["hestia_read"]}
                and record.get("steps") == ("hestia_read",)
                and len(record["decisions_ns"]) == 2,
                "expected one read and one answer",
            )
            reads += 1
    return reads


def exercise(engine, slots, out):
    require(type(slots) is int and slots in (2, 10), "slots")
    out.mkdir(mode=0o700)
    calls = {}
    pending = peak = 0
    lock = threading.Lock()
    original = engine.generate
    clock = time.monotonic_ns

    codex = isinstance(engine, CodexChat)
    local = threading.local()
    observer = engine.on_first_text

    def first(run, _):
        if codex:
            # The two decisions are separate streams on the current worker.
            # Do not retain the text or mark the tool decision as a visible answer.
            local.times.append(clock())
        else:
            calls[run["owner"], run["_v"]]["first_ns"] = clock()

    def measured(run, current):
        nonlocal pending, peak
        key = run["owner"], run["_v"]
        with lock:
            require(key not in calls, "second attempt")
            (fact,) = run["facts"]
            require(
                fact["id"] == key[1] and fact["audience"] == "private",
                "invalid authority",
            )
            row = calls[key] = dict(
                start_ns=clock(), sheet=sha256(fact["text"].encode()).hexdigest()
            )
            pending += 1
            peak = max(pending, peak)
        stats = TokenStats(engine.model)
        try:
            if codex:
                local.times = []
                row.update(attempt=run["attempt"], decisions_ns=local.times)
                answer = original(run, current)
                row["steps"] = run.get("_codex_steps")
                return answer
            answer = original(run, current, observe_tokens=stats.observe)
            row["usage"] = stats.receipt()
            return answer
        except Exception as e:
            row["error"] = type(e).__name__
            if stats.completion_count is not None:
                row["usage"] = stats.receipt()
            raise
        finally:
            row["end_ns"] = clock()
            with lock:
                pending -= 1

    engine.on_first_text = first
    engine.generate = measured
    with TemporaryDirectory() as tmp:
        app = None
        try:
            app = Office(Path(tmp) / "office", engine, workers=slots)
            actors = [f"desk-{i}" for i in range(10)]
            app.seed(actors, dict(sheets=actors), [])
            with (out / "waves.jsonl").open("x") as f:
                for wave, batch in enumerate(sheets(), 1):
                    print(
                        json.dumps(dict(wave=wave, intent=[e[0] for e in batch])),
                        file=f,
                        flush=True,
                    )
                    data = run_wave(app, wave, batch, calls)
                    print(json.dumps(data), file=f, flush=True)
                    require(
                        any(x["state"] == "answered" for x in data["rows"]),
                        "offline wave",
                    )
        finally:
            try:
                if app is not None:
                    app.stop()
            finally:
                engine.generate = original
                engine.on_first_text = observer
        if codex:
            reads = _codex_receipts(tmp, engine, calls)
    rows = [
        r
        for line in (out / "waves.jsonl").read_text().splitlines()
        for r in json.loads(line).get("rows", [])
    ]
    require(len(rows) == 30 and len(calls) <= 30 and peak <= slots, "bad population")
    ids = [row["usage"]["response_id_sha256"] for row in rows if "usage" in row]
    require(len(ids) == len(set(ids)), "server response ID reused")
    result = dict(
        model=engine.model,
        slots=slots,
        peak_adapter=peak,
        rows=len(rows),
        attempts=len(calls),
        correct=sum(x["exact"] for x in rows),
        answered=sum(r["state"] == "answered" for r in rows),
        isolation_checks=sum(x["isolated"] for x in rows),
        wrong_row_slots=[
            (r["wave"], r["desk"], r["requested_row"]) for r in rows if not r["exact"]
        ],
    )
    if codex:
        require(result["answered"] == reads, "unmatched delivery")
        result.update(
            backend=engine.name,
            committed_reads=reads,
            observed_decisions=sum(len(r["decisions_ns"]) for r in calls.values()),
        )
    with (out / "summary.json").open("x") as f:
        print(json.dumps(result), file=f)
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--port", type=int, required=True)
    cli.add_argument("--profile", choices=("glimmer",), default=DEFAULT_PROFILE.key)
    cli.add_argument(
        "--codex-bin", type=Path, help="Use a fresh isolated Codex runtime per task"
    )
    cli.add_argument("--slots", type=int, choices=(2, 10), required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    base = f"http://127.0.0.1:{args.port}/v1"
    chat = (
        CodexChat(base, args.profile, args.codex_bin)
        if args.codex_bin is not None
        else ProfileChat(base, args.profile)
    )
    print(json.dumps(exercise(chat, args.slots, args.out)))
