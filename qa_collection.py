"""Offline synthetic Desk rehearsal. Local TLS, no ERP, WeCom, model or real identity."""

from base64 import urlsafe_b64encode
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import errno
from http.client import HTTPSConnection, IncompleteRead
import json
from pathlib import Path
import ssl
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from time import perf_counter, time
from unittest.mock import patch
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import Rejected, encode
from office_authority import Office, Offline
from office_collection import CHUNK, handle
from office_collection_store import inventory, transfer
from office_files import sha
from office_storage import backup, restore, release_restore
from qa_team_demo import lose_receipt
from qa_team_vault import vault
from qa_workweek import apply

JB, PRK = "lib-jb", "lib-prk"


def require(ok):
    if not ok:
        raise AssertionError("Unexpected synthetic Desk outcome")


def selection(files):
    return [dict(path=p, size=len(data), digest=sha(data)) for p, data in files]


class Desk:
    """Exercise the same length-delimited transport as the paired desktop."""

    def __init__(self, profiles):
        self.profiles = profiles
        self.accounts = {}
        self.attempts = Counter()
        self.lock = Lock()

    def post(self, actor, msg, *, body=None, status=200, endpoint="team"):
        profile, ctx = self.accounts[actor]
        conn = HTTPSConnection("127.0.0.1", profile["port"], context=ctx, timeout=10)
        headers = {"Authorization": "Bearer " + profile["session"]}
        if body is None:
            headers["Content-Type"] = "application/json"
            body = encode(msg).encode()
        else:
            headers["Content-Type"] = "application/octet-stream"
            headers["Prytaneia-Metadata"] = urlsafe_b64encode(encode(msg).encode()).decode()
        try:
            conn.request("POST", "/desk/" + endpoint, body=body, headers=headers)
            reply = conn.getresponse()
            raw = reply.read()
            if reply.status != status:
                raise AssertionError((msg.get("op"), reply.status, status))
            return json.loads(raw)
        finally:
            conn.close()

    def login(self, actor):
        p = json.loads((self.profiles / (actor + ".hestia")).read_text())
        self.accounts[actor] = p, ssl.create_default_context(cadata=p["cert"])
        require(self.post(actor, {}, endpoint="session")["team"])

    def begin(self, actor, files, project=JB):
        selected = self.post(actor, dict(op="intake.projects"))
        route = next(p["route"] for p in selected["projects"] if p["id"] == project)
        ref = dict(project=project, id=uuid4().hex)
        batch = self.post(actor, dict(op="intake.begin", **ref, route=route, files=selection(files),
                                      note="", purpose="", current=""))
        require(batch["missing"] == len(files) and batch["received"] == 0)
        return ref

    def put(self, actor, ref, pos, offset, data, status=200):
        with self.lock:
            self.attempts[actor, ref["project"], ref["id"], pos, offset] += 1
        msg = dict(op="intake.put", **ref, position=pos, offset=offset, digest=sha(data))
        return self.post(actor, msg, body=data, status=status)

    def status(self, actor, ref, status=200):
        return self.post(actor, dict(op="intake.status", **ref), status=status)


def revoke(a, actor):
    apply(a, [dict(person=actor, active=False, projects=[], teams=[], retain=[], sources=[])],
          uuid4().hex)


def rehearsal():
    started = perf_counter()
    common = b"SYNTHETIC duplicate"
    large = b"x" * CHUNK + b"end"
    barrier = Barrier(2)
    files = {
        "viewer": [[("A/spec.txt", b"life 12"), ("A/group.txt", common)],
                   [("A/spec.txt", b"life 18"), ("A/copy.txt", common)]],
        "engineer": [[("B/spec.txt", b"life 18"), ("B/group.txt", common)],
                     [("B/invalid.xlsx", b"not a package"), ("B/other.txt", common)]],
    }
    attempts, recovered = Counter(), 0
    with (TemporaryDirectory() as tmp,
          patch.object(Offline, "generate", side_effect=AssertionError("unexpected model")) as model):
        base = Path(tmp)
        root = base / "synthetic"
        with vault(root) as f:
            client = Desk(f.profiles)
            for who in ("viewer", "engineer", "manager", "qa"):
                client.login(who)
            require(client.post("viewer", dict(op="home"))["intake"])

            def submit(who):
                batches = []
                for batch in files[who]:
                    barrier.wait(10)
                    ref = client.begin(who, batch)
                    for pos, (path, body) in enumerate(batch):
                        item = client.put(who, ref, pos, 0, body)["item"]
                        require(item["state"] == ("quarantined" if path.endswith("xlsx") else "received"))
                    batches.append(ref)
                mine = client.post(who, dict(op="intake.mine", project=JB, before=None))
                require([r["id"] for r in mine["batches"]] == [b["id"] for b in reversed(batches)])
                return batches

            with ThreadPoolExecutor(max_workers=2) as pool:
                viewer, engineer = pool.map(submit, ("viewer", "engineer"))
            client.status("viewer", engineer[0], 404)
            client.status("engineer", viewer[0], 404)
            client.status("manager", viewer[0], 403)
            other = client.begin("manager", [("different.txt", common)], PRK)
            require(client.put("manager", other, 0, 0, common)["item"]["state"] == "received")
            queue = client.post("qa", dict(op="intake.queue", project=JB, before=None))
            require(len(queue["batches"]) == 4)
            ref = client.begin("viewer", [("large.txt", large), ("extra.txt", common)])
            lose_receipt(f, intake=True)
            try:
                client.put("viewer", ref, 0, 0, large[:CHUNK])
            except IncompleteRead:
                require(client.status("viewer", ref)["items"][0]["offset"] == CHUNK)
                recovered += 1
            else:
                raise AssertionError("Expected a lost partial acknowledgement")
            attempts.update(client.attempts)
        with vault(root, resume=True) as f:
            client = Desk(f.profiles)
            client.login("viewer")
            client.login("engineer")
            require(client.status("viewer", ref)["items"][0]["offset"] == CHUNK)
            with patch.object(f.a.collection_store(JB), "fault",
                              side_effect=OSError(errno.ENOSPC, "synthetic full")):
                client.put("viewer", ref, 0, CHUNK, large[CHUNK:], 507)
            require(client.status("viewer", ref)["items"][0]["offset"] == CHUNK)
            require(client.put("viewer", ref, 0, CHUNK, large[CHUNK:])["item"]["state"] == "received")
            lose_receipt(f, intake=True)
            try:
                client.put("viewer", ref, 1, 0, common)
            except IncompleteRead:
                proof = client.status("viewer", ref)
                require(proof["received"] == 2 and proof["missing"] == 0)
                recovered += 1
            else:
                raise AssertionError("Expected a lost final receipt")
            withdrawn = client.post("viewer", dict(
                op="intake.withdraw", **viewer[0], position=1, nonce=uuid4().hex, reason="misfiled"
            ))
            require(withdrawn["withdrawn"] == 1)
            revoke(f.a, "engineer")
            client.status("engineer", engineer[0], 401)
            attempts.update(client.attempts)
            current = backup(f.a, base / "backup")
        restored = base / "rehearsal"
        restore(base / "backup", restored, current)
        release_restore(restored, base / "backup", current)
        a = Office(restored, Offline(), workers=0, clock=lambda: time() + 8 * 86400)
        try:
            require(handle(a, "viewer", dict(op="intake.status", **ref)) == proof)
            require(handle(a, "viewer", dict(op="intake.status", **viewer[0])) == withdrawn)
            try:
                handle(a, "engineer", dict(op="intake.status", **engineer[0]))
            except Rejected as exc:
                require(exc.status == 403)
            else:
                raise AssertionError("Revocation was lost")
            entries = inventory(a.db)
            transfer(restored, entries)
            require(not a.one("SELECT 1 FROM archive_batches"))
            require(not a.one("SELECT 1 FROM docs"))
            require(not a.one("SELECT 1 FROM workspaces"))
            require(not model.call_count)
            rows = a.one("""SELECT count(*) AS paths, count(DISTINCT blob) AS unique_contents,
                       count(receipt) AS verified, count(isolated) AS quarantined,
                       count(withdrawn) AS withdrawn, count(filed) AS filed,
                       sum(state='missing') AS missing FROM collection_items""")
            require(tuple(rows) == (11, 5, 10, 1, 1, 0, 0))
            require(len(entries) == 6)
            return dict(synthetic=True, loopback_tls=True, model_calls=model.call_count,
                        batches=a.one("SELECT count(*) FROM collection_batches")[0],
                        per_domain_objects=len(entries), restored_on_day=8, recovered_acks=recovered,
                        chunk_attempts=sum(attempts.values()), retries=sum(n-1 for n in attempts.values()),
                        elapsed_ms=round((perf_counter()-started)*1000), **dict(rows))
        finally:
            a.stop()


if __name__ == "__main__":
    print(encode(rehearsal()))
