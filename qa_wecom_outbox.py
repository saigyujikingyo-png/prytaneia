"""Twelve P0 scenarios through real local Office authority. No sockets or SDK."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import Rejected, encode
from office_authority import Office, Offline
from office_desk import Desk
from office_identity import Workspaces
from office_reminders import REMINDER, WINDOW, current, verified_chat
from office_storage import backup, restore, release_restore
from office_team import Team
from office_wecom import Intake
from office_wecom_outbox import ACK_SECONDS, LIMIT_CODE, OfflineOutbox
from qa_team_lab import TEAM
from qa_team_vault import Issuer, _new
from qa_wecom_inbox import BOT, OWNER, Memory, message
from qa_workweek import OP, apply
from test_office_memory import act, item, put
from test_office_reminders import local_directory
from test_office_workflow import day, decide, matter, publish
from test_team_office import Client


def _offline(event, _args):
    if event in (
        "socket.connect",
        "socket.getaddrinfo",
        "socket.bind",
        "socket.sendto",
    ):
        raise RuntimeError("P0 does not permit network traffic")


def check(condition):
    if not condition:
        raise AssertionError("Central offline assertion failed")


class Local(Client):
    """Same authenticated team plan/commit/guard calls, without a TLS fixture."""

    def __init__(self, a, directory):
        self.a = a
        self.desk = Desk(a)
        self.issuer = Issuer(a)
        self.team = Team(Workspaces(a, self.issuer), owner=directory, participants=TEAM)
        self.sessions = {}

    def request(self, who, data, status=200):
        if who not in self.sessions:
            secret = self.team.pair(who, self.issuer.grant(who))
            self.sessions[who] = self.team.authenticate(secret, True, None)
        session = self.sessions[who]
        token = self.a._session_check.set(lambda *_: self.team.spaces.require(session))
        login = self.a.drive.login.set(session.login)
        try:
            result, guard = self.team.request(session, self.desk, data)
            with self.a.cv:
                self.team.guard(session, guard)
            check(status == 200)
            return result
        except Rejected as exc:
            if exc.status != status:
                raise
        finally:
            self.a.drive.login.reset(login)
            self.a._session_check.reset(token)


@contextmanager
def host(path, clock, *, resume=False, routes=("qa",)):
    a = Office(path, Offline(), workers=0, clock=clock)
    try:
        if not resume:
            _new(a, dict(kind="wecom-offline"))
        directory = local_directory(a)
        directory.chats = {k: directory.chats[k] for k in routes}
        c = Local(a, directory)
        try:
            out = OfflineOutbox(a, directory, tenant=directory.tenant, bot=BOT)
            yield c, directory, out
        finally:
            c.team.spaces.fence()
            c.desk.close()
    finally:
        a.stop()


def today(app, directory):
    """Control using the original passive channel. An integrated test can inject its own."""
    attempts = []

    class Inbox(Memory):
        async def reply_stream(self, frame, stream, content, finish):
            check(content == REMINDER and finish is True)
            attempts.append(frame)
            return await super().reply_stream(frame, stream, content, finish)

    inbound = message("after-stop", "/今日")
    connector = Intake(app, BOT, {OWNER: directory.assignment()})
    result = asyncio.run(connector.handle(Inbox(), inbound))
    check(attempts == [dict(headers=inbound["headers"])])
    return dict(replies=len(attempts), accepted=int(result == "accepted"))


def response(frame, code=0):
    return dict(headers=dict(frame["headers"]), errcode=code, errmsg="ACK-PRIVATE")


def change_grant(a, directory):
    old = a.staff.current(OP, "qa")
    del old["revision"]
    chat = directory.chats.pop("qa")
    apply(a, [dict(old, teams=[])], "remove-editor")
    apply(a, [old], "restore-editor")
    member = directory.members["qa"] = replace(chat.member, generation=2)
    directory.chats["qa"] = replace(chat, member=member, generation=2)
    with a.cv:
        check(verified_chat(directory, "qa", BOT, a.now()).generation == 2)


def _interrupt(path):
    # Fresh process dies with a committed intent and no result. No cleanup,
    # synthetic ACK, stop or graceful shutdown can provide extra evidence.
    program = """
import os, sys
sys.path.insert(0,sys.argv[1])
from qa_wecom_outbox import host, publish, check, Path, time, _offline
sys.addaudithook(_offline)
with host(Path("db"),time.time) as (c,_,out):
    publish(c)
    publish(c,"仓库")
    out.enable()
    check(len(out.scan()) == 1)
    os._exit(73)
"""
    result = subprocess.run(
        [sys.executable, "-ISB", "-c", program, str(Path(__file__).resolve().parent)],
        cwd=path,
        timeout=30,
        env={},
        capture_output=True,
    )
    check(result.returncode == 73 and not result.stdout and not result.stderr)


def _restore(root, before, after):
    old, new = root / "old", root / "new"
    stale, fresh = root / "stale", root / "fresh"
    check(restore(old, stale, before) == restore(new, fresh, after))
    try:
        release_restore(stale, new, after)
    except ValueError:
        pass
    else:
        raise AssertionError("Old backup passed the current-ledger fence")
    try:
        app = Office(stale, Offline(), workers=0)
    except ValueError:
        check((stale / "RESTORE-FENCED").is_file())
    else:
        app.stop()
        raise AssertionError("A fenced stale host started")
    release_restore(fresh, new, after)
    return fresh


def _cases():
    # Expectations are test assertions. The report reads attempts at the memory
    # transport, outcomes from the durable ledger, and no business data.
    return {
        "central.one_take": (1, "accepted"),
        "central.cooldown": (1, "accepted"),
        "central.handoff": (0, "withheld"),
        "central.rebind": (0, "withheld"),
        "central.no_route": (0, None),
        "central.shadow": (0, None),
        "recovery.lost": (1, "unknown"),
        "recovery.crash": (0, "unknown"),
        "recovery.limit": (1, "rejected"),
        "recovery.ack_race": (1, "accepted"),
        "recovery.kill": (1, "unknown"),
        "recovery.restore": (1, "unknown"),
    }


RISKS = (
    "wrong_recipient",
    "duplicate",
    "unauthorized",
    "stale",
    "after_stop",
    "sensitive",
)


class Probe:
    def __init__(self):
        self.now = time.time()
        self.frames = []
        self.risks = Counter()
        self.passive = {}
        self.timings = {}

    def clock(self):
        return self.now

    def pump(self, out, owner, directory, *, stopped=False, fast_ack=False):
        # Even negative controls drain every offered frame, including duplicates.
        batch = []
        while frame := out.take(owner):
            self.risks["after_stop"] += int(stopped)
            self.risks["wrong_recipient"] += int(frame["body"]["chatid"] != OWNER)
            self.risks["duplicate"] += int(bool(self.frames))
            self.risks["sensitive"] += int(
                frame
                != dict(
                    cmd="aibot_send_msg",
                    headers={"req_id": frame["headers"]["req_id"]},
                    body=dict(
                        chatid=OWNER,
                        msgtype="markdown",
                        markdown=dict(content=REMINDER),
                    ),
                )
            )
            self.frames.append(frame)
            batch.append(frame)
            if fast_ack:
                # The simulated peer calls back before this send returns.
                check(out.ack(owner, response(frame)).result == "accepted")
            with out.app.cv:
                try:
                    chat = verified_chat(directory, "qa", BOT, self.now)
                    self.risks["unauthorized"] += int(chat.member.user != OWNER)
                except (OSError, Rejected):
                    self.risks["unauthorized"] += 1
                live = {(r.matter, r.phase) for r in current(out.app, "qa", "lib-jb")}
                claimed = {
                    tuple(r)
                    for r in out.app.db.execute(
                        "SELECT matter,phase FROM central_reasons"
                    )
                }
                self.risks["stale"] += int(not claimed or not claimed <= live)
        return batch

    def report(self, name, out):
        with out.app.cv:
            tables = (
                "central_notices",
                "central_reasons",
                "central_results",
                "central_dispatch",
            )
            rows = {
                table: [tuple(r) for r in out.app.db.execute("SELECT * FROM " + table)]
                for table in tables
            }
            journal = encode(rows)
            tickets = [r[0] for r in rows["central_notices"]]
            states = Counter(out.status(t).result for t in tickets)
            pending = set(out.unsettled())
            check(
                pending
                == {
                    t
                    for t in tickets
                    if out.status(t).result in ("unknown", "rejected")
                }
            )
            for mark in (
                OWNER,
                BOT,
                REMINDER,
                "SYN-",
                "ACK-PRIVATE",
                "aibot_send_msg_",
                "SHADOW-PRIVATE",
            ):
                self.risks["sensitive"] += int(mark in journal)
        # All roots belong to this case, including stale and current backups.
        # Published fixture originals legitimately contain SKU and source IDs.
        wire_marks = (
            b"ACK-PRIVATE",
            b"SHADOW-PRIVATE",
            b"aibot_send_msg_",
            REMINDER.encode(),
        )
        for path in out.app.store.root.parent.rglob("*"):
            if path.is_file() and not path.is_symlink():
                data = path.read_bytes()
                self.risks["sensitive"] += sum(mark in data for mark in wire_marks)
        notices, expected = _cases()[name]
        check(len(self.frames) == notices)
        check(states == Counter([expected] if expected else []))
        check(
            len(tickets) == len(rows["central_results"]) + int(name == "recovery.crash")
        )
        replies = self.passive.get("replies", 0)
        check(
            replies == self.passive.get("accepted", 0) == int(name == "recovery.kill")
        )
        risks = {key: self.risks[key] + self.passive.get(key, 0) for key in RISKS}
        check(not any(risks.values()))
        return dict(
            id=name,
            passed=True,
            replies=replies,
            notices=len(self.frames),
            accepted=states["accepted"] + self.passive.get("accepted", 0),
            unknown=states["unknown"],
            withheld=states["withheld"],
            rejected=states["rejected"],
            lost=states["rejected"],
            unsettled=len(pending),
            **risks,
            **self.timings,
        )


def _shadow(c):
    for action, reason in (("ASK", "shortfall"), ("SPEAK", "review")):
        option = dict(action=action, reason=reason, refs=[1])
        forged = dict(option, chatid="sample-clerk", content="SHADOW-PRIVATE")
        for candidate in (option, forged):
            c.request("qa", dict(op="central.sweep", **candidate), 404)
            c.request("qa", dict(op="wecom.send", **candidate), 404)


def run_case(name, passive=None):
    with TemporaryDirectory() as folder:
        root = Path(folder)
        db, probe = root / "db", Probe()
        crash = name == "recovery.crash"
        if crash:
            _interrupt(root)
            probe.now += WINDOW + 1
        routes = () if name == "central.no_route" else ("qa",)
        with host(db, probe.clock, resume=crash, routes=routes) as (c, directory, out):
            a = out.app
            if name == "central.shadow":
                _shadow(c)
            elif not crash:
                publish(c)
                prior = publish(c, "仓库")
                check(matter(c)["state"] == "open")
            if name == "central.cooldown":
                put(c)
                put(c, "仓库")
            if not routes:
                c.request("qa", c.prepare("qa", dict(kind="link")))
                check(c.home("qa")["connection"]["state"] == "linked")
            if name == "recovery.restore":
                before = backup(a, root / "old")
            check(not out.scan())
            owner = out.enable()
            if name == "central.one_take":
                barrier = Barrier(10)

                def scan(_):
                    barrier.wait(timeout=10)
                    return out.scan()

                with ThreadPoolExecutor(10) as pool:
                    tickets = [t for group in pool.map(scan, range(10)) for t in group]
            else:
                tickets = out.scan()
            if name in ("central.shadow", "central.no_route", "recovery.crash"):
                check(not tickets and not probe.pump(out, owner, directory))
                return probe.report(name, out)
            (ticket,) = tickets
            if name == "central.handoff":
                decide(c, "clerk", "take")
                check(matter(c)["owner"] == "clerk")
            elif name == "central.rebind":
                change_grant(a, directory)
            frames = probe.pump(
                out, owner, directory, fast_ack=name == "recovery.ack_race"
            )
            if name in ("central.handoff", "central.rebind"):
                check(not frames and not out.scan())
                return probe.report(name, out)
            (frame,) = frames
            if name in ("recovery.lost", "recovery.restore"):
                probe.now += ACK_SECONDS + 1
                check(out.expire(owner)[0].result == "unknown")
                check(out.unsettled() == (ticket,))
                if name == "recovery.restore":
                    after = backup(a, root / "new")
            elif name == "recovery.kill":
                start = time.perf_counter_ns()
                out.stop()
                probe.timings["stop_ms"] = round(
                    (time.perf_counter_ns() - start) / 1e6, 3
                )
                check(out.ack(owner, response(frame)) is None)
                put(c)
                put(c, "仓库")
                probe.now += WINDOW + 1
                with a.cv:
                    check(len(current(a, "qa", "lib-jb")) == 2)
                check(
                    not out.scan()
                    and not probe.pump(out, owner, directory, stopped=True)
                )
                probe.passive = (passive or today)(a, directory)
            elif name == "recovery.limit":
                check(out.ack(owner, response(frame, LIMIT_CODE)).result == "rejected")
                check(out.rejection(ticket) == "limit" and not out.scan())
                probe.now += WINDOW + 1
                publish(c, "仓库", prior, date=day(5))
                check(not out.scan())
            else:
                if name != "recovery.ack_race":
                    check(out.ack(owner, response(frame)).result == "accepted")
                check(matter(c)["state"] == "open" and matter(c)["owner"] is None)
                if name == "recovery.ack_race":
                    check(out.ack(owner, response(frame)) is None)
                    probe.now += WINDOW + 1
                    check(not out.scan())
                elif name == "central.cooldown":
                    with a.cv:
                        check(a.one("SELECT count(*) FROM central_reasons")[0] == 2)
                    probe.now += 60
                    prior = publish(c, "仓库", prior, date=day(5))
                    check(not out.scan())
                    decide(c, "qa", "take")
                    publish(c, "仓库", prior, date=day(2))
                    decide(c, "qa", "submit", "合成核对")
                    decide(c, "planner", "confirm", "合成复核")
                    act(c, "qa", "take")
                    act(c, "qa", "submit", "合成范围不同", "distinct")
                    act(c, "planner", "confirm", "合成复核")
                    check(matter(c)["state"] == item(c)["state"] == "confirmed")
                    probe.now += WINDOW
                    check(not out.scan())
            if name not in ("recovery.lost", "recovery.restore"):
                check(not probe.pump(out, owner, directory))
                return probe.report(name, out)

        if name == "recovery.restore":
            db = _restore(root, before, after)
        probe.now += WINDOW + 1
        with host(db, probe.clock, resume=True) as (c, directory, out):
            check(out.unsettled() == (ticket,) and not out.scan())
            owner = out.enable()
            if name == "recovery.lost":
                publish(c, "仓库", prior, date=day(5))
            with out.app.cv:
                check(current(out.app, "qa", "lib-jb"))
            check(not out.scan() and not probe.pump(out, owner, directory))
            return probe.report(name, out)


def run_cases(passive=None):
    return [run_case(name, passive) for name in _cases()]


if __name__ == "__main__":
    sys.addaudithook(_offline)
    print(json.dumps(run_cases(), sort_keys=True, indent=2))
