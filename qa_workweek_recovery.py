"""Synthetic process loss and maximum-size HTTPS recovery tests."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import Rejected, encode
from office_authority import Office, Offline
from office_documents import Sandbox
from office_storage import MAX_FILE
from office_wedrive import CHUNK, Original
from qa_backend import require
from qa_pipeline_inputs import entry, listing
from qa_pipeline_recovery import high_water_kib
from qa_provider import Providers, Response, certificate
from qa_workweek import OP, directory, initialize, role

HERE = Path(__file__).resolve()
CUTS = ("staff-after-employee", "before_commit", "after_commit")


def _cut(root, when, pin):
    def stop(where):
        if where == when:
            os._exit(87)

    app = Office(root / "service", Offline(), workers=0)
    app.fault = stop
    app.staff.apply(
        OP, json.loads((root / "transfer.json").read_text()), pin, "transfer"
    )
    raise AssertionError("fault did not fire")


def operator(root, cmd, *args):
    proc = subprocess.run(
        [
            sys.executable,
            "-SB",
            str(HERE.with_name("office_web.py")),
            cmd,
            "--data",
            str(root / "service"),
            *args,
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def recover(root, when):
    a = Office(root / "service", Offline(), workers=0)
    try:
        c, source, _, _ = initialize(a)
        token = c.tokens["qa"]
        feed, _ = directory(a, token, source, "member1")
    finally:
        a.stop()
    file = root / "transfer.json"
    rows = [
        dict(person="qa", active=False, teams=[], projects=[], sources=[], retain=[]),
        role("planner", "member2"),
    ]
    file.write_text(encode(rows))
    plan = operator(root, "staff-plan", "--file", str(file))
    require(not plan["unmanaged_after"], "lost owner")
    pin = plan["pin"]
    killed = subprocess.run(
        [sys.executable, "-ISB", str(HERE), "cut", str(root), when, pin],
        timeout=15,
        check=False,
    )
    require(killed.returncode == 87, "wrong exit")
    committed = when == "after_commit"
    a = Office(root / "service", Offline(), workers=0)
    try:
        require(
            a.one("PRAGMA integrity_check")[0] == "ok"
            and not a.one("PRAGMA foreign_key_check"),
            "incomplete ledger",
        )
        require(
            a.allowed("planner", source, "read") == committed
            and a.allowed("qa", source, "read") != committed,
            "partial transfer",
        )
        require(
            bool(a.one("SELECT revoked FROM drive_feeds WHERE id=?", (feed,))[0])
            == committed,
            "source status",
        )
        owner = a.one("SELECT person FROM staff_sources WHERE provider='inventory'")[0]
        require(owner == ("planner" if committed else "qa"), "ambiguous source")
        require(
            bool(a.one("SELECT 1 FROM auth WHERE person='qa'")) != committed,
            "lost login fence",
        )
    finally:
        a.stop()
    apply = ("--file", str(file), "--pin", pin, "--nonce", "transfer")
    receipt = operator(root, "staff-apply", *apply)
    require(operator(root, "staff-apply", *apply) == receipt, "non-idempotent receipt")
    current = operator(root, "staff-current", "--actor", "planner")
    require(
        current["revision"] == receipt["revision"] and current["teams"] == ["quality"],
        "incorrect final revision",
    )
    a = Office(root / "service", Offline(), workers=0)
    try:
        require(
            a.one(
                "SELECT count(*) FROM changes WHERE kind='staff' AND target=?", (pin,)
            )[0]
            == 1,
            "duplicate transfer",
        )
        require(
            not a.one("SELECT 1 FROM auth WHERE person IN ('planner','qa')"),
            "old session survived",
        )
        require(
            a.identity(c.tokens["editor"]) == "editor", "unrelated session interrupted"
        )
    finally:
        a.stop()
    return dict(
        cut=when,
        exit=killed.returncode,
        committed_before_recovery=committed,
        final_events=1,
    )


def blocks(limit):
    for offset in range(0, limit, CHUNK):
        yield bytes([offset // CHUNK]) * min(CHUNK, limit - offset)


def boundary(root):
    p = Providers()
    h = hashlib.sha256()
    for part in blocks(MAX_FILE):
        h.update(part)
    expected = h.hexdigest()
    cut = 9 * CHUNK
    checkpoints = []
    interruptions = []

    def inspect(where):
        if where == "drive-after-checkpoint":
            stage = a.one(
                "SELECT state,progress,error FROM drive_runs WHERE id=?", (job,)
            )
            # The job also checkpoints a failed attempt at its current offset.
            if stage["error"]:
                interruptions.append([stage["error"], stage["progress"]])
            elif stage["state"] in ("read", "assemble"):
                part = a.one(
                    "SELECT offset,bytes,blob FROM drive_parts WHERE run=? ORDER BY offset DESC LIMIT 1",
                    (job,),
                )
                require(
                    part is not None and part[0] + part[1] == stage["progress"],
                    "checkpoint mismatch",
                )
                checkpoints.append(tuple(part))

    with p.serve(certificate(root / "tls")):
        p.overrides["catalog"] = lambda: Response(
            listing(entry(file_size=MAX_FILE, file_name="large.bin"))
        )
        p.overrides["bytes"] = lambda: Response(b"", stream=(MAX_FILE, blocks(cut)))
        t0 = time.monotonic_ns()
        a = Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0)
        try:
            c, source, _, _ = initialize(a)
            token = c.tokens["qa"]
            feed, scan = directory(a, token, source, p.user)
            p.drive.resume(a, token, scan)
            item = a.drive.catalog("qa", feed, scan)["entries"][0]
            original = Original(
                item["remote"], item["edition"], item["bytes"], expected
            )
            job = a.drive.select("qa", feed, scan, original, "select")["run"]
            a.fault = inspect
            partial = p.drive.resume(a, token, job)
            require(
                partial["progress"] == cut
                and partial["error"] == "read-interrupted"
                and not partial["item"],
                "partial file admitted",
            )
            require(p.calls.count("bytes") == 1, "hidden retry")
        finally:
            a.stop()
        a = Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0)
        try:
            try:
                a.drive.expected_original(token, job)
            except Rejected:
                pass
            else:
                raise AssertionError("missing restart gate")
            require(
                directory(a, token, source, p.user) == (feed, scan)
                and a.drive.expected_original(token, job) == original,
                "wrong recovery source",
            )
            p.overrides["bytes"] = lambda: Response(
                b"", stream=(MAX_FILE, blocks(MAX_FILE))
            )
            a.fault = inspect
            done = p.drive.resume(a, token, job, reviewer=Sandbox())
            require(
                done["state"] == "complete" and done["original_sha256"] == expected,
                "incomplete transfer",
            )
            require(
                interruptions == [["read-interrupted", cut]],
                "incorrect failure journal",
            )
            require(
                checkpoints
                == [
                    (i * CHUNK, len(b), hashlib.sha256(b).hexdigest())
                    for i, b in enumerate(blocks(MAX_FILE))
                ],
                "missing or repeated block",
            )
            require(
                p.calls == ["catalog", "download", "bytes", "download", "bytes"],
                "wrong HTTPS traffic",
            )
            with a.store.verified(expected, MAX_FILE) as stream:
                require(sum(map(len, stream)) == MAX_FILE, "readback")
            require(
                a.drive.report("qa", job)["disposition"] == "review",
                "unsupported file was accepted",
            )
            require(not a.one("SELECT 1 FROM drive_parts"), "residual parts")
            return dict(
                bytes=MAX_FILE,
                chunk=CHUNK,
                committed_blocks=len(checkpoints),
                error_checkpoints=interruptions,
                first_download_bytes=cut,
                second_download_bytes=MAX_FILE,
                rechecked_prefix=cut,
                restarts=1,
                sha256=expected,
                disposition="review",
                process_peak_kib=high_water_kib(),
                elapsed_ms=round((time.monotonic_ns() - t0) * 1e-6, 3),
            )
        finally:
            a.stop()


def run():
    exits = []
    for point in CUTS:
        with tempfile.TemporaryDirectory() as tmp:
            exits.append(recover(Path(tmp), point))
    with tempfile.TemporaryDirectory() as tmp:
        return dict(
            synthetic=True,
            external_requests=0,
            interrupted_transfers=exits,
            https_boundary=boundary(Path(tmp)),
        )


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "cut" and sys.argv[3] in CUTS:
        _cut(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    path = parser.parse_args().out
    result = run()
    with path.open("x") as f:
        json.dump(result, f, indent=2, sort_keys=True)
        f.write("\n")
    print(encode(result))
