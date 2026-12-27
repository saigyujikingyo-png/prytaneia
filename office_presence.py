"""An opt-in, unattended desk monitor in the existing shift reader.

This synthetic host only indexes live, local Office facts. No staff session,
impersonation, model, external call, notification send or database write.
The durable sources of truth remain the task, receipt and document ledgers.
"""

import sqlite3
import time
from dataclasses import dataclass

from central import Rejected, integer
from office_consult import classify, consultations, outcomes
from office_files import fail
from office_library import board, digest, exact
from office_resume import boundary, previous
from office_workflow import earlier, visible
from office_storage import DIGEST

MAX_WAIT = 3000
MAX_WAITERS = 10


@dataclass(frozen=True)
class Signal:
    revision: str
    attention: int
    questions: int
    matters: int = 0
    triggered: int = 0


def _attention(a, actor, shelf):
    """Match Today's latest authorized drafts even when later pages are hidden."""
    if shelf["more"]:
        from office_library import library_page

        cursor = None
        while True:
            page = library_page(a, actor, before=cursor, status="attention")
            yield from page["entries"]
            if not page["more"]:
                return
            cursor = page["next"]
    else:
        # Entries are already in descending order. Only the last submission
        # by this person can be an outstanding correction.
        latest = set()
        for item in shelf["entries"]:
            if {"publish", "review"}.intersection(item["actions"]):
                yield item
            if item["author"] != actor or item["status"] in ("official", "history"):
                continue
            doc = item["doc"]
            if doc not in latest and item["status"] in ("stale", "returned"):
                yield item
            latest.add(doc)


def _snapshot(a, actor, day, shelf, issues, recap, decisions, work):
    """Opaque per-person revision. Never use a global event ID in a response."""
    from office_links import _latest

    roles = [
        (p["id"], p["role"], p["receiver"], p["archive"]) for p in shelf["projects"]
    ]
    private = [(r["item"], r["head"]) for r in shelf["mine"]]
    behind = {r["doc"] for r in shelf["mine"] if r["behind"]}
    mine = {r["doc"] for r in shelf["mine"]}
    tasks = [
        (r["doc"], r["version"], r["status"])
        for r in _attention(a, actor, shelf)
        if r["status"] != "stale" or r["doc"] not in mine
    ]
    files = [
        (
            r["doc"],
            r["version"],
            r["status"],
            r["released"],
            r["actions"],
            r["reviewer"],
        )
        for r in shelf["entries"]
    ]
    prompts = [q for q in issues if q["state"] not in ("waiting", "answered")]
    key = digest(
        [
            "presence/1",
            actor,
            day["revision"],
            roles,
            files,
            tasks,
            private,
            shelf["inbox"],
            # Completing local preparation isn't a new human interaction.
            # Restarting or warming the reader must not alert people twice.
            [{k: v for k, v in item.items() if k != "finding"} for item in issues],
            _latest(a, actor)[0],
            recap,
            decisions,
            work,
        ]
    )
    # An action can also be reachable through the library. Count the decision
    # once; monitoring does not infer whether a human message has been read.
    discussed = {q["doc"] for q in issues}
    ordinary = ({doc for doc, _, _ in tasks} | behind) - discussed
    urgent = sum(
        1
        for r in day["queue"]
        if r["priority"] < 4 and r.get("doc") not in discussed | ordinary
    )
    matters = sum(int(item["attention"]) for item in work["matters"])
    links = work.get("memory", {}).get("records", [])
    matters += sum(int(item["attention"]) for item in links)
    triggered = [r for r in work["routines"] if r["state"] == "ready"]
    # Collecting the final reply is already a single ready consultation.
    repeated = {q["key"] for q in prompts if q["state"] == "ready"}
    extra = sum(r["source"].get("consultation") not in repeated for r in triggered)
    return Signal(
        key,
        urgent + len(prompts) + len(ordinary) + matters + extra,
        len(issues),
        len(work["matters"]) + len(links),
        len(triggered),
    )


def _questions(a, actor):
    issues = consultations(a, actor)
    previous_checks = a._presence.findings.get(actor, {})
    for issue in issues:
        if issue["reviewer"] == actor and issue["key"] in previous_checks:
            issue["finding"] = previous_checks[issue["key"]]
    return issues


def observe(a, actor, day, shelf):
    issues = _questions(a, actor)
    recap = previous(a, actor)
    decisions = outcomes(a, actor, {r["doc"] for r in issues})
    work = visible(a, actor)
    signal = _snapshot(a, actor, day, shelf, issues, recap, decisions, work)
    return dict(
        revision=signal.revision,
        attention=signal.attention,
        issues=issues,
        recap=recap,
        decisions=decisions,
        workflow=work,
    )


class Presence:
    """A single condition reader for all paired employees, even without windows."""

    def __init__(self, a, actors):
        self.a = a
        self.actors = tuple(dict.fromkeys(actors))
        self.signals = {}
        self.findings = {}
        self.next_actor = 0
        self.waiters = set()
        self.completed = 0
        self.faults = 0
        with a.cv:
            if getattr(a, "_presence", None) is not None or a.stopping:
                fail(409)
            a._presence = self
            a.enable_preparation()
            a.cv.notify_all()

    def boundary(self):
        return earlier(self.a, boundary(self.a))

    def _compute(self, actor):
        from office_team import today

        a = self.a
        state = a.staff.state(actor)
        if not state or not state["active"]:
            fail()
        cases = _questions(a, actor)
        return _snapshot(
            a,
            actor,
            today(a, actor, for_monitor=True),
            board(a, actor),
            cases,
            previous(a, actor),
            outcomes(a, actor, {r["doc"] for r in cases}),
            visible(a, actor),
        )

    def prepare(self, stamp, until):
        a = self.a

        def expired():
            return (
                a.stopping
                or stamp != (a.db.total_changes, a.erp.serial)
                or a.now() >= until
            )

        for _ in self.actors:
            with a.cv:
                if expired():
                    return
                # A busy office must not starve people late in the roster.
                actor = self.actors[self.next_actor]
                self.next_actor = (self.next_actor + 1) % len(self.actors)
            try:
                with a.cv:
                    if expired():
                        return
                    state = a.staff.state(actor)
                    if not state or not state["active"]:
                        fail()
                    review = [
                        q for q in consultations(a, actor) if q["reviewer"] == actor
                    ]
                    prior = self.findings.get(actor, {})
                findings = {}
                for question in review[:16]:
                    with a.cv:
                        if expired():
                            return
                    k = question["key"]
                    if k in prior and prior[k] != "unverified":
                        findings[k] = prior[k]
                        continue
                    try:
                        findings[k] = classify(a, actor, question)
                    except (Rejected, OSError, UnicodeError, ValueError):
                        findings[k] = "unverified"
                with a.cv:
                    if expired():
                        return
                    self.findings[actor] = findings
                    signal = self._compute(actor)
                    if expired():
                        return
                    self.signals[actor] = stamp, until, signal
                    a.cv.notify_all()
            except (Rejected, OSError, sqlite3.Error, ValueError) as e:
                with a.cv:
                    self.signals.pop(actor, None)
                    self.findings.pop(actor, None)
                    if not isinstance(e, Rejected) or e.status not in (403, 404):
                        self.faults += 1
                    a.cv.notify_all()
        with a.cv:
            self.completed += 1
            a.cv.notify_all()

    def watch(self, actor, msg, check):
        """Advisory revision only. Re-read every actual field with a live session."""
        exact(msg, "op", "since", "wait_ms")
        since, delay = msg["since"], integer(msg["wait_ms"])
        if actor not in self.actors:
            fail()
        if since is not None and (
            type(since) is not str or not DIGEST.fullmatch(since)
        ):
            fail(400)
        if delay > MAX_WAIT or (since is None and delay):
            fail(400)
        finish = time.monotonic() + delay / 1000
        coalesce = None
        a = self.a
        with a.cv:
            if delay:
                if actor in self.waiters or len(self.waiters) >= MAX_WAITERS:
                    fail(429)
                self.waiters.add(actor)
            try:
                while True:
                    if a.stopping:
                        fail(503)
                    check()
                    stamp = a.db.total_changes, a.erp.serial
                    until = self.boundary()
                    old = self.signals.get(actor)
                    if old and old[:2] == (stamp, until):
                        signal = old[2]
                    else:
                        # Give the single observer a bounded opportunity to
                        # coalesce a burst. Fall back to a fresh local read.
                        now = time.monotonic()
                        if delay and coalesce is None:
                            coalesce = min(finish, now + 0.4)
                        if coalesce and coalesce > now:
                            a.cv.wait(coalesce - now)
                            continue
                        signal = self._compute(actor)
                    if until is not None and a.now() >= until:
                        continue
                    left = finish - time.monotonic()
                    if signal.revision != since or left <= 0:
                        check()
                        return dict(
                            revision=signal.revision, attention=signal.attention
                        )
                    if until is not None:
                        left = min(left, until - a.now())
                    a.cv.wait(max(0, left))
            finally:
                if delay:
                    self.waiters.discard(actor)
