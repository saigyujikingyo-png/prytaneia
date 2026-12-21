"""Synthetic crash matrix and 250 MiB checked intake. No remote account."""

from pathlib import Path
import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import Rejected, encode
from office_authority import Office, Offline
from office_documents import Sandbox
from office_storage import MAX_FILE
from office_wedrive import CHUNK, Download, Folder, Original, Reply
from qa_backend import require
from qa_pipeline_inputs import CSV, page, entry, listing, content


def open_service(root):
    return Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0)


def setup(root, size):
    app = open_service(root)
    try:
        people = app.seed(
            ["store", "lead"],
            {"stock": ["store"], "sales": ["lead"]},
            [("warehouse", "stock", ["store"]), ("sign", "sales", ["lead"])],
        )
        doc = app.create("store", "stock", "Order", "doc")["doc"]
        dest = app.create("lead", "sales", "Offer", "target")["doc"]
        app.configure_release(
            "local-operator",
            dest,
            "offer",
            "sign",
            "sign",
            [dict(slot="order", team="warehouse", topic="quantity", source=doc)],
            {"stock": "maker", "sales": "seller"},
            "configure",
        )
        draft = app.draft("store", doc, io.BytesIO(b"public"), None, "sample", "draft")[
            "draft"
        ]
        app.review("store", doc, draft, "review")
        app.publish("store", doc, draft, None, "publish")
        feed = app.drive.authorize(people["store"], binding(doc), 1300)
        scan = app.drive.scan("store", feed, "scan")["run"]
        return dict(doc=doc, token=people["store"], feed=feed, scan=scan, size=size)
    finally:
        app.stop()


def binding(doc):
    return Folder("store", "maker", doc, "offer", "user", "room", "folder", 1)


def one(app, at, reader):
    return app.drive.step("store", at, reader=reader, reviewer=Sandbox())


def file_page(size):
    return listing(
        entry(
            file_size=size, file_name="large.bin" if size != len(CSV) else "order.csv"
        )
    )


def directory(request, size):
    start = json.loads(request.arguments)["start"]
    require(start in (0, 1), "unexpected cursor")
    return page(
        listing(entry(fileid="folder1", file_type=1), next_start=1)
        if start == 0
        else file_page(size)
    )(request)


def select(app, c, digest):
    row = next(
        x
        for x in app.drive.catalog("store", c["feed"], c["scan"])["entries"]
        if x["remote"] == "doc1"
    )
    original = Original("doc1", row["edition"], row["bytes"], digest)
    job = app.drive.select("store", c["feed"], c["scan"], original, "select")["run"]
    return job, original


def load_current(root, c):
    app = open_service(root)
    try:
        app.drive.status("store", c["scan"])
    except Rejected:
        pass
    else:
        raise AssertionError("authority survived restart")
    require(
        app.drive.authorize(c["token"], binding(c["doc"]), 1300) == c["feed"],
        "new feed after restart",
    )
    require(app.one("PRAGMA integrity_check")[0] == "ok", "ledger integrity")
    return app


def crash(root, state, point, context):
    c = context
    app = load_current(root, c)

    def fault(where):
        if where == point:
            os._exit(71)

    try:
        app.store.fault = fault
        if state == "page":
            app.fault = fault
            one(app, c["scan"], lambda q: directory(q, len(CSV)))
        else:
            app.fault = fault
            one(app, c["job"], content())
        raise AssertionError("cut not reached")
    finally:
        app.stop()


def cut(root, state, point):
    c = setup(root, len(CSV))
    app = load_current(root, c)
    try:
        one(app, c["scan"], lambda q: directory(q, len(CSV)))
        if state != "page":
            one(app, c["scan"], lambda q: directory(q, len(CSV)))
            job, _ = select(app, c, hashlib.sha256(CSV).hexdigest())
            c["job"] = job
            for _ in range({"read": 0, "assemble": 1, "inspect": 2}[state]):
                one(app, job, content())
    finally:
        app.stop()
    result = subprocess.run(
        [
            sys.executable,
            "-ISB",
            str(Path(__file__).resolve()),
            "cut",
            str(root),
            state,
            point,
        ],
        input=encode(c).encode(),
        timeout=30,
    )
    require(result.returncode == 71, "fault exit")
    app = load_current(root, c)
    try:
        d = app.drive
        actual = d.status("store", c.get("job", c["scan"]))
        expected = (
            {
                "page": "complete",
                "read": "assemble",
                "assemble": "inspect",
                "inspect": "complete",
            }[state]
            if point == "drive-after-checkpoint"
            else state
        )
        require(actual["state"] == expected, "wrong durable step")
        starts = []

        def read(q):
            starts.append(json.loads(q.arguments)["start"])
            return directory(q, len(CSV))

        d.resume("store", c["scan"], reader=read)
        require(
            starts == ([1] if expected == "page" else []), "replayed committed page"
        )
        job, _ = select(app, c, hashlib.sha256(CSV).hexdigest())
        require(job == c.get("job", job), "duplicate job")
        offsets = []

        def payload(q):
            offsets.append(json.loads(q.arguments)["offset"])
            return content()(q)

        status = d.resume("store", job, reader=payload, reviewer=Sandbox())
        require(
            status["state"] == "complete"
            and d.report("store", job)["order"]["order"] == "001257",
            "not complete",
        )
        require(
            len(offsets) == int(state == "page" or expected == "read"),
            "wrong source retry",
        )
        require(
            app.one("SELECT count(*) FROM workspaces")[0] == 1, "duplicated transfer"
        )
        require(app.one("SELECT count(*) FROM drive_parts")[0] == 0, "retained parts")
        require(
            app.one("SELECT count(*) FROM drive_pages")[0] == 2, "wrong number of pages"
        )
        scratch = list(app.store.staging.iterdir())
        if point == "drive-inspection-copy":
            require(
                len(scratch) == 1 and scratch[0].read_bytes() == CSV,
                "unaccounted private copy",
            )
        for path in scratch:
            os.utime(path, (0, 0))
        app.collect_orphans(60)
        require(not list(app.store.staging.iterdir()), "orphaned staging")
        require(not app.one("PRAGMA foreign_key_check"), "foreign keys")
        return dict(
            cut=point,
            reclaimed_staging=len(scratch),
            stage=state,
            returncode=result.returncode,
            reopened=expected,
            page_starts=starts,
            offsets=offsets,
            final="complete",
        )
    finally:
        app.stop()


def high_water_kib():
    # Linux high-water mark since exec, excluding the launching shell's peak.
    status = Path("/proc/self/status")
    if status.is_file():
        for line in status.read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    return None


def large(root):
    c = setup(root, MAX_FILE)
    app = load_current(root, c)
    folder = root / "export"
    folder.mkdir(mode=0o700)
    h = hashlib.sha256()
    with (folder / "large.bin").open("xb") as target:
        for offset in range(0, MAX_FILE, CHUNK):
            data = bytes([offset // CHUNK]) * min(CHUNK, MAX_FILE - offset)
            target.write(data)
            h.update(data)
    try:
        app.drive.resume("store", c["scan"], reader=lambda q: directory(q, MAX_FILE))
        job, _ = select(app, c, h.hexdigest())
        manifest = encode(dict(file_path="large.bin", size=MAX_FILE)).encode()

        def port(a):
            return Download(
                a.store,
                binding(c["doc"]),
                a.drive.expected_original(c["token"], job),
                folder,
                "large.bin",
                manifest,
                exit_code=0,
            )

        offsets = []

        def source(q):
            offsets.append(json.loads(q.arguments)["offset"])
            return get(q)

        get = port(app)
        t = time.monotonic_ns()
        first = app.drive.resume("store", job, reader=source, limit=9)
        require(first["progress"] == 9 * CHUNK, "incorrect checkpoint")
        app.stop()
        app = load_current(root, c)
        (pending,) = [
            x for x in app.drive.mine("store")["items"] if x["state"] == "read"
        ]
        require(
            pending["run"] == job and pending["progress"] == 9 * CHUNK,
            "missing recovery handle",
        )
        get = port(app)

        def short(q):
            return Reply(q.fingerprint, b"short")

        paused = app.drive.resume("store", job, reader=short)
        require(
            paused["progress"] == first["progress"]
            and paused["error"] == "read-interrupted",
            "consumed a short block",
        )
        st = app.drive.resume("store", job, reader=source, reviewer=Sandbox(), limit=70)
        elapsed = time.monotonic_ns() - t
        require(
            st["state"] == "complete" and st["original_sha256"] == h.hexdigest(),
            "large file did not complete",
        )
        require(offsets == list(range(0, MAX_FILE, CHUNK)), "unexpected offsets")
        with app.store.verified(h.hexdigest(), MAX_FILE) as blocks:
            require(sum(map(len, blocks)) == MAX_FILE, "readback")
        require(
            app.drive.report("store", job)["disposition"] == "review",
            "unknown extension escaped review",
        )
        return dict(
            size=MAX_FILE,
            step=CHUNK,
            committed_reads=len(offsets),
            checkpoint=first["progress"],
            digest=h.hexdigest(),
            deliberate_short=1,
            restarts=1,
            elapsed_ms=round(elapsed / 1e6, 3),
            peak_process_kib=high_water_kib(),
        )
    finally:
        app.stop()


def run(base):
    records = []
    for op in ("page", "read", "assemble", "inspect"):
        for point in (
            "drive-after-claim",
            "drive-before-checkpoint",
            "drive-after-checkpoint",
        ):
            with tempfile.TemporaryDirectory(dir=base) as d:
                records.append(cut(Path(d), op, point))
    with tempfile.TemporaryDirectory(dir=base) as d:
        records.append(cut(Path(d), "inspect", "drive-inspection-copy"))
    with tempfile.TemporaryDirectory(dir=base) as d:
        big = large(Path(d))
    return dict(synthetic=True, external_requests=0, process_cuts=records, large=big)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "cut":
        crash(Path(sys.argv[2]), sys.argv[3], sys.argv[4], json.load(sys.stdin))
    else:
        p = argparse.ArgumentParser(description=__doc__)
        p.add_argument("--out", required=True, type=Path)
        opts = p.parse_args()
        with tempfile.TemporaryDirectory() as tmp:
            result = run(Path(tmp))
        with opts.out.open("x") as stream:
            json.dump(result, stream, indent=2, sort_keys=True)
            stream.write("\n")
        print(json.dumps(result["large"]))
