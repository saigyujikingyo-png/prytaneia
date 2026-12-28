"""Synthetic request accounting, deliberately outside the Office ledger."""

from contextlib import closing
from dataclasses import dataclass
import sqlite3
from threading import Lock
from time import monotonic

from central import Obsolete
from office_attention_cycle import FOLLOW, propose
from office_library import digest


class Deferred(Exception):
    pass


class Unknown(Exception):
    pass


@dataclass(frozen=True)
class Ticket:
    job: str
    basis: str
    step: int
    expires: float
    deadline: float

    @property
    def key(self):
        return digest([self.job, self.basis, self.step])


class Receipts:
    """Record only opaque bounded decisions. Never store model text or a prompt."""

    def __init__(self, path):
        self.path = path
        self.lock = Lock()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS turns(
               id TEXT PRIMARY KEY, job TEXT NOT NULL,
               state TEXT NOT NULL, choice TEXT, expires REAL NOT NULL, deadline REAL NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS job_turns ON turns(job,state)")

    def claim(self, ticket):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            lost = db.execute(
                "SELECT 1 FROM turns WHERE job=? AND state='unknown' LIMIT 1",
                (ticket.job,),
            ).fetchone()
            if lost:
                raise Unknown
            old = db.execute(
                "SELECT state,choice,expires,deadline FROM turns WHERE id=?",
                (ticket.key,),
            ).fetchone()
            if old:
                return old
            # A crash after intent but before a receipt holds the job.
            db.execute(
                "INSERT INTO turns VALUES(?,?,'unknown',NULL,?,?)",
                (ticket.key, ticket.job, ticket.expires, ticket.deadline),
            )

    def finish(self, ticket, state, choice=None):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE turns SET state=?,choice=? WHERE id=? AND state='unknown'",
                (state, choice, ticket.key),
            )

    def unsettled(self, job=None):
        with self.lock, closing(sqlite3.connect(self.path)) as db:
            return {
                key
                for (key,) in db.execute(
                    "SELECT id FROM turns WHERE state='unknown' AND (? IS NULL OR job=?)",
                    (job, job),
                )
            }

    def status(self, key):
        with self.lock, closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT state FROM turns WHERE id=?", (key,)).fetchone()
            return row[0] if row else "unknown"


class Dispatch:
    """A conservative, per-request reservation. No autonomous retries."""

    def __init__(self, receipts, judge, stats, *, clock, ceiling=1024):
        self.receipts, self.judge, self.stats = receipts, judge, stats
        self.clock = clock
        self.remaining = ceiling
        self.unknown = set()
        self.parents = {}
        self.busy = False
        self.epoch = 0
        self.lock = Lock()
        self.cancelled_at = self.returned_at = None
        self.running = 0

    def foreground(self, busy):
        with self.lock:
            if self.busy == busy:
                return
            self.busy = busy
            if busy:
                self.epoch += 1
                if self.running:
                    self.cancelled_at = monotonic()
                    self.stats["logical_cancels"] += self.running

    def _admit(self, epoch):
        with self.lock:
            self.stats["admissions"] += 1
            if self.busy or self.epoch != epoch:
                self.stats["foreground_deferred"] += 1
                raise Deferred
            if type(self.remaining) is not int or self.remaining <= 0:
                self.stats["budget_rejected"] += 1
                raise Deferred
            self.remaining -= 1
            self.running += 1

    def choose(self, ticket, view, current, epoch):
        """Policy checks precede and follow the single underlying request."""
        if ticket.step not in (1, 2):
            raise ValueError("No further calls")
        if self.judge is None:
            self.stats["unstarted"] += 1
            return None
        self._admit(epoch)
        sent = False
        try:
            try:
                old = self.receipts.claim(ticket)
            except Unknown:
                self.unknown.update(self.receipts.unsettled(ticket.job))
                self.stats["unknown_held"] += 1
                raise
            if old:
                self.stats["settled_held"] += 1
                if old[0] == "ok":
                    if old[1] in FOLLOW:
                        if self.clock() >= old[2] or monotonic() >= old[3]:
                            self.stats["expired_continuations"] += 1
                            return None
                        self.parents[ticket.job] = old[2:]
                    return next(
                        (r for r in view["options"] if r["action"] == old[1]), None
                    )
                return None
            if not current():
                self.receipts.finish(ticket, "withheld")
                raise Obsolete("Stopped before request")
            sent = True
            self.stats["attempts"] += 1
            try:
                answer = propose(self.judge, view, current)
            except Obsolete:
                self.receipts.finish(ticket, "cancelled")
                raise
            except OSError as exc:
                self.stats["timeouts"] += int(isinstance(exc, TimeoutError))
                self.stats["unknown"] += 1
                self.unknown.add(ticket.key)
                raise Unknown from None
            except (
                ValueError,
                TypeError,
                RecursionError,
                RuntimeError,
                KeyError,
            ) as exc:
                self.stats["invalid_actions"] += int(not isinstance(exc, RuntimeError))
                self.receipts.finish(ticket, "rejected")
                self.stats["faults"] += 1
                return None
            self.receipts.finish(ticket, "ok", answer["action"])
            self.stats["choices"] += 1
            self.stats[answer["action"].lower()] += 1
            return answer
        finally:
            with self.lock:
                self.running -= 1
                if not sent:
                    self.remaining += 1
                else:
                    self.returned_at = monotonic()
