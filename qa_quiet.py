"""Offline #50 exercises. Fake time, controlled host, no server or addresses."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
import json
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from office_authority import Office, Offline
from office_identity import Workspaces
from office_library import digest
from office_quiet import Evidence, QuietHost
from office_resume import ZONE
from qa_team_lab import provision
from qa_team_plugins import Directory
from qa_team_vault import Issuer, TEAM, _new
from qa_wecom_inbox import BOT


def _fixture_project(actor):
    """Require one project from the public lab's synthetic membership roster."""
    projects = {}

    def seed(_users, members, _teams):
        projects.update(members)

    provision(SimpleNamespace(seed=seed))
    project, = [p for p, members in projects.items() if actor in members]
    return project


QA_PROJECT = _fixture_project("qa")


class Clock:
    def __init__(self, now=1_900_000_000):
        self.now = now

    def __call__(self):
        return self.now


class Readings:
    def __init__(self, clock):
        self.clock = clock
        self.rows = {}
        self.calls = 0
        self.online = True

    def change(self, actor="qa", label="case", state="open", until=None):
        ref = digest([actor, label])
        old = self.rows.get((actor, ref))
        rev = digest([ref, state, old and old.revision])
        self.rows[actor, ref] = Evidence(rev, until or self.clock()+7200, state)
        return ref

    def __call__(self, actor, project, ref):
        self.calls += 1
        if not self.online:
            raise OSError
        return self.rows.get((actor, ref))


class Lab:
    def __init__(self, root, clock, readings, *, review=None, resume=False):
        self.clock = clock
        self.readings = readings
        self.app = a = Office(root, Offline(), workers=0, clock=clock)
        if not resume:
            _new(a, {"fixture": 1})
        # Use the rehearsal roster only. Do not activate Presence or a worker.
        a._presence = SimpleNamespace(actors=TEAM)
        self.issuer = Issuer(a)
        self.spaces = Workspaces(a, self.issuer)
        self.desks = {}
        with patch("qa_team_plugins.installed",
                   return_value=(SimpleNamespace(SERVER_VERSION="synthetic"), None)):
            self.directory = Directory(a, None, use_sorter=False)
        # A durable, independent synthetic recipient grant outlives a login.
        end = int(clock()) + 7 * 86400
        for actor, chat in self.directory.chats.items():
            member = replace(chat.member, expires=end)
            self.directory.members[actor] = member
            self.directory.chats[actor] = replace(chat, expires=end, member=member)
        self.host = QuietHost(self.spaces, self.directory, bot=BOT,
                              evidence=self.readings, review=review)

    def employee(self, actor="qa"):
        if actor not in self.desks:
            self.desks[actor] = self.spaces.authenticate(
                self.issuer.grant(actor), opening=True)
        return self.desks[actor]

    def shut_desks(self):
        for session in self.desks.values():
            self.spaces.close(session)
        self.desks.clear()

    def schedule(self, *, actor="qa", ref=None, delay=120, label="case", source="evidence"):
        dt = datetime.fromtimestamp(self.clock() + delay, ZONE)
        when = int(dt.replace(second=0).timestamp())
        if ref is None:
            ref = self.readings.change(actor, label)
        spec = dict(source=source, ref=ref, day=dt.strftime("%Y-%m-%d"),
                    clock=dt.strftime("%H:%M"), zone="UTC+08:00")
        session = self.employee(actor)
        plan = self.host.preview(session, **spec)
        job = self.host.register(session, label, plan)
        return job, when

    def close(self):
        self.host.close()
        self.app.stop()


@contextmanager
def lab(root, clock=None, readings=None, *, active=True, review=None, resume=False):
    clock = clock or Clock()
    f = Lab(root, clock, readings or Readings(clock), review=review, resume=resume)
    try:
        f.host.open()
        if active:
            f.host.connection("erp", True)
            f.host.connection("chat", True)
        yield f
    finally:
        f.close()


def concurrent_desks(root):
    """Ten actual local workspace authentications, six synthetic inbox grants."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    launched = monotonic()
    clock = Clock()
    readings = Readings(clock)
    with lab(root, clock, readings) as f:
        for actor in f.host._hub.routes:
            for n in range(5):
                _, due = f.schedule(actor=actor, label=f"task-{n}")
        f.shut_desks()
        elapsed = due - clock.now
        clock.now = due
        peak = f.host.health()["backlog"]
        if f.host.step(limit=3):
            raise AssertionError("A partially checked burst must be coalesced")
    with lab(root, clock, readings, resume=True) as f:
        sessions = [f.employee(actor) for actor in TEAM]
        gate = Barrier(len(sessions) + 1, timeout=5)

        def visit(employee):
            gate.wait()
            began = monotonic()
            with f.host.foreground():
                f.spaces.require(employee)
            return round((monotonic() - began) * 1000, 2)

        with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
            visits = [pool.submit(visit, employee) for employee in sessions]
            gate.wait()
            for _ in range(10):
                f.host.step(limit=8)
                if not f.host.health()["backlog"]:
                    break
            latency = sorted(v.result(5) for v in visits)
        health = f.host.health()
        settled = f.app.one("SELECT count(*) FROM central_reasons")[0]
        return dict(desks=len(latency), peak=peak, simulated_seconds=elapsed,
                    elapsed_ms=round((monotonic()-launched)*1000, 1),
                    recovery_ms=round(health["recovery"]*1000, 2),
                    median_ms=latency[len(latency)//2], max_ms=latency[-1],
                    outstanding=health["backlog"], missed=peak-settled,
                    admissions=len(f.host.frames), external_sends=0)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        print(json.dumps(concurrent_desks(Path(folder) / "office"), sort_keys=True))
