"""Max-size synthetic read, issuer renewal after restart, binary employee delivery."""

import argparse
from contextlib import closing, contextmanager, ExitStack
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_authority import Office, Offline
from office_storage import MAX_FILE
from office_wedrive import CHUNK, Folder, Original
from qa_backend import require
from qa_coordination import Client
from qa_enterprise import Tenant, enroll, workplace
from qa_pipeline_inputs import entry, listing
from qa_pipeline_recovery import high_water_kib
from qa_provider import Response, certificate
from qa_workweek_recovery import blocks


def submit(client, op, status, **request):
    with closing(HTTPConnection("127.0.0.1", client.port, timeout=65)) as conn:
        start = time.monotonic_ns()
        conn.request(
            "POST",
            "/api/" + op,
            encode(request),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + client.tokens["qa"],
            },
        )
        reply = conn.getresponse()
        require(reply.status == status, (op, reply.status))
        if op == "space.get":
            require(reply.getheader("Content-Length") == str(MAX_FILE), "file size")
            digest = hashlib.sha256()
            while part := reply.read(65536):
                digest.update(part)
            result = digest.hexdigest()
        else:
            result = json.loads(reply.read())
        return result, round((time.monotonic_ns() - start) * 1e-6, 3)


def read(root, *, interrupt):
    whole = hashlib.sha256()
    checkpoints = []
    for offset, part in enumerate(blocks(MAX_FILE)):
        whole.update(part)
        checkpoints.append(
            (offset * CHUNK, len(part), hashlib.sha256(part).hexdigest())
        )
    cut = 9 * CHUNK
    recorded = []

    def observe(point):
        if point != "drive-after-checkpoint":
            return
        state, progress, error = a.one(
            "SELECT state,progress,error FROM drive_runs WHERE id=?", (run,)
        )
        if not error and state in ("read", "assemble"):
            row = a.one(
                "SELECT offset,bytes,blob FROM drive_parts WHERE run=? ORDER BY offset DESC LIMIT 1",
                (run,),
            )
            require(row[0] + row[1] == progress, "progress gap")
            recorded.append(tuple(row))

    with closing_service(root) as a:
        _, doc, _, _ = enroll(a)
    with (
        Tenant().serve(certificate(root / "tls"), time.time, doc) as t,
        ExitStack() as stack,
    ):
        t.overrides["catalog"] = lambda: Response(
            listing(entry(file_size=MAX_FILE, file_name="large.bin"))
        )
        folder = Folder("qa", "factory", doc, "offer", t.user, "room", "folder", 1)
        a = stack.enter_context(closing_service(root))
        client = Client({"qa": t.credential(a)})
        ws, port, _ = stack.enter_context(workplace(a, t, client))
        ref = client.call("qa", "workspace.open")["session"]
        token = ws.for_host(ref).token
        expires = a.now() + 900
        feed = a.drive.authorize(token, folder, expires)
        scan = a.drive.scan("qa", feed, "scan")["run"]
        client.call("qa", "workspace.read", job=port.offer(ref, scan))
        item = a.drive.catalog("qa", feed, scan)["entries"][0]
        source = Original(
            item["remote"], item["edition"], item["bytes"], whole.hexdigest()
        )
        run = a.drive.select("qa", feed, scan, source, "select")["run"]
        earlier = set()
        cut_ms = None
        if interrupt:
            t.overrides["bytes"] = lambda: Response(b"", stream=(MAX_FILE, blocks(cut)))
            first = port.offer(ref, run)
            a.fault = observe
            _, cut_ms = submit(client, "workspace.read", 503, job=first)
            partial = client.call("qa", "drive.status", run=run)
            require(
                partial["progress"] == cut
                and partial["error"] == "read-interrupted"
                and not partial["item"],
                "incomplete download was published",
            )
            require(
                recorded == checkpoints[:9] and t.calls.count("bytes") == 1,
                "hidden retry",
            )
            pending = port.offer(ref, run)

            earlier.update((first, pending))
            stack.close()
            a = stack.enter_context(closing_service(root))
            ws, port, _ = stack.enter_context(workplace(a, t, client))
            client.call("qa", "drive.status", 401, run=run)
            require(
                client.call("qa", "workspace.open")["session"] == ref, "session drift"
            )
            client.call("qa", "workspace.read", 404, job=pending)
            client.call("qa", "drive.status", 404, run=run)
            token = ws.for_host(ref).token
            require(
                a.drive.authorize(token, folder, expires) == feed
                and a.drive.expected_original(token, run) == source,
                "wrong source after restart",
            )
        t.overrides["bytes"] = lambda: Response(
            b"", stream=(MAX_FILE, blocks(MAX_FILE))
        )
        a.fault = observe
        job = port.offer(ref, run)
        require(job not in earlier, "reused handle")
        result, resume_ms = submit(client, "workspace.read", 200, job=job)
        require(
            result["run"] == run
            and result["steps"]
            == len(checkpoints) + 2 - (cut // CHUNK if interrupt else 0),
            "wrong delivery or budget",
        )
        state = client.call("qa", "drive.status", run=run)
        require(
            recorded == checkpoints
            and state["state"] == "complete"
            and state["original_sha256"] == source.sha256
            and not a.one("SELECT 1 FROM drive_parts"),
            "incomplete checkpoints, got " + state["state"],
        )
        report = client.call("qa", "drive.report", run=run)
        require(report["disposition"] == "review", "binary accepted without review")
        digest, delivery_ms = submit(
            client, "space.get", 200, item=state["item"], binary=True
        )
        require(digest == whole.hexdigest(), "wrong file")
        a.drive.withdraw(feed)
        client.call("qa", "space.get", 404, item=state["item"], binary=True)
        require(
            t.calls == ["catalog"] + ["download", "bytes"] * (1 + int(interrupt))
            and len(t.exchanges) == len(set(t.used)) == 2 + int(interrupt),
            "grant or data replay",
        )
        return dict(
            bytes=MAX_FILE,
            sha256=digest,
            chunk=CHUNK,
            committed_blocks=len(recorded),
            final_read_budget=result["steps"],
            interrupted_at=partial["progress"] if interrupt else None,
            reverified_prefix=cut if interrupt else 0,
            full_read=state["progress"],
            disposition=report["disposition"],
            read_grants=len(t.exchanges),
            service_restarts=int(interrupt),
            previous_offer_status=404 if interrupt else None,
            after_withdrawal_status=404,
            observations=dict(
                peak_kib=high_water_kib(),
                cut_ms=cut_ms,
                full_read_ms=resume_ms,
                delivery_ms=delivery_ms,
            ),
        )


@contextmanager
def closing_service(root):
    service = Office(root / "store", Offline(), workers=0)
    try:
        yield service
    finally:
        service.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--continuous", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = read(Path(tmp), interrupt=not args.continuous)
    with args.out.open("x") as output:
        output.write(encode(result) + "\n")
