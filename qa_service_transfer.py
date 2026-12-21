"""Withdraw a maximum-size synthetic file on both sides of the Office writer."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import hashlib
from http.client import HTTPConnection, IncompleteRead
from pathlib import Path
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_files import sha
from office_storage import MAX_FILE
from office_wedrive import CHUNK, Original
from qa_backend import require
from qa_coordination import Client
from qa_enterprise import enroll
from qa_enterprise_transfer import submit
from qa_office_pipelines import TEAM
from qa_pipeline_recovery import high_water_kib
from qa_service_recovery import opened, store
from qa_service_sources import sources
from qa_workweek import directory
from qa_workweek_recovery import blocks


def original():
    digest = hashlib.sha256()
    for part in blocks(MAX_FILE):
        digest.update(part)
    return digest.hexdigest()


def partial(c, item):
    # Once headers have been sent, a failed recheck must break Content-Length.
    with closing(HTTPConnection("127.0.0.1", c.port, timeout=30)) as conn:
        conn.request(
            "POST",
            "/api/space.get",
            encode(dict(item=item, binary=True)),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + c.tokens["qa"],
            },
        )
        response = conn.getresponse()
        require(
            response.status == 200
            and response.getheader("Content-Length") == str(MAX_FILE),
            "wrong file",
        )
        try:
            response.read()
        except IncompleteRead as exc:
            require(exc.partial == bytes(16384), "wrong partial response")
            return len(exc.partial)
        raise AssertionError("revoked stream reached the recipient")


def withdraw(a, owner, feed):
    """Wait for the normal poll. No second employee request or private signal."""
    start = time.monotonic_ns()
    owner.call(append=[dict(drive_feed=feed)])
    with a.cv:
        require(
            a.cv.wait_for(lambda: feed not in a.drive.bound, timeout=12),
            "owner withdrawal not seen",
        )
        row = a.one("SELECT revoked FROM drive_feeds WHERE id=?", (feed,))
        require(row and row[0] is not None, "lost feed without committing withdrawal")
    return time.monotonic_ns() - start


def exercise(root):
    digest = original()
    with ExitStack() as stack:
        with store(root) as app:
            _, doc, _, _ = enroll(app)
            peers, routes, logins, _ = stack.enter_context(
                sources(root, app, doc, TEAM)
            )
        c = Client(logins)
        owner = peers["owner"]
        peers["wedrive"].call(large=True)
        a, port, actor, _, server = stack.enter_context(opened(root, c, routes))

        def file(generation):
            feed, scan = directory(a, actor.token, doc, "member1", generation)
            c.call("qa", "workspace.read", job=port.offer(actor.ref, scan))
            row = a.drive.catalog("qa", feed, scan)["entries"][0]
            expected = Original(row["remote"], row["edition"], MAX_FILE, digest)
            run = a.drive.select(
                "qa", feed, scan, expected, "select-" + str(generation)
            )["run"]
            return feed, run, port.offer(actor.ref, run)

        feed, run, job = file(1)
        parked = threading.Event()
        go = threading.Event()
        cut = 9 * CHUNK

        def before_resume(point):
            if point == "drive-after-checkpoint":
                with a.cv:
                    n = a.one("SELECT progress FROM drive_runs WHERE id=?", (run,))[0]
                if n == cut:
                    parked.set()
                    require(go.wait(20), "pause expired")

        a.fault = before_resume
        with ThreadPoolExecutor(1) as pool:
            transfer = pool.submit(submit, c, "workspace.read", 404, job=job)
            try:
                require(parked.wait(20), "file was not delivered")
                with a.cv:
                    require(
                        a.one("SELECT sum(bytes) FROM drive_parts WHERE run=?", (run,))[
                            0
                        ]
                        == cut,
                        "pending prefix",
                    )
                incoming = withdraw(a, owner, feed)
            finally:
                go.set()
            transfer.result(timeout=20)
        a.fault = lambda point: None
        with a.cv:
            row = a.one("SELECT state,item FROM drive_runs WHERE id=?", (run,))
            require(
                tuple(row) == ("retired", None)
                and not a.one("SELECT 1 FROM drive_parts"),
                "retained source",
            )
        c.call("qa", "workspace.read", 404, job=job)
        c.call("qa", "drive.status", 404, run=run)

        # Independent authorization and transfer, including a complete control.
        second, next_run, new = file(2)
        require(second != feed and new != job, "reused handle")
        _, load_ms = submit(c, "workspace.read", 200, job=new)
        result = c.call("qa", "drive.status", run=next_run)
        require(
            result["state"] == "complete" and result["original_sha256"] == digest,
            "incorrect file",
        )
        item = result["item"]
        complete, delivery_ms = submit(c, "space.get", 200, item=item, binary=True)
        require(complete == digest, "wrong employee bytes")
        sent = threading.Event()
        go.clear()

        def guard(pos):
            if pos > 0:
                server.before_chunk = None
                sent.set()
                require(go.wait(20), "pause expired")

        server.before_chunk = guard
        with ThreadPoolExecutor(1) as pool:
            response = pool.submit(partial, c, item)
            try:
                require(sent.wait(20), "missing first block")
                outgoing = withdraw(a, owner, second)
            finally:
                go.set()
            prefix = response.result(timeout=20)
        c.call("qa", "space.get", 404, item=item, binary=True)
        c.call("qa", "workday.get")
        totals = peers["wedrive"].call()
        state = owner.call()
        require(
            totals == {"list": 2, "file": 2, "download": 2}
            and state["issued"] == state["redeemed"] == 4,
            "extra read",
        )
        require(
            state["handles"]
            == [{"drive_feed": feed}] * 2 + [{"drive_feed": second}] * 2,
            "wrong withdrawal scope",
        )
        require(
            not a.one("SELECT 1 FROM workspaces WHERE id=?", (item,)), "old workspace"
        )
        return dict(
            bytes=MAX_FILE,
            sha256=digest,
            approvals=state["issued"],
            grants=2,
            withdrawn_after_checkpoint=cut,
            employee_file_after_first_withdrawal=False,
            delivered_control_bytes=MAX_FILE,
            delivered_prefix_bytes=prefix,
            prefix_sha256=sha(bytes(prefix)),
            after_withdrawal=404,
            observations=dict(
                peak_kib=high_water_kib(),
                incoming_poll_ns=incoming,
                outgoing_poll_ns=outgoing,
                inbound_ms=load_ms,
                delivery_ms=delivery_ms,
            ),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = exercise(Path(tmp))
    with args.out.open("x") as out:
        out.write(encode(result) + "\n")
