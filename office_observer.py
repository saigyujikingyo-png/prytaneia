"""Explicitly enabled synthetic observation, sharing the Office writer.

Only a pre-authorized, persistent scope can wake the model. A verified finding
is a private question. Neither the model nor this observer has a send method.
"""
import threading
import time

from central import Rejected, encode
from office_files import fail, key
from office_inquiry import investigate
from office_quiet import _hash
from office_resume import DAY, start


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS focus(
       owner TEXT NOT NULL, route TEXT NOT NULL, ref TEXT NOT NULL,
       deadline INTEGER NOT NULL, generation INTEGER NOT NULL, seen INTEGER NOT NULL,
       wake REAL, decision TEXT NOT NULL, revision TEXT, case_id TEXT,
       version INTEGER NOT NULL, question TEXT, probe TEXT, gap TEXT, refs TEXT,
       valid_until INTEGER, resolved INTEGER DEFAULT 0,
       reviewed INTEGER NOT NULL, retry INTEGER NOT NULL, PRIMARY KEY(route,ref))""",
    """CREATE TABLE IF NOT EXISTS focus_log(
       route TEXT, ref TEXT, generation INTEGER, seen INTEGER, revision TEXT,
       at REAL, decision TEXT, case_id TEXT, version INTEGER, steps TEXT, refs TEXT,
       PRIMARY KEY(route,ref,generation))""",
    """CREATE TABLE IF NOT EXISTS focus_budget(
       day INTEGER, route TEXT, used INTEGER, PRIMARY KEY(day,route))""",
)

# Rehearsal limits. Model calls, not successful answers, consume the allowance.
DAILY = 20
LEASE = 120
CONTINUE = {"open", "reopened", "resolved", "covered", "silent"}


class Observer:
    def __init__(self, host, complete):
        self.host, self.app = host, host.app
        self.complete = complete
        self.running = threading.Lock()
        with self.app.cv:
            host._require()
            if host._observer is not None:
                fail(409)
            with self.app.tx():
                for statement in SCHEMA:
                    self.app.db.execute(statement)
                self.app.db.execute(
                    "UPDATE focus SET wake=?,generation=generation+1 WHERE wake IS NOT NULL",
                    (self.app.now(),)
                )
            host._observer = self

    def disable(self):
        with self.app.cv:
            if self.host._observer is self:
                self.host._observer = None
                self.app.cv.notify_all()

    def _require(self):
        self.host._require()
        if self.host._observer is not self:
            fail(503)

    def _source(self, address, ref):
        if "erp" in self.host._offline:
            raise OSError
        request = self.host.evidence.inquiry(address.actor, address.project, ref)
        if request is None or not request.valid():
            fail(403)
        return request

    def watch(self, actor, ref):
        """Host-only enrollment of an opaque authorized evidence scope."""
        _hash(ref)
        a = self.app
        with a.tx():
            self._require()
            address = self.host._hub._recipient(actor)
            if address.route != self.host._hub.routes.get(actor):
                fail(403)
            if a.one(
                """SELECT count(*) FROM focus WHERE route=? AND ref<>? AND wake IS NOT NULL""",
                (address.route, ref)
            )[0] >= 12:
                fail(429)
            scene = self._source(address, ref).scene()
            until = min(address.expires, scene["until"])
            if until <= a.now():
                fail(409)
            a._valid_until(until)
            a.db.execute(
                """INSERT INTO focus(owner,route,ref,deadline,generation,seen,wake,
                   decision,version,reviewed,retry) VALUES(?,?,?,?,0,0,?,'waiting',0,0,0)
                   ON CONFLICT(route,ref) DO NOTHING""",
                (address.recipient, address.route, ref, until, a.now())
            )

    def wake(self):
        """Deadline work always precedes the optional discovery pass."""
        self.host.step()
        if not self.host.health()["backlog"]:
            return self.step()

    def wait_once(self, seconds):
        """Bounded event-driven host pass. No thread is installed or started."""
        if type(seconds) not in (int, float) or not 0 <= seconds <= 30:
            fail(400)
        end = time.monotonic() + seconds
        a = self.app
        with a.cv:
            while (not a.stopping and self.host._observer is self
                   and self.host is getattr(a, "_quiet_owner", None)):
                left = end - time.monotonic()
                due = self.host.health()["next_at"]
                optional = self.next_at() if not self.host._foreground else None
                if any(t is not None and t <= a.now() for t in (due, optional)):
                    break
                if left <= 0:
                    return
                a.cv.wait(min([left] + [t-a.now() for t in (due, optional) if t is not None]))
            else:
                return
        return self.wake()

    def published(self, ref, event):
        """Publication handler. No question, login, or model-supplied scope."""
        self._require()
        self.host.changed(source="evidence", event=event, ref=ref)
        return self.wake()

    def _head(self, ref):
        return self.app.one(
            """SELECT coalesce(max(seq),0) FROM quiet_events
               WHERE source IN ('authority','evidence') AND (ref IS NULL OR ref=?)""",
            (ref,)
        )[0]

    def _pending(self):
        for row in self.app.db.execute(
            "SELECT * FROM focus WHERE wake IS NOT NULL ORDER BY wake,route,ref"
        ):
            if row["wake"] <= self.app.now() or row["seen"] < self._head(row["ref"]):
                return row

    def next_at(self):
        with self.app.cv:
            self._require()
            if self._pending():
                return self.app.now()
            return self.app.one("SELECT min(wake) FROM focus")[0]

    def _where(self, task):
        return task["route"], task["ref"], task["generation"]

    def _claim(self):
        a = self.app
        with a.cv:
            self._require()
            if self.host._foreground:
                return None
            row = self._pending()
            if not row:
                return None
            lease = min(row["deadline"], a.now() + LEASE)
            with a.tx():
                a.db.execute(
                    """UPDATE focus SET wake=?,seen=?,generation=generation+1
                       WHERE route=? AND ref=? AND generation=?""",
                    (lease, self._head(row["ref"]), *self._where(row))
                )
            return a.one("SELECT * FROM focus WHERE route=? AND ref=?", self._where(row)[:2])

    def _finish(self, row, result, *, scene=None, outcome=None):
        a = self.app
        now = a.now()
        current = scene and scene["revision"]
        unchanged = result == "unchanged"
        resolved = row["resolved"]
        valid_until = row["valid_until"] if unchanged else None
        if unchanged:
            result = row["decision"]
        case, version = row["case_id"], row["version"]
        wake = min(row["deadline"], start(now) + DAY)
        reviewed, retry = row["reviewed"], 0
        held = result in ("expired", "revoked")
        if held:
            wake = None
        elif result in ("stale", "offline", "invalid", "denied"):
            retry = row["retry"] + 1
            if retry <= 2:
                wake = min(wake, now + 60 * retry)
        elif result in ("defer", "review"):
            if row["revision"] != current:
                reviewed = int(now + 3600)
            elif 0 < reviewed <= now:
                reviewed = -1
            if reviewed > 0:
                wake = min(wake, reviewed)
        elif result == "done":
            result = "resolved" if case else "covered"
            resolved = int(bool(case))
        elif result == "open":
            if case and resolved:
                result = "reopened"
            resolved = 0
            case = case or key()
        repeat = (row["revision"] == current and result == row["decision"])
        if case and not repeat and result in ("open", "reopened", "resolved"):
            version += 1
        if scene:
            wake = min(wake, scene["until"]) if wake is not None else None
        if outcome and outcome.until and wake is not None:
            valid_until = outcome.until
        if valid_until and wake is not None:
            wake = min(wake, valid_until)
        steps = encode(outcome.steps) if outcome else "[]"
        question = probe = gap = refs = None
        if outcome and result in ("open", "reopened", "review", "defer", "resolved"):
            question, probe = outcome.question, outcome.test
            gap, refs = outcome.gap, encode(outcome.sources)
        elif repeat and not held:
            question, probe, gap, refs = (row[k] for k in ("question", "probe", "gap", "refs"))
        updated = a.db.execute(
            """UPDATE focus SET decision=?,wake=?,revision=?,case_id=?,version=?,
               question=?,probe=?,gap=?,refs=?,reviewed=?,retry=?,valid_until=?,resolved=?
               WHERE route=? AND ref=? AND generation=?""",
            (result, wake, current, case, version, question, probe, gap, refs, reviewed,
             retry, valid_until, resolved, *self._where(row))
        )
        if updated.rowcount:
            a.db.execute("INSERT INTO focus_log VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (*self._where(row), row["seen"], current, now, result, case, version,
                          steps, refs))
        return result

    def step(self):
        """At most one investigation. The caller never blocks a second caller."""
        if not self.running.acquire(blocking=False):
            return
        try:
            task = self._claim()
            if task:
                return self._run(task)
        finally:
            self.running.release()

    def _run(self, row):
        a, host = self.app, self.host
        stop_at = time.monotonic() + LEASE
        pause = host._interrupt
        with a.tx():
            self._require()
            if a.now() >= row["deadline"]:
                return self._finish(row, "expired")
            try:
                address = host._owner(row)
                inquiry = self._source(address, row["ref"])
                scene = inquiry.scene()
            except (Rejected, PermissionError):
                return self._finish(row, "revoked")
            except OSError:
                return self._finish(row, "offline")
            same = (row["revision"] == scene["revision"]
                    and (not row["valid_until"] or a.now() < row["valid_until"]))
            if same and (row["decision"] in CONTINUE or
                         (row["decision"] in ("review", "defer")
                          and (row["reviewed"] < 0 or row["reviewed"] > a.now()))):
                return self._finish(row, "unchanged", scene=scene)
            if "model" in host._offline:
                return self._finish(row, "offline")

        def live():
            with a.cv:
                return (
                    not a.stopping and host._observer is self and host is a._quiet_owner
                    and pause == host._interrupt and not host._foreground
                    and not ({"erp", "model"} & host._offline)
                    and a.now() < row["wake"] and time.monotonic() < stop_at
                    and self._head(row["ref"]) == row["seen"]
                    and self._valid_owner(row)
                )

        def call(messages, schema, check):
            with a.tx():
                if not check():
                    raise PermissionError
                day = start(a.now())
                consumed = a.db.execute(
                    """INSERT INTO focus_budget VALUES(?,?,1)
                       ON CONFLICT(day,route) DO UPDATE SET used=used+1 WHERE used<?""",
                    (day, row["route"], DAILY)
                )
                if consumed.rowcount != 1:
                    raise _Exhausted
            return self.complete(messages, schema, check)

        try:
            result = investigate(inquiry, call, live)
        except _Exhausted:
            with a.tx():
                self._require()
                return self._finish(row, "budget")
        # A provider invalidation after the last model result is still a fence
        # at the Office writer's commit point.
        saving = False

        def final_check():
            if saving and (not live() or not inquiry.valid()):
                fail(409)

        with a.tx(check_source=final_check):
            self._require()
            if not live():
                return self._finish(row, "stale")
            try:
                current = inquiry.valid() and inquiry.scene()["revision"] == scene["revision"]
            except (OSError, Rejected):
                current = False
            if not current or result.revision != scene["revision"]:
                return self._finish(row, "stale")
            saving = True
            a._valid_until(min(row["deadline"], result.until or scene["until"]))
            return self._finish(row, result.outcome, scene=scene, outcome=result)

    def _valid_owner(self, row):
        try:
            self.host._owner(row)
            return True
        except (Rejected, OSError):
            return False

    def private(self, session):
        """Re-read current authority before returning even a private finding."""
        a = self.app
        with a.cv:
            self._require()
            owner = self.host._address(session)
            rows = a.db.execute(
                "SELECT * FROM focus WHERE route=? AND owner=? AND wake IS NOT NULL",
                (owner.route, owner.recipient)
            )
            answers = []
            for row in rows:
                if (row["deadline"] <= a.now() or not row["case_id"]
                        or (row["valid_until"] and row["valid_until"] <= a.now())):
                    continue
                try:
                    scene = self._source(owner, row["ref"]).scene()
                except (Rejected, OSError):
                    continue
                if (row["revision"] == scene["revision"]
                        and a.now() < min(row["valid_until"] or scene["until"], scene["until"])):
                    answers.append({field: row[field] for field in
                                    ("case_id", "version", "decision", "wake",
                                     "question", "probe", "gap")})
            self.host._address(session)
            return answers


class _Exhausted(Exception):
    pass
