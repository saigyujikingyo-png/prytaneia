"""One-shot central follow-ups for an isolated Office rehearsal.

No daemon, remote transport, user-provided callback, prompt or private chat.
An explicit host drives one bounded pass on a change or next wake-up.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import math
import sqlite3
import threading
import time

from central import Rejected, ident
from office_files import fail, key
from office_library import digest
from office_reminders import CentralReminders, Reason, REMINDER, WINDOW, current
from office_reminders import _DDL as _NOTICE_DDL
from office_resume import DAY, ZONE, start
from office_routines import MAX_DAYS, MAX_RUNNING
from office_storage import DIGEST


@dataclass(frozen=True)
class Evidence:
    """Fresh authorized projection, computed locally. No evidence body."""

    revision: str
    until: int
    state: str  # open, done or review


@dataclass(frozen=True)
class Plan:
    source: str
    ref: str
    day: str
    clock: str
    zone: str
    due: int
    until: int
    revision: str
    pin: str


@dataclass(frozen=True)
class _Sink:
    # No offer/send method. Final admission is to a local list only.
    tenant: str
    bot: str


class _Due(CentralReminders):
    """Share the existing person, route, cooldown, claim and receipt ledger."""

    def _eligible(self, actor):
        address = self._recipient(actor)
        if self.routes.get(actor) != address.route:
            fail(403)
        return address, self.pending(address)


_DDL = (
    """CREATE TABLE IF NOT EXISTS quiet_checkpoint(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
        cursor INTEGER NOT NULL, checked REAL, observed REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS quiet_events(
        seq INTEGER PRIMARY KEY, source TEXT NOT NULL, event TEXT NOT NULL,
        ref TEXT, UNIQUE(source,event))""",
    """CREATE TABLE IF NOT EXISTS quiet_jobs(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, route TEXT NOT NULL,
        source TEXT NOT NULL, ref TEXT NOT NULL, revision TEXT NOT NULL,
        due INTEGER NOT NULL, expires INTEGER NOT NULL, nonce TEXT NOT NULL,
        pin TEXT NOT NULL, generation INTEGER NOT NULL, state TEXT NOT NULL,
        wake REAL, budget INTEGER NOT NULL, failures INTEGER NOT NULL,
        trigger INTEGER REFERENCES quiet_events(seq),
        UNIQUE(owner,nonce), UNIQUE(owner,source,ref,due))""",
    "CREATE INDEX IF NOT EXISTS quiet_due ON quiet_jobs(wake) WHERE wake IS NOT NULL",
    """CREATE UNIQUE INDEX IF NOT EXISTS quiet_live ON quiet_jobs(owner,source,ref)
       WHERE wake IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS quiet_checks(
        id TEXT REFERENCES quiet_jobs(id), generation INTEGER, at REAL NOT NULL,
        trigger INTEGER REFERENCES quiet_events(seq), revision TEXT NOT NULL,
        decision TEXT NOT NULL, PRIMARY KEY(id,generation))""",
)


def _hash(value):
    if type(value) is not str or not DIGEST.fullmatch(value):
        fail(400)
    return value


def _when(day, clock, zone):
    if zone != "UTC+08:00" or type(day) is not str or type(clock) is not str:
        fail(400)
    try:
        value = datetime.strptime(day + " " + clock, "%Y-%m-%d %H:%M")
        if value.strftime("%Y-%m-%d %H:%M") != day + " " + clock:
            fail(400)
        return int(value.replace(tzinfo=ZONE).timestamp())
    except (OverflowError, ValueError):
        fail(400)


class QuietHost:
    """Opt-in, one owner per Office. All providers are trusted local snapshots.

    evidence(actor, project, ref) must reauthorize both scope and source on
    every call. None means withdrawn. OSError means the source is unavailable.
    Optional review only proposes an internal action and never gates a deadline.
    """

    def __init__(self, spaces, directory, *, bot, evidence=None, review=None):
        self.app = spaces.app
        self.spaces = spaces
        self.directory = directory
        self.sink = _Sink(ident(directory.tenant), ident(bot))
        self.evidence = evidence
        self.review = review
        self.frames = []
        self._hub = None
        self._admitting = set()
        self._busy = threading.Lock()
        self._foreground = self._interrupt = 0
        self._observer = None
        self._unavailable = set()
        self._pause = threading.Event()
        self._offline = {"erp", "model", "chat"}
        self._fault = None
        self._recovery = self._heartbeat = None

    def open(self):
        """Explicitly recover the simulator. Never enable a channel on restart."""
        began = time.monotonic()
        a = self.app
        with a.cv:
            if self._hub or getattr(a, "_quiet_owner", None) is not None:
                fail(409)
            if a.stopping or a._session_check.get() is not None or not getattr(a, "_presence", None):
                fail(403)
            try:
                self._restore()
                hub = _Due(a, self.directory, self.sink)
                hub.pending = self._pending
                for actor in a._presence.actors:
                    try:
                        hub._recipient(actor)
                    except Rejected:
                        continue
                    except OSError:
                        self._unavailable.add(actor)
                self._hub = hub
                a._quiet_owner = self
                self._heartbeat = a.now()
                self._recovery = time.monotonic() - began
            except (sqlite3.Error, Rejected, OSError, ValueError):
                self._fault = "recovery"
                fail(503, "Follow-up ledger unavailable. Operator review required.")

    def _restore(self):
        a = self.app
        with a.tx():
            names = {r[0] for r in a.db.execute("SELECT name FROM sqlite_master")}
            if "quiet_checkpoint" in names:
                required = {"quiet_jobs", "quiet_checks", "quiet_events",
                            "central_notices", "central_reasons", "central_results"}
                if not required.issubset(names):
                    fail(503)
                checkpoint = a.one("SELECT * FROM quiet_checkpoint")
                if (not checkpoint or checkpoint["version"] != 1
                        or checkpoint["observed"] > a.now()
                        or checkpoint["cursor"] != a.one(
                            "SELECT coalesce(max(seq),0) FROM quiet_events")[0]):
                    fail(503)
                if a.one(
                    """SELECT 1 FROM quiet_jobs j WHERE j.state='intent' AND NOT EXISTS
                       (SELECT 1 FROM central_reasons i JOIN central_notices USING(ticket)
                        WHERE i.matter=j.id)"""
                ):
                    fail(503)
                # A crash can leave an intent with no ACK. Seal any such job
                # before letting *any* new worker take a lease.
                self._seal()
                a.db.execute(
                    """UPDATE quiet_jobs SET generation=generation+1,state='waiting',wake=?
                       WHERE wake IS NOT NULL""", (a.now(),)
                )
            else:
                if any(name.startswith("quiet_") for name in names):
                    fail(503)
                for statement in (*_NOTICE_DDL, *_DDL):
                    a.db.execute(statement)
                a.db.execute("INSERT INTO quiet_checkpoint VALUES(1,1,0,NULL,?)", (a.now(),))

    def _require(self):
        if self._fault or getattr(self.app, "_quiet_owner", None) is not self:
            fail(503)
        self._hub._host()
        if self.app.now() < self._heartbeat:
            self._fault = "clock"
            fail(503)

    def close(self):
        with self.app.cv:
            if getattr(self.app, "_quiet_owner", None) is self:
                self._pause.set()
                self._hub.close()
                self.app._quiet_owner = None

    @contextmanager
    def foreground(self):
        """Hold no database lock while an employee works."""
        with self.app.cv:
            self._require()
            self._foreground += 1
            self._interrupt += 1
            self._pause.set()
        try:
            yield
        finally:
            with self.app.cv:
                self._foreground -= 1
                if not self._foreground and self.app._quiet_owner is self:
                    self._pause.clear()
                    self.app.cv.notify_all()

    def _address(self, session):
        self._require()
        actor = self.spaces.require(session)
        address = self._hub._recipient(actor)
        if actor in self._unavailable:
            self._hub.routes[actor] = address.route
            self._unavailable.discard(actor)
        if address.route != self._hub.routes.get(actor):
            fail(403)
        self.app._valid_until(session.expires)
        return address

    def _read(self, address, source, ref):
        _hash(ref)
        if source == "office":
            # This projection includes only published, current joint work.
            reason = next((item for item in current(self.app, address.actor, address.project)
                           if item.matter == ref), None)
            return Evidence(reason.phase, int(reason.until), "open") if reason else None
        if source != "evidence" or self.evidence is None:
            fail(400)
        if "erp" in self._offline:
            raise OSError
        reading = self.evidence(address.actor, address.project, ref)
        if reading is not None and (
            type(reading) is not Evidence or reading.state not in ("open", "done", "review")
            or type(reading.until) is not int or type(reading.revision) is not str
            or not DIGEST.fullmatch(reading.revision)
        ):
            fail(409)
        return reading

    def preview(self, session, *, source, ref=None, day=None, clock=None, zone=None):
        """Structured clarification only. No inferred time, target or sender."""
        with self.app.cv:
            address = self._address(session)
            for field, value in (("subject", ref), ("day", day), ("time", clock), ("zone", zone)):
                if not value:
                    return {"ask": field}
            due = _when(day, clock, zone)
            now = self.app.now()
            if not now < due <= now + MAX_DAYS * DAY:
                fail(400)
            basis = self._read(address, source, ref)
            if not basis or basis.state != "open":
                fail(409)
            # A deadline does not grant an open-ended license to catch up.
            until = min(due + WINDOW, address.expires, basis.until)
            if until <= due:
                fail(409)
            pin = digest(["quiet.v1", address.route, source, ref, due, until, basis.revision])
            return Plan(source, ref, day, clock, zone, due, until, basis.revision, pin)

    def register(self, session, nonce, plan):
        """Host calls only after native confirmation. Return only after commit."""
        if type(plan) is not Plan:
            fail(400)
        a = self.app
        fresh = False

        def check():
            self._address(session)
            if fresh and self.preview(session, source=plan.source, ref=plan.ref, day=plan.day,
                                      clock=plan.clock, zone=plan.zone) != plan:
                fail(409)

        with a.tx(check_source=check):
            address = self._address(session)
            own = address.recipient
            marker = digest(["quiet.registration", own, ident(nonce)])
            fingerprint = digest(vars(plan))
            previous = a.one("SELECT id,pin,route FROM quiet_jobs WHERE owner=? AND nonce=?",
                             (own, marker))
            if previous:
                if previous["pin"] != fingerprint or previous["route"] != address.route:
                    fail(409)
                return previous["id"]
            if self.preview(session, source=plan.source, ref=plan.ref, day=plan.day,
                            clock=plan.clock, zone=plan.zone) != plan:
                fail(409)
            if a.one("SELECT count(*) FROM quiet_jobs WHERE owner=? AND wake IS NOT NULL",
                     (own,))[0] >= MAX_RUNNING:
                fail(429)
            if a.one(
                """SELECT 1 FROM quiet_jobs j JOIN central_reasons i ON i.matter=j.id
                   LEFT JOIN central_results r USING(ticket)
                   WHERE j.owner=? AND j.source=? AND j.ref=?
                   AND (r.result IS NULL OR r.result='unknown') LIMIT 1""",
                (own, plan.source, plan.ref)
            ):
                fail(409, "Unsettled reminder. Inspect the original receipt.")
            fresh = True
            job = key()
            a._valid_until(plan.due)
            try:
                a.db.execute(
                    """INSERT INTO quiet_jobs VALUES(?,?,?,?,?,?,?,?,?,?,0,'waiting',?,2,0,NULL)""",
                    (job, own, address.route, plan.source, plan.ref, plan.revision, plan.due,
                     plan.until, marker, fingerprint, min(plan.due, start(a.now()) + DAY))
                )
            except sqlite3.IntegrityError:
                fail(409, "Already registered")
        return job

    def view(self, session):
        with self.app.cv:
            address = self._address(session)
            rows = self.app.db.execute(
                """SELECT j.*, i.ticket, s.result FROM quiet_jobs j
                   LEFT JOIN central_reasons i ON j.id=i.matter
                   LEFT JOIN central_results s USING(ticket)
                   WHERE j.owner=? AND j.route=? ORDER BY j.due,j.id""",
                (address.recipient, address.route)
            )
            result = []
            for row in rows:
                # Do not expose any dependency, body, address or dispatch ID.
                state = row["state"]
                if row["ticket"]:
                    state = row["result"] or "unknown"
                elif row["wake"] is not None and self.app.now() >= row["expires"]:
                    state = "expired"
                result.append(dict(id=row["id"], due=row["due"], state=state))
            self._address(session)
            return result

    def cancel(self, session, job):
        with self.app.tx(check_source=lambda: self._address(session)):
            address = self._address(session)
            self._seal()
            row = self.app.one("SELECT * FROM quiet_jobs WHERE id=? AND owner=? AND route=?",
                               (ident(job), address.recipient, address.route))
            if not row or row["wake"] is None:
                fail(409)
            self._finish(row, "cancelled", None)

    def _seal(self):
        self.app.db.execute(
            """UPDATE quiet_jobs SET state='intent',wake=NULL, generation=generation+1
               WHERE wake IS NOT NULL AND EXISTS (
                   SELECT 1 FROM central_reasons i WHERE i.matter=quiet_jobs.id)"""
        )

    def changed(self, *, source, event, ref=None):
        """Source notifications only invalidate. They never carry a decision."""
        if source not in ("evidence", "office", "authority"):
            fail(400)
        if ref is not None:
            _hash(ref)
        marker = digest(["quiet.event", source, ident(event)])
        a = self.app
        with a.tx():
            self._require()
            old = a.one("SELECT seq,ref FROM quiet_events WHERE source=? AND event=?",
                        (source, marker))
            if old:
                if old["ref"] != ref:
                    fail(409)
                return old["seq"]
            cursor = a.db.execute("INSERT INTO quiet_events(source,event,ref) VALUES(?,?,?)",
                                  (source, marker, ref)).lastrowid
            a.db.execute("UPDATE quiet_checkpoint SET cursor=?,observed=?", (cursor, a.now()))
            self._seal()
            a.db.execute(
                """UPDATE quiet_jobs SET wake=?, generation=generation+1, state='waiting',
                   failures=0, trigger=? WHERE wake IS NOT NULL
                   AND (?='authority' OR source=?) AND (? IS NULL OR ref=?)""",
                (a.now(), cursor, source, source, ref, ref)
            )
            return cursor

    def connection(self, channel, online):
        """Only explicit local host signals. No login or external connection."""
        if channel not in ("chat", "model", "erp") or type(online) is not bool:
            fail(400)
        with self.app.cv:
            self._require()
            if (channel in self._offline) == online:
                if online:
                    self._offline.remove(channel)
                else:
                    self._offline.add(channel)
                self.changed(source="evidence" if channel == "erp" else "authority",
                             event=key())

    def _owner(self, row):
        # An unavailable local directory at recovery is not a withdrawal.
        # Only the *same* prior route may continue an old registration.
        unavailable = False
        for actor in tuple(self._unavailable):
            try:
                address = self._hub._recipient(actor)
            except OSError:
                unavailable = True
                continue
            except Rejected:
                self._unavailable.discard(actor)
                continue
            self._unavailable.discard(actor)
            self._hub.routes[actor] = address.route
        for actor, route in self._hub.routes.items():
            if row["route"] == route:
                address = self._hub._recipient(actor)
                if address.route == route and address.recipient == row["owner"]:
                    return address
        if unavailable:
            raise OSError
        fail(403)

    def _take(self):
        """Lease just one read. A timeout can retry reads, never handoffs."""
        a = self.app
        with a.cv:
            self._require()
            now = a.now()
            oldest = a.one("SELECT * FROM quiet_jobs WHERE wake<=? ORDER BY wake,due,id LIMIT 1",
                           (now,))
            if not oldest:
                return None
            with a.tx():
                until = min(now + 10, oldest["expires"])
                if now < oldest["due"]:
                    until = min(until, oldest["due"])
                a.db.execute(
                    """UPDATE quiet_jobs SET generation=generation+1,state='checking',wake=?
                       WHERE id=?""", (until, oldest["id"])
                )
            return a.one("SELECT * FROM quiet_jobs WHERE id=?", (oldest["id"],))

    def _finish(self, row, state, wake, *, revision=None, failures=0):
        a = self.app
        revision = revision or row["revision"]
        generation = row["generation"] + 1
        count = a.db.execute(
            """UPDATE quiet_jobs SET state=?,wake=?,generation=?,revision=?,failures=?
               WHERE id=? AND generation=? AND wake IS NOT NULL""",
            (state, wake, generation, revision, failures, row["id"], row["generation"])
        ).rowcount
        if not count:
            return
        a.db.execute("INSERT INTO quiet_checks VALUES(?,?,?,?,?,?)",
                     (row["id"], generation, a.now(), row["trigger"], revision, state))
        if state not in ("offline", "cancelled"):
            a.db.execute("UPDATE quiet_checkpoint SET checked=?,observed=?", (a.now(), a.now()))

    def _observe(self, row):
        """Only bounded, authorized local projections under the Office lock."""
        now = self.app.now()
        if now >= row["expires"]:
            return "expired", None
        try:
            address = self._owner(row)
            basis = self._read(address, row["source"], row["ref"])
        except Rejected as error:
            return ("revoked" if error.status in (401, 403, 404) else "offline"), None
        except OSError:
            return "offline", None
        if basis is None:
            return "revoked", None
        if now >= basis.until:
            return "expired", None
        return basis.state, basis

    def _check(self, row):
        candidate = None
        if self.review and not self._pause.is_set():
            candidate = self._review_candidate(row)
        decision = None
        if candidate and not self._pause.is_set():
            try:
                decision = self.review(candidate, self._pause.is_set)
            except (OSError, TimeoutError, ValueError):
                decision = None
        self._settle_check(row, candidate, decision)

    def _review_candidate(self, row):
        a = self.app
        with a.tx():
            self._require()
            state, basis = self._observe(row)
            if (state == "review" and a.now() < row["due"] and self.review
                    and "model" not in self._offline and not self._foreground
                    and row["budget"] > 0 and row["revision"] != basis.revision):
                # Spend before releasing the lock. Crashing cannot renew a budget.
                if a.db.execute(
                    """UPDATE quiet_jobs SET budget=budget-1 WHERE id=? AND generation=?
                       AND state='checking' AND budget>0""", (row["id"], row["generation"])
                ).rowcount:
                    return basis.revision

    def _settle_check(self, row, candidate, decision):
        a = self.app
        with a.tx():
            self._require()
            if not a.one("SELECT 1 FROM quiet_jobs WHERE id=? AND generation=?",
                         (row["id"], row["generation"])):
                return
            if row["wake"] <= a.now() < row["expires"]:
                # Force a fresh claim after a lease or due-time boundary.
                return
            state, basis = self._observe(row)
            now = a.now()
            if state in ("done", "expired", "revoked"):
                return self._finish(row, state, None)
            horizon = row["expires"]
            wake = min(horizon, start(now) + DAY)
            if now < row["due"]:
                wake = min(wake, row["due"])
            if state == "offline":
                failures = row["failures"] + 1
                if failures <= 2:
                    wake = min(wake, now + 10 * failures)
                return self._finish(row, state, wake, failures=failures)
            wake = min(wake, basis.until)
            if state == "review":
                if (candidate == basis.revision and decision == "prepare"
                        and now < row["wake"] and not self._pause.is_set()):
                    state = "prepared"
                # Even an invented "send" cannot turn ambiguity into a message.
            elif now < row["due"]:
                state = "waiting"
            elif "chat" in self._offline:
                state = "offline"
            else:
                state = "ready"
            self._finish(row, state, wake, revision=basis.revision)

    def _pending(self, address):
        """Rebuild the exact phase under current authority at admission too."""
        self._require()
        if "chat" in self._offline:
            return ()
        a = self.app
        reasons = []
        for row in a.db.execute(
            """SELECT * FROM quiet_jobs WHERE owner=? AND route=?
               AND state IN ('ready','intent') AND expires>?""",
            (address.recipient, address.route, a.now())
        ):
            if (not row["due"] <= a.now() < row["expires"]
                    or (row["state"] == "intent" and row["id"] not in self._admitting)):
                continue
            state, basis = self._observe(row)
            if state == "open" and basis.revision == row["revision"]:
                phase = digest([row["id"], basis.revision, row["due"]])
                reasons.append(Reason(row["id"], phase, "due", min(basis.until, row["expires"])))
        return tuple(reasons)

    def _admit(self, attempt):
        a = self.app
        ticket = attempt.ticket
        request = f"aibot_send_msg_{int(a.now() * 1000):013d}_{ticket[:8]}"
        frame = dict(cmd="aibot_send_msg", headers=dict(req_id=request), body=dict(
            chatid=attempt.address.user, msgtype="markdown", markdown=dict(content=REMINDER)))
        reply = None
        attempt.begin()
        try:
            self._admitting = {r.matter for r in attempt.reasons}
            attempt.admit(frame, lambda _: self.frames.append((ticket, REMINDER)))
            a.fault("quiet.admitted")
            reply = dict(headers=dict(req_id=request), errcode=0)
        except (Rejected, OSError):
            pass
        finally:
            self._admitting = set()
        with a.tx(settlement=True):
            receipt = attempt.record(reply)
        a.fault("quiet.recorded")
        return receipt

    def _dispatch(self, actor):
        a = self.app
        with a.cv:
            self._require()
            self._hub.next_check = math.inf
            try:
                attempt = self._hub._claim(actor)
            except (Rejected, OSError):
                return None
            if attempt:
                with a.tx():
                    self._seal()
                a.fault("quiet.intent")
                return self._admit(attempt)
            if math.isfinite(self._hub.next_check):
                with a.tx():
                    a.db.execute(
                        """UPDATE quiet_jobs SET state='cooling', wake=min(wake,?)
                           WHERE state='ready' AND route=?""",
                        (self._hub.next_check, self._hub.routes[actor])
                    )
            return None

    def step(self, limit=16):
        """Consume one bounded pass. Caller waits for a signal or next deadline."""
        if type(limit) is not int or not 1 <= limit <= 64:
            fail(400)
        if not self._busy.acquire(blocking=False):
            return ()
        a = self.app
        try:
            with a.cv:
                self._require()
                now = a.now()
                self._heartbeat = now
                if now < a.one("SELECT observed FROM quiet_checkpoint")[0]:
                    self._fault = "clock"
                    fail(503)
            for _ in range(limit):
                row = self._take()
                if not row:
                    break
                self._check(row)
            with a.cv:
                if a.one("SELECT 1 FROM quiet_jobs WHERE wake<=?", (a.now(),)):
                    return ()
                ready = {r[0] for r in a.db.execute(
                    "SELECT DISTINCT route FROM quiet_jobs WHERE state='ready'")}
            results = []
            for actor, route in tuple(self._hub.routes.items()):
                if route in ready:
                    receipt = self._dispatch(actor)
                    if receipt:
                        results.append(receipt)
            return tuple(results)
        except sqlite3.Error:
            self._fault = "ledger"
            fail(503, "Operator review required")
        finally:
            self._busy.release()

    def lookup(self, ticket):
        """Host-only original ticket. Absence is never a negative receipt."""
        with self.app.cv:
            self._require()
            return self._hub.status(ticket)

    def unsettled(self):
        """Only the host may enumerate the original tickets after a restart."""
        with self.app.cv:
            self._require()
            return self._hub.unsettled()

    def health(self):
        a = self.app
        with a.cv:
            if self._fault:
                return dict(degraded=self._fault, maintenance=True)
            self._require()
            row = a.one("SELECT * FROM quiet_checkpoint")
            next_at, backlog = a.one(
                "SELECT min(wake), count(CASE WHEN wake<=? THEN 1 END) FROM quiet_jobs",
                (a.now(),)
            )
            return dict(heartbeat=self._heartbeat, checked=row["checked"],
                        cursor=row["cursor"], next_at=next_at, backlog=backlog,
                        oldest=max(0, a.now()-next_at) if next_at is not None else None,
                        offline=sorted(self._offline), foreground=self._foreground,
                        unsettled=len(self._hub.unsettled()), recovery=self._recovery)
