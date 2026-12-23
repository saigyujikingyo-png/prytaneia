"""Process-level tests for a synthetic order, withdrawal recovery and stale stock.

Only loopback. Private calls in this controller stand in for the designated
host. The issuer, file service, inventory API and verifier run in four other
interpreters with separate ephemeral certificates and no shared Python state.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_authority import Office, Offline
from office_documents import Sandbox
from office_files import sha
from office_identity import Issuer, Workspaces
from office_read_port import InventoryVerifier, ReadPort
from office_storage import backup, release_restore, restore
from office_web import Server
from qa_backend import require
from qa_coordination import Client
from qa_enterprise import enroll
from qa_enterprise_recovery import child
from qa_office_pipelines import TEAM
from qa_pipeline_inputs import CSV, ITEM
from qa_service_sources import PATH, sources
from qa_workweek import delegate, directory, handoff, select


ROOT = Path(__file__).resolve().parent


@contextmanager
def store(root, *, clock=time.time):
    a = Office(root / "store", Offline(), workers=0, clock=clock)
    try:
        yield a
    finally:
        a.stop()


@contextmanager
def opened(root, client, routes, *, item=ITEM, stock_orders=None, clock=time.time):
    with store(root, clock=clock) as a:
        spaces = Workspaces(a, Issuer.load(root / "issuer.json"))
        port = ReadPort(
            spaces,
            **routes,
            reviewer=Sandbox(),
            verifier=InventoryVerifier.load(root / "verifier.json"),
        )
        with Server(0, a, workspaces=spaces) as server, spaces.sync.watch():
            client.port = server.server_port
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                session = client.call("qa", "workspace.open")
                actor = spaces.for_host(session["session"])
                desk = (
                    a.erp.stock_workspace(
                        actor.token,
                        item.company,
                        policy_revision="plan-1",
                        orders=stock_orders,
                    )
                    if stock_orders is not None
                    else a.erp.workspace(
                        actor.token,
                        item.company,
                        policy_revision="plan-1",
                        catalog=item.catalog,
                    )
                )
                yield a, port, actor, desk, server
            finally:
                server.shutdown()
                thread.join(5)
                require(not thread.is_alive(), "employee service not stopped")


def burst(c, owner):
    """Ten desks repeatedly requesting their independent agenda."""

    barrier = threading.Barrier(len(TEAM), timeout=8)

    def send(name):
        for _ in range(10):
            barrier.wait()
            c.call(name, "workday.get")

    before = owner.call()["counts"]
    start = len(c.calls)
    with ThreadPoolExecutor(max_workers=len(TEAM)) as pool:
        list(pool.map(send, TEAM))
    after = owner.call()["counts"]
    samples = [row["ns"] for row in c.calls[start:]]
    n = after["/oauth2/introspect"] - before["/oauth2/introspect"]
    polls = after[PATH] - before[PATH]
    require(n == len(samples) == 100 and 10 <= polls, "missing identity proof")
    return dict(
        requests=n,
        withdrawal_checks=polls,
        office_ns=samples,
        p50_ns=sorted(samples)[49],
        p95_ns=sorted(samples)[94],
    )


def attempts(a, c, peers, port, actor, desk, source, target, run, history, cycle):
    owner, api, witness = (peers[name] for name in ("owner", "inventory", "witness"))

    def offer():
        scope = delegate(a, actor.token, source, target, desk=desk)
        return scope, port.offer(actor.ref, run, scope=scope, item=ITEM)

    def prove(q1, r1, q2, r2, status, kind="accepted"):
        api.call(stock=[q1, r1])
        witness.call(stock=[q2, r2])
        before = count(a)
        scope, job = offer()
        c.call("qa", "workspace.read", status, job=job)
        history.append(
            dict(
                cycle=cycle,
                case=kind,
                api=[q1, r1],
                proof=[q2, r2] if status != 503 else None,
                status=c.calls[-1]["status"],
            )
        )
        c.call("qa", "workspace.read", 404, job=job)
        require(
            count(a) == before + int(status == 200),
            "wrong number of stock observations",
        )
        if status == 200:
            check = c.call("qa", "erp.check", scope=scope)
            require(
                check["comparison"] == "conflict" and check["anchor"] is None,
                "incorrect advisory",
            )
        else:
            c.call("qa", "erp.check", 404, scope=scope)
        return scope

    if cycle == 2:
        # Both authorities roll back to the exact original bytes after restart.
        prove("9", 7, "9", 7, 409, "rollback")
        prove("9", 8, "9", 8, 200)
        prove("8", 8, "8", 8, 409, "reused_version")
        return
    if cycle == 3:
        # A disputed revision stays blocked even if both endpoints switch back.
        prove("9", 8, "9", 8, 409, "disputed_before_restart")
        prove("9", 9, "9", 9, 200)
        return

    scope = prove("9", 7, "9", 7, 200)
    recipients, before = handoff(c, "qa", "coordinate")
    require(recipients == ["editor", "lead", "qa"], "misdirected conflict")
    owner.call(append=[{"inventory_scope": scope}])
    cleared, after = handoff(c, "qa", "check_erp")
    require(not cleared, "withdrawn inventory still visible")
    c.call("qa", "erp.check", 404, scope=scope)
    require(
        c.call("qa", "drive.report", run=run)["original_sha256"] == sha(CSV),
        "lost independent order",
    )

    prove("10", 7, "9", 7, 502, "different_body")
    prove("9", 8, "9", 7, 502, "different_revision")
    prove("10", 7, "10", 7, 409, "reused_version")
    witness.call(offline=True)
    prove("9", 8, "9", 8, 503, "offline")
    witness.call(offline=False)
    witness.call(pause=True)
    scope, job = offer()
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(c.call, "qa", "workspace.read", 403, job=job)
        try:
            require(witness.call(wait=True), "no independent confirmation")
            owner.call(append=[{"inventory_scope": scope}])
            c.call("editor", "workday.get")
        finally:
            witness.call(**{"continue": True})
        result.result(8)
    history.append(
        dict(
            cycle=cycle,
            case="withdrawn_pending",
            api=["9", 8],
            proof=["9", 8],
            status=c.calls[-1]["status"],
        )
    )
    require(count(a) == 1, "late verification changed shared facts")
    c.call("qa", "erp.check", 404, scope=scope)
    prove("9", 8, "9", 8, 200)
    return dict(
        alerted=recipients,
        before=before,
        alerted_after_withdrawal=cleared,
        after=after,
    )


def count(a):
    with a.cv:
        return a.one(
            "SELECT count(*) FROM tool_audit WHERE op='erp.inventory.preview'"
        )[0]


def order(root, c, peers, routes, source, version, target):
    owner = peers["owner"]
    history = []
    with opened(root, c, routes) as (a, port, actor, desk, _):
        for name in TEAM:
            if name != "qa":
                c.call(name, "workspace.open")
        feed, scan = directory(a, actor.token, source, "member1")
        handle = port.offer(actor.ref, scan)
        c.call("lead", "workspace.read", 404, job=handle)
        c.call("qa", "workspace.read", job=handle)
        run = select(a, "qa", feed, scan, CSV)
        c.call("qa", "workspace.read", job=port.offer(actor.ref, run))
        require(
            c.call("qa", "drive.report", run=run)["order"]["quantity"] == "42",
            "wrong order",
        )
        c.call(
            "qa",
            "field.set",
            doc=source,
            topic="stock.required",
            version=version,
            value="42",
            expected=0,
        )
        agenda = attempts(
            a, c, peers, port, actor, desk, source, target, run, history, 1
        )
        with a.cv:
            row, folder = a.drive._access("qa", feed)
            expires = row["expires"]
        observation = burst(c, owner)
    for cycle in (2, 3):
        with opened(root, c, routes) as (a, port, actor, desk, _):
            c.call("qa", "drive.report", 404, run=run)
            require(
                a.drive.authorize(actor.token, folder, expires) == feed,
                "changed original feed",
            )
            attempts(
                a, c, peers, port, actor, desk, source, target, run, history, cycle
            )
            require(count(a) == cycle + 1, "unverified inventory audit")
            require(
                a.one("SELECT count(*) FROM inventory_heads")[0] == 1,
                "multiple stock authorities",
            )
            require(
                a.one(
                    "SELECT count(*) FROM tool_audit WHERE op='erp.inventory.disputed'"
                )[0]
                == 2,
                "missing contradiction",
            )
    return feed, observation, history, agenda


def cut(root, point):
    with store(root) as a:
        spaces = Workspaces(a, Issuer.load(root / "issuer.json"))

        def fault(current):
            if current == point:
                os._exit(71)

        a.fault = fault
        spaces.sync.refresh()
        raise AssertionError("requested exit was not reached")


def snapshot(root):
    with store(root) as a:
        require(
            a.one("PRAGMA quick_check")[0] == "ok"
            and not a.one("PRAGMA foreign_key_check"),
            "broken recovery",
        )
        pos, goal = a.one("SELECT position,goal FROM revocation_cursor")
        return dict(
            position=pos,
            goal=goal,
            feed_retires=a.one(
                "SELECT count(*) FROM drive_feeds WHERE revoked IS NOT NULL"
            )[0],
            workspace_closes=a.one(
                "SELECT count(*) FROM changes WHERE kind='workspace-close'"
            )[0],
            files=a.one("SELECT count(*) FROM drive_runs WHERE item IS NOT NULL")[0],
            observations=count(a),
        )


def interrupted(root, c, owner, sessions, feed):
    # Disconnection while serving an already admitted user. The active
    # introspection answer has not changed when the service comes back.
    with child(root, c):
        c.call("lead", "workspace.open")
        c.call("planner", "workspace.open")
        owner.call(offline=True)
        c.call("planner", "workday.get", 503)
        require(owner.call(append=[sessions["lead"]]) == 3, "missing retirement")
        owner.call(offline=False)
        c.call("planner", "workday.get", 401)
        c.call("lead", "workspace.open", 401)
        c.call("planner", "workspace.open")
    old = snapshot(root)
    require(
        old
        == dict(
            position=3,
            goal=3,
            workspace_closes=1,
            feed_retires=0,
            files=1,
            observations=4,
        ),
        "unexpected starting checkpoint",
    )

    # No Office process is present when these changes are recorded. A notice
    # can arrive twice or before admission. All three pages must be checked.
    events = (
        [{"drive_feed": feed}, sessions["qa"], sessions["qa"]]
        + [{"jti": "never-admitted-" + str(i)} for i in range(13)]
        + [sessions["editor"], sessions["buyer"]]
    )
    require(owner.call(append=events) == 21, "unexpected page size")
    checkpoints = len(owner.call()["checkpoints"])
    cuts = {}
    for point in ("before_commit", "after_commit"):
        crash = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-Werror",
                str(Path(__file__).resolve()),
                "--cut",
                str(root),
                point,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=12,
        )
        require(
            crash.returncode == 71 and not crash.stdout and not crash.stderr,
            "wrong interruption",
        )
        cuts[point] = snapshot(root)
    require(cuts["before_commit"] == old, "cursor or source escaped rollback")
    partial = dict(
        position=19,
        goal=21,
        workspace_closes=15,
        feed_retires=1,
        files=0,
        observations=4,
    )
    require(
        cuts["after_commit"] == partial, "withdrawals and cursor not committed together"
    )

    # A late event cannot be skipped by finishing the previously announced head.
    owner.call(offline=True)
    boot = subprocess.run(
        [
            sys.executable,
            "-SB",
            "-Werror",
            str(ROOT / "office_web.py"),
            "serve",
            "--data",
            str(root / "store"),
            "--port",
            "0",
            "--model",
            "off",
            "--enterprise",
            str(root / "issuer.json"),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=12,
    )
    require(
        boot.returncode == 1
        and not boot.stdout
        and b"Cannot confirm current revocations" in boot.stderr,
        "offline readiness",
    )
    require(snapshot(root) == partial, "offline start changed position")
    require(owner.call(append=[sessions["clerk"]]) == 22, "missing late event")
    owner.call(offline=False)
    with child(root, c):
        for name in ("qa", "lead", "editor", "buyer", "clerk"):
            c.call(name, "workspace.open", 401)
        c.call("planner", "workspace.open")
        c.call("planner", "workday.get")
    actual = owner.call()["checkpoints"][checkpoints : checkpoints + 4]
    require(
        actual == [[3, 0, 21], [3, 0, 21], [19, 21, 21], [21, 0, 22]],
        "wrong snapshot sequence",
    )
    final = snapshot(root)
    require(
        final == dict(partial, position=22, goal=22, workspace_closes=18),
        "unexpected final cursor",
    )
    return dict(
        before=old,
        cuts=cuts,
        after=final,
        requests=actual,
        offline_ready=False,
        stale_admissions=0,
    )


def catch_up(root, owner, sessions):
    """Use the operator CLI on a restored copy. No API accepts employees here."""
    current, restored = root / "current", root / "restored"
    with store(root) as app:
        pin = backup(app, current)
    restore(current, restored, pin)
    release_restore(restored, current, pin)

    def drain(code):
        proc = subprocess.run(
            [
                sys.executable,
                "-SB",
                "-Werror",
                str(ROOT / "office_web.py"),
                "sync-withdrawals",
                "--data",
                str(restored),
                "--enterprise",
                str(root / "issuer.json"),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=16,
        )
        require(proc.returncode == code, "wrong drain exit")
        if code == 2:
            require(
                not proc.stdout and b"Cannot confirm" in proc.stderr, "false success"
            )
            return None
        require(not proc.stderr, "unexpected diagnostic")
        return json.loads(proc.stdout)

    start = len(owner.call()["checkpoints"])
    events = [dict(jti=f"downtime-{i}") for i in range(1024)] + [sessions["planner"]]
    require(owner.call(append=events) == 1047, "missed long backlog")
    partial = drain(3)
    require(partial == dict(position=1046, goal=1047, complete=False), "exposed a gap")
    owner.call(offline=True)
    drain(2)
    last = dict(jti="late-after-backup")
    require(owner.call(append=[last]) == 1048, "lost late change")
    owner.call(offline=False)
    done = drain(0)
    require(done == dict(position=1048, goal=1048, complete=True), "stale snapshot")
    steps = owner.call()["checkpoints"][start:]
    require(
        len(steps) == 66
        and steps[0] == [22, 0, 1047]
        and steps[-2:] == [[1046, 1047, 1047], [1047, 0, 1048]],
        "wrong repair position",
    )
    a = Office(restored, Offline(), workers=0)
    try:
        with a.cv:
            owner_client = Issuer.load(root / "issuer.json")
            for event in (sessions["planner"], last):
                require(
                    a.one(
                        "SELECT 1 FROM receipts WHERE op='workspace.close' AND nonce=?",
                        (owner_client.reference(owner_client.issuer, event["jti"]),),
                    ),
                    "missing retirement in restored copy",
                )
            require(count(a) == 4, "lost inventory history")
    finally:
        a.stop()
    require(snapshot(root)["position"] == 22, "live store changed during rehearsal")
    return dict(
        after_restore=22, batch=partial, final=done, pages=len(steps), exits=[3, 2, 0]
    )


def execute(root):
    with ExitStack() as processes:
        with store(root) as initial:
            _, source, version, target = enroll(initial)
            peers, routes, logins, sessions = processes.enter_context(
                sources(root, initial, source, TEAM)
            )
        c = Client(logins)
        feed, observation, history, agenda = order(
            root, c, peers, routes, source, version, target
        )
        owner = peers["owner"]
        recovery = interrupted(root, c, owner, sessions, feed)
        restored = catch_up(root, owner, sessions)
        state = owner.call()
        api = peers["inventory"].call()
        witness = peers["witness"].call()
        drive = peers["wedrive"].call()
        require(drive == dict(list=1, file=1, download=1), "unexpected file transfer")
        require(
            state["issued"] == state["redeemed"] == 14 and state["pending"] == 0,
            "missing single-use claim",
        )
        require(
            state["handles"][:2] == [{"drive_feed": feed}] * 2
            and len({h["inventory_scope"] for h in state["handles"][2:]}) == 12,
            "crossed handles",
        )
        require(
            api["preview"] == len(history) == 12
            and witness["confirmed"] == 11
            and state["unverified_inventory"] == 1,
            "bad confirmation count",
        )
        require(len({p.proc.pid for p in peers.values()}) == 4, "shared child")
        ledger = (root / "store" / "ledger.sqlite").read_bytes()
        require(
            all(
                text.encode() not in ledger
                for text in [
                    *logins.values(),
                    *(s["jti"] for s in sessions.values()),
                    *(
                        json.loads((root / name).read_text())["client_secret"]
                        for name in ("issuer.json", "verifier.json")
                    ),
                ]
            ),
            "raw employee credential retained",
        )
        return dict(
            fixture="loopback-synthetic",
            employees=len(TEAM),
            provider_processes=len(peers),
            coordination=agenda,
            file_service=drive,
            approved_reads=state["issued"],
            redeemed=state["redeemed"],
            inventory=dict(
                reads=api["preview"],
                proofs=witness["confirmed"],
                accepted=recovery["after"]["observations"],
                attempts=history,
                blocked=dict(Counter(x["case"] for x in history if x["status"] != 200)),
            ),
            recovery=recovery,
            catch_up=restored,
            observations=observation,
        )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--cut"]:
        cut(Path(sys.argv[2]), sys.argv[3])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--out", type=Path, required=True)
        args = parser.parse_args()
        with tempfile.TemporaryDirectory() as tmp:
            result = execute(Path(tmp))
        with args.out.open("x") as out:
            out.write(encode(result) + "\n")
