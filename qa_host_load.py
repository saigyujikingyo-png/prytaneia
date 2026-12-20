"""One synthetic authority, ten desks, two blocked model streams and a private transfer."""

import argparse
import base64
from collections import Counter
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection
from itertools import islice
from pathlib import Path
import sqlite3
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

from qa_backend import require, server
from qa_followup import provision, inspect_desks, take, COORDINATORS
from qa_shared_work import ten_desks
from qa_large_files import CHUNK, SIZE, payload
from qa_host import MIB


@contextmanager
def synthetic_chat(*, normal_text="synthetic acknowledgement"):
    """Observe peer EOF at a real local socket. Never forward prompts or use a model."""
    arrived = {name: threading.Event() for name in ("headers", "partial", "normal")}
    closed = {name: threading.Event() for name in ("headers", "partial")}
    seen = Counter()
    times = {}
    end = threading.Event()
    lock = threading.Lock()

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            view = json.loads(body["messages"][1]["content"])
            tag = view["question"]
            if tag not in arrived or body["model"] != "fixture" or not body["stream"]:
                self.send_error(400)
                return
            with lock:
                seen[tag] += 1
            if tag != "headers":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                text = "NOT-FINAL" if tag == "partial" else normal_text
                data = dict(choices=[dict(index=0, delta=dict(content=text))])
                self.wfile.write(("data: " + json.dumps(data) + "\n\n").encode())
                if tag == "normal":
                    self.wfile.write(
                        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                    )
                self.wfile.flush()
            times[tag] = time.monotonic_ns()
            arrived[tag].set()
            if tag in closed:
                self.connection.settimeout(0.1)
                while not end.is_set():
                    try:
                        if self.connection.recv(1):
                            return
                    except TimeoutError:
                        continue
                    except ConnectionResetError:
                        pass
                    times[tag + "_eof"] = time.monotonic_ns()
                    closed[tag].set()
                    return

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        server.daemon_threads = False
        thread = threading.Thread(
            target=server.serve_forever, kwargs=dict(poll_interval=0.02)
        )
        thread.start()
        try:
            yield server.server_port, arrived, closed, seen, times
        finally:
            end.set()
            server.shutdown()
            thread.join()


def until(predicate, label):
    deadline = time.monotonic() + 2
    while not predicate():
        require(time.monotonic() < deadline, label)
        time.sleep(0.01)


def transfer(client, root, times, mib, during):
    """Pause after the service has staged a chunk. This is deliberately not a throughput test."""
    size = mib * MIB
    require(2 * MIB < size <= SIZE, "invalid synthetic size")
    person = "export"
    metadata = base64.urlsafe_b64encode(
        json.dumps(
            dict(title="Synthetic private scan", ttl=1800, nonce="private-transfer")
        ).encode()
    )
    auth = {"Authorization": "Bearer " + client.tokens[person]}
    expected = hashlib.sha256()
    with closing(HTTPConnection("127.0.0.1", client.port, timeout=30)) as conn:
        conn.putrequest("POST", "/api/space.put")
        conn.putheader("Authorization", auth["Authorization"])
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(size))
        conn.putheader("Prytaneia-Metadata", metadata)
        conn.endheaders()
        for i, part in enumerate(islice(payload(), size // CHUNK), 1):
            expected.update(part)
            conn.send(part)
            if i == 4:
                until(
                    lambda: any(
                        p.stat().st_size >= CHUNK for p in (root / "staging").iterdir()
                    ),
                    "no server-side staged block",
                )
                times["private_upload_paused"] = time.monotonic_ns()
                during()
                times["private_upload_resumed"] = time.monotonic_ns()
        reply = conn.getresponse()
        require(reply.status == 200, "private transfer")
        item = json.loads(reply.read())["item"]
        times["private_upload_received"] = time.monotonic_ns()
    client.call("observer", "space.get", 404, item=item, binary=True)
    digest = hashlib.sha256()
    with closing(HTTPConnection("127.0.0.1", client.port, timeout=60)) as conn:
        conn.request(
            "POST",
            "/api/space.get",
            json.dumps(dict(item=item, binary=True)),
            {**auth, "Content-Type": "application/json"},
        )
        reply = conn.getresponse()
        require(
            reply.status == 200 and int(reply.getheader("Content-Length")) == size,
            "size mismatch",
        )
        count = 0
        while part := reply.read(CHUNK):
            digest.update(part)
            count += len(part)
    require(
        count == size and digest.digest() == expected.digest(), "streamed file mismatch"
    )
    require(not list((root / "staging").iterdir()), "abandoned upload")
    return dict(bytes=count, sha256=digest.hexdigest(), other_reader_status=404)


def exercise(root, mib):
    started = time.monotonic_ns()
    client, _, _ = provision(root)
    exits = []
    timings = {}
    reads = {}
    actions = []
    unrelated = {}
    tasks = {}

    def document(actor):
        doc = client.call(actor, "create", project="orders", title="Synthetic")["doc"]
        version = client.issue(actor, doc, "Fictional source")
        return doc, version

    def watch(who, doc, question):
        return client.call(
            who,
            "watch",
            doc=doc,
            question=question,
            topics=[],
            selector="latest",
            pinned=None,
            ttl=240,
            budget=1,
            nonce="track-" + question,
        )["task"]

    def state(who, task):
        return client.call(who, "task", task=task)["state"]

    def verify():
        require(state("sales-b", first) == "blocked", "revoked watch")
        require(state("buyer", second) == "closed", "withdrawn watch")
        for who, task in (("sales-b", first), ("buyer", second)):
            require(not client.call(who, "inbox", task=task), "old text escaped")
        (answer,) = client.call("finance", "inbox", task=third)
        require(
            answer["text"] == "synthetic acknowledgement"
            and answer["evidence"] == [current_version],
            "new task receipt",
        )

    with synthetic_chat() as (port, arrived, closed, seen, clock):
        with server(root, exits, fixture_port=port) as client.port:
            require(
                client.call("lead", "health")["backend"] == "local-chat:fixture",
                "fixture only",
            )
            source, _ = document("sales-a")
            grant = dict(doc=source, whom="p:sales-b", action="read", expires=None)
            client.call("sales-a", "grant", active=True, **grant)
            separate, _ = document("buyer")
            current, current_version = document("finance")
            first = watch("sales-b", source, "headers")
            second = watch("buyer", separate, "partial")
            require(
                all(arrived[tag].wait(2) for tag in closed), "missing blocked workers"
            )
            third = watch("finance", current, "normal")
            require(state("finance", third) == "queued", "workers not saturated")

            def coordinate():
                # Confirm the actual field subscription while both model reads are stuck.
                begin = len(client.calls)
                follow = client.call(
                    "finance",
                    "field.follow",
                    doc=current,
                    topic="ready",
                    confirmer="finance",
                    ttl=600,
                    budget=2,
                    nonce="confirmed",
                )["task"]
                tasks.update(
                    revoked=first, cancelled=second, queued=third, confirmation=follow
                )
                event = client.call(
                    "finance",
                    "field.set",
                    doc=current,
                    version=current_version,
                    topic="ready",
                    value="Friday",
                    expected=0,
                )["event"]
                (reply,) = client.call("finance", "inbox", task=follow)
                require(
                    reply["evidence"] == [current_version, event]
                    and reply["text"] == "Friday",
                    "deterministic mail",
                )
                document("maker")
                before = ten_desks(client, elapsed=reads.setdefault("both_busy", {}))
                inspect_desks(before, COORDINATORS)
                unrelated.update(
                    {
                        who: desk
                        for who, desk in before.items()
                        if who not in COORDINATORS
                    }
                )
                require(len(unrelated) == 7, "unrelated desks")
                take(client, "lead", "handle-shortage")
                after = ten_desks(client, elapsed=reads.setdefault("one_volunteer", {}))
                inspect_desks(after, ["lead"])
                require(
                    all(
                        before[who] == after[who]
                        for who in before
                        if who not in COORDINATORS
                    ),
                    "unrelated employee interrupted",
                )
                require(
                    not arrived["normal"].is_set()
                    and not any(s.is_set() for s in closed.values()),
                    "uncontrolled model progress",
                )
                actions.extend(client.calls[begin:])
                timings["revoke_start"] = time.monotonic_ns()
                client.call("sales-a", "grant", active=False, **grant)
                timings["revoke_received"] = time.monotonic_ns()
                require(closed["headers"].wait(2), "did not release revoked stream")
                require(arrived["normal"].wait(2), "third task starved")
                until(
                    lambda: state("finance", third) == "answered",
                    "no receipt for third task",
                )
                timings["answer_seen"] = time.monotonic_ns()
                require(not closed["partial"].is_set(), "other stream affected")
                timings["cancel_start"] = time.monotonic_ns()
                client.call("buyer", "cancel", task=second, nonce="close-watch")
                require(closed["partial"].wait(2), "did not release cancelled stream")
                verify()

            file = transfer(client, root, timings, mib, coordinate)
        with server(root, exits, fixture_port=port) as client.port:
            verify()
            reopened = ten_desks(client, elapsed=reads.setdefault("after_restart", {}))
            inspect_desks(reopened, ["lead"])
            require(
                all(reopened[who] == desk for who, desk in unrelated.items()),
                "changed after restart",
            )
        require(
            seen == {"headers": 1, "partial": 1, "normal": 1}, "unexpected re-execution"
        )
        timings.update(clock)
    # Reopen the authority after shutdown. Check individual attempts and the
    # ledger, including mail the API could otherwise hide after revocation.
    audit = {}
    uri = (root / "ledger.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for name, task in tasks.items():
            [(outcome,)] = db.execute(
                "SELECT state FROM attempts WHERE task=?", (task,)
            )
            audit[name] = outcome
            expected = int(name in ("queued", "confirmation"))
            require(
                db.execute("SELECT count(*) FROM mail WHERE task=?", (task,)).fetchone()
                == (expected,),
                "mail count",
            )
    require(
        audit
        == dict(
            revoked="obsolete",
            cancelled="closed",
            queued="published",
            confirmation="published",
        ),
        "attempt outcomes",
    )
    require(
        timings["private_upload_paused"]
        < timings["revoke_start"]
        <= timings["headers_eof"]
        and timings["revoke_start"]
        <= timings["normal"]
        <= timings["answer_seen"]
        <= timings["cancel_start"]
        <= timings["partial_eof"]
        <= timings["private_upload_resumed"],
        "timeline",
    )
    return dict(
        synthetic=True,
        model="loopback fixture",
        gpu="NOT_RUN",
        external_transactions=0,
        service_exits=exits,
        private_file=file,
        first_requests=dict(seen),
        attempts=audit,
        observer_clock_ns={k: v - started for k, v in timings.items()},
        workday_reads_ns=reads,
        while_stalled=actions,
        after_restart=dict(
            revoked="blocked",
            cancelled="closed",
            new_receipts=1,
            withdrawn_receipts=0,
            unrelated_desks_unchanged=len(unrelated),
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--size-mib", choices=(4, 250), default=4, type=int)
    args = parser.parse_args()
    with args.out.open("x") as out, tempfile.TemporaryDirectory() as work:
        result = exercise(Path(work), args.size_mib)
        json.dump(result, out, sort_keys=True, indent=2)
        out.write("\n")
        print(json.dumps(result["after_restart"]))
