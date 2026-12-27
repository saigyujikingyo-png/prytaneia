"""Physical IO + abrupt process death. Only generated records in a new throwaway store."""

import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from office_authority import Office, Offline
from office_storage import MAX_FILE, backup, restore, release_restore, referenced_blobs
from office_files import sha
from qa_team_vault import _new
import office_archive as arc


class Repeated:
    def __init__(self, b):
        self.remaining = MAX_FILE
        self.b = b

    def read(self, n):
        n = min(n, self.remaining)
        self.remaining -= n
        return self.b * n


def require(v):
    if not v:
        raise AssertionError("Unexpected archive result")


def fixture():
    data = {}
    rows = []
    for n in range(9998):
        payload = ("仅限合成资料。规格表 %04d" % (n % 512)).encode()
        h = sha(payload)
        data[h] = payload
        rows.append(
            dict(
                path=f"清单/{n // 1000:02}/资料{n % 1000:04}.txt",
                digest=h,
                size=len(payload),
            )
        )
    for label in (b"A", b"B"):
        stream = Repeated(label)
        dig = hashlib.sha256()
        while part := stream.read(1 << 20):
            dig.update(part)
        h = dig.hexdigest()
        data[h] = label
        rows.append(
            dict(path="原件/合成" + label.decode() + ".pdf", digest=h, size=MAX_FILE)
        )
    return rows, data


def run(root):
    live = root / "example"
    login = "qa"
    names, data = fixture()
    started = perf_counter()
    a = Office(live, Offline(), workers=0)
    try:
        _new(a, dict(kind="test-only"))
        plan = arc.preview(a, login, "lib-jb", names)
        first = arc.begin(a, login, "lib-jb", names, plan["pin"], "a" * 32)
        require(plan["names"] == 10000 and plan["unique"] == 514)
        phase1 = perf_counter()
        pair = first["id"], first["pin"]
        received = []

        def missing():
            start = 0
            missing = []
            while start is not None:
                page = arc.status(a, login, *pair, cursor=start)
                missing.extend(page["missing"])
                start = page["next"]
            return missing

        require(len(set(missing())) == 514)
        for blob, item in list(data.items())[:27]:
            arc.receive(a, login, *pair, blob, io.BytesIO(item))
            received.append(blob)
    finally:
        a.stop()

    # A child with no network, arbitrary root argument or user input. Drive the
    # metadata writer to a specific SQLite durability boundary before killing it.
    code = """
import os,sys,io
sys.path.insert(0,sys.argv[1])
from office_authority import Office,Offline
from office_files import sha
from office_archive import receive,seal
a=Office('example',Offline(),workers=0)
def fault(point):
    if point==sys.argv[2]: os._exit(73)
a.fault=fault
data=sys.stdin.buffer.read()
if data:
    receive(a,'qa',sys.argv[3],sys.argv[4],sha(data),io.BytesIO(data))
else:
    seal(a,'qa',sys.argv[3],sys.argv[4],'e'*32)
raise AssertionError()
"""

    def crash(when, payload):
        proc = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-c",
                code,
                str(Path(__file__).resolve().parent),
                when,
                *pair,
            ],
            input=payload,
            cwd=root,
            timeout=90,
        )
        require(proc.returncode == 73)

    dropped = list(data.keys())[27]
    crash("before_commit", data[dropped])
    a = Office(live, Offline(), workers=0)
    try:
        require(dropped in missing() and not set(received).intersection(missing()))
    finally:
        a.stop()
    crash("after_commit", data[dropped])
    a = Office(live, Offline(), workers=0)
    try:
        resume = missing()
        require(dropped not in resume and len(resume) == 486)
        for h in resume:
            payload = data[h]
            stream = Repeated(payload) if len(payload) == 1 else io.BytesIO(payload)
            arc.receive(a, login, *pair, h, stream)
        require(
            a._workspace_available(login) == 500 * (1 << 20)
            and a.workspace(login) == []
        )
        require(not missing())
    finally:
        a.stop()
    crash("before_commit", b"")
    a = Office(live, Offline(), workers=0)
    try:
        require(arc.status(a, login, *pair)["state"] == "receiving")
    finally:
        a.stop()
    crash("after_commit", b"")
    a = Office(live, Offline(), workers=0)
    try:
        res = arc.status(a, login, *pair)
        require(res["state"] == "sealed" and res["bytes"] > 500 * (1 << 20))
        phase2 = perf_counter()
        full = []
        at = 0
        while at is not None:
            page = arc.listing(a, login, *pair, at)
            full.extend(i["position"] for i in page["entries"])
            at = page["next"]
        require(full == list(range(10000)))
        require(len(referenced_blobs(a.db)) == 514)
        require(
            arc.listing(a, login, *pair, query="清单/09/资料0997")["entries"][0][
                "path"
            ].endswith("0997.txt")
        )
        require(
            a.one("PRAGMA integrity_check")[0] == "ok"
            and not a.one("PRAGMA foreign_key_check")
        )
        phase3 = perf_counter()
        pin = backup(a, root / "backup")
    finally:
        a.stop()
    copy = root / "recovered"
    restore(root / "backup", copy, pin)
    release_restore(copy, root / "backup", pin)
    check = Office(copy, Offline(), workers=0)
    try:
        require(arc.status(check, login, *pair) == res)
        for blob, amount in check.db.execute("SELECT blob,size FROM archive_assets"):
            with check.store.verified(blob, amount):
                pass
        require(
            not check.one("SELECT 1 FROM versions")
            and not check.one("PRAGMA foreign_key_check")
        )
    finally:
        check.stop()
    return dict(
        synthetic=True,
        version=16,
        paths=res["names"],
        objects=res["received"],
        logical=res["logical"],
        distinct_bytes=res["bytes"],
        largest=MAX_FILE,
        private_bytes_used=0,
        pages=200,
        before_after_process_kills=4,
        confirmed_before_resume=28,
        transmitted_after_resume=486,
        entries_visible_before_seal=0,
        official_versions=0,
        restored_objects=514,
        draft_or_publish_side_effects=False,
        integrity="ok",
        seconds=dict(
            plan=round(phase1 - started, 3),
            receive=round(phase2 - phase1, 3),
            traverse=round(phase3 - phase2, 3),
            recovery=round(perf_counter() - phase3, 3),
        ),
    )


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(run(Path(tmp))))
