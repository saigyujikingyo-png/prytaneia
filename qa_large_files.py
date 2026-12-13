"""Opt-in full-size synthetic file regression. Linux loopback, model off."""

import argparse
import base64
import hashlib
import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import resource
import tempfile
import threading
import time

from office_authority import Office, Offline
from office_storage import MAX_FILE
from qa_backend import require, server

SIZE = 250 * 1024 * 1024
CHUNK = 256 * 1024
CLIENTS = 10


def payload():
    for i in range(SIZE // CHUNK):
        yield hashlib.shake_256(f"synthetic-block-{i}".encode()).digest(CHUNK)


def exercise(root):
    require(MAX_FILE == SIZE, "unexpected file boundary")
    data = root / "runtime"
    people = [f"member{i}" for i in range(CLIENTS)]
    owner, production = people[:2]
    setup = Office(data, engine=Offline(), workers=0)
    try:
        tokens = setup.seed(people, {"team": people}, [("all", "team", people)])
        doc = setup.create(owner, "team", "Synthetic drawing", "new")["doc"]
        setup.rule(owner, doc, "g:all", "download", True, None, "share")
        for action in ("read", "publish"):
            setup.rule(
                owner, doc, "p:" + production, action, True, None, "add-" + action
            )
    finally:
        setup.stop()
    exits, times = [], {}

    def client():
        return http.client.HTTPConnection("127.0.0.1", port, timeout=90)

    def request(op, *, actor=owner, **params):
        with closing(client()) as c:
            c.request(
                "POST",
                "/api/" + op,
                json.dumps(params),
                {
                    "Authorization": "Bearer " + tokens[actor],
                    "Content-Type": "application/json",
                },
            )
            reply = c.getresponse()
            require(reply.status == 200, op + " " + str(reply.status))
            return json.loads(reply.read())

    def send(op, params, length=SIZE):
        start = time.perf_counter()
        with closing(client()) as c:
            c.putrequest("POST", "/api/" + op)
            c.putheader("Authorization", "Bearer " + tokens[owner])
            c.putheader("Content-Type", "application/octet-stream")
            c.putheader("Content-Length", str(length))
            metadata = base64.urlsafe_b64encode(json.dumps(params).encode()).decode()
            c.putheader("Prytaneia-Metadata", metadata)
            c.endheaders()
            if length > SIZE:
                require(
                    c.getresponse().status == 413, "oversize should reject before body"
                )
                return
            h = hashlib.sha256()
            for part in payload():
                h.update(part)
                c.send(part)
            reply = c.getresponse()
            require(reply.status == 200, op + " upload " + str(reply.status))
            receipt = json.loads(reply.read())
            times[op] = time.perf_counter() - start
            return receipt, h.hexdigest()

    def receive(person, op, params, on_first=None):
        with closing(client()) as c:
            c.request(
                "POST",
                "/api/" + op,
                json.dumps(params),
                {
                    "Authorization": "Bearer " + tokens[person],
                    "Content-Type": "application/json",
                },
            )
            reply = c.getresponse()
            require(reply.status == 200, op + " " + str(reply.status))
            require(
                reply.getheader("Content-Type") == "application/octet-stream", "MIME"
            )
            require(int(reply.getheader("Content-Length")) == SIZE, "declared size")
            count, h = 0, hashlib.sha256()
            while part := reply.read(CHUNK):
                if count == 0 and on_first:
                    on_first()
                h.update(part)
                count += len(part)
            require(count == SIZE and h.hexdigest() == digest, "download integrity")
            return count

    space = dict(title="Private drawing", ttl=3600, nonce="space")
    draft = dict(doc=doc, parent=None, source="manual", nonce="draft")
    with server(data, exits) as port:
        require(request("health")["backend"] == "off", "inference must be off")
        send("space.put", space, SIZE + 1)
        send("draft", draft, SIZE + 1)
        receipt, digest = send("space.put", space)
        item = receipt["item"]
        start = time.perf_counter()
        receive(owner, "space.get", {"item": item, "binary": True})
        times["space.get"] = time.perf_counter() - start
        via_space = request(
            "space.draft", item=item, doc=doc, parent=None, nonce="promote"
        )
        request("space.clear", item=item, nonce="clear")
        direct, again = send("draft", draft)
        require(digest == again, "uploaded data diverged")
        diff = request("diff", doc=doc, left=via_space["draft"], right=direct["draft"])
        require(diff == {"type": "binary", "equal": True}, "binary diff")
        request("review", doc=doc, draft=via_space["draft"], nonce="review")
        version = request(
            "publish", doc=doc, v=via_space["draft"], expected=None, nonce="publish"
        )["version"]
        start = time.perf_counter()
        receive(owner, "download", {"doc": doc})
        times["download"] = time.perf_counter() - start
        for actor in (owner, production):
            request(
                "shipment.follow",
                actor=actor,
                doc=doc,
                ttl=3600,
                budget=4,
                nonce="watch",
            )
        promised = request(
            "field.set",
            doc=doc,
            version=version,
            topic="ship.promised",
            value="2031-10-12",
            expected=0,
            nonce="sales",
        )["event"]

    # The second clean process must reopen the durable references.
    with server(data, exits) as port:
        barrier = threading.Barrier(CLIENTS, timeout=15)

        def confirm_during_transfer():
            # The first binary block is already with the receiver. Exercise
            # live coordination on the same head while the stream stays open.
            started = time.perf_counter()
            earliest = request(
                "field.set",
                actor=production,
                doc=doc,
                version=version,
                topic="ship.earliest",
                value="2031-10-15",
                expected=0,
                nonce="production",
            )["event"]
            for actor in (owner, production):
                (notice,) = request("inbox", actor=actor)
                require(
                    notice["evidence"] == [version, earliest, promised],
                    "wrong evidence",
                )
                require(
                    notice["shipment"]["days"] == 3, "expected a three-day conflict"
                )
            times["confirm_and_read_both_inboxes"] = time.perf_counter() - started
            require(request("inbox", actor=people[2]) == [], "unexpected recipient")

        def concurrent(person):
            barrier.wait()
            return receive(
                person,
                "download",
                {"doc": doc},
                confirm_during_transfer if person == production else None,
            )

        start = time.perf_counter()
        with ThreadPoolExecutor(CLIENTS) as pool:
            counts = list(pool.map(concurrent, people))
        times["concurrent"] = time.perf_counter() - start
        request(
            "field.set",
            doc=doc,
            version=version,
            topic="ship.promised",
            value="2031-10-15",
            expected=promised,
            nonce="correction",
        )
        for actor in (owner, production):
            rows = request("inbox", actor=actor)
            require(
                len(rows) == 2 and all(row["kind"] == "withdrawn" for row in rows),
                "stale conflict after correction",
            )
    require([p.name for p in (data / "objects").iterdir()] == [digest], "object reuse")
    require(not list((data / "staging").iterdir()), "staging cleanup")
    require(exits == [0, 0], "service exits")
    return {
        "scope": "synthetic HTTP on loopback, Linux CPU, production LAN NOT_RUN",
        "file_bytes": SIZE,
        "sha256": digest,
        "oversize_prebody_rejections": 2,
        "verified_downloads": {"private": 1, "published": 1, "parallel": len(counts)},
        "concurrent_bytes": sum(counts),
        "stored_objects": 1,
        "exits": exits,
        "shipment": {
            "conflict_days": 3,
            "verified_inboxes": 2,
            "withdrawals": 2,
            "uninvolved_inboxes_checked_empty": 1,
        },
        "max_child_rss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
        "loopback_seconds_including_client_work": {
            key: round(value, 6) for key, value in times.items()
        },
        "payload_only_lower_bound_seconds_for_all_clients": {
            str(speed) + "Gbps": round(8 * sum(counts) / (speed * 1e9), 6)
            for speed in (1, 2.5, 10)
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        report = exercise(Path(tmp))
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2, sort_keys=True)
        out.write("\n")
