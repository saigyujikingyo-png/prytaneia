"""Recover owner withdrawals on the existing local ledger, without a second writer.

The issuer owns one ordered stream for this audience and client. A page is
committed with its effects. An incomplete snapshot is always finished against
the prior announced head, even on a new process. A fresh tail read follows.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time

from central import Rejected, encode, ident, integer
from office_files import fail, key, sha
from office_staff import OPERATOR
from office_wedrive import digest

PAGE = 16
MAX_PAGES = 64
CHECK_EVERY = 3
MAX_SILENCE = 10


def _now():
    # Count suspend time on the Linux host, independently of the wall clock.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _require(ok):
    if not ok:
        fail(503, "Unconfirmed revocation stream")


@dataclass(frozen=True)
class Cursor:
    binding: str
    position: int
    digest: str
    goal: int
    goal_digest: str

    @classmethod
    def read(cls, app):
        row = app.one("SELECT * FROM revocation_cursor WHERE singleton=1")
        if row is None:
            return None
        result = cls(*tuple(row)[1:])
        _require(integer(result.position) <= integer(result.goal))
        digest(result.binding)
        digest(result.digest)
        digest(result.goal_digest)
        if result.position == 0:
            _require(result.digest == result.binding)
        if result.position == result.goal:
            _require(result.digest == result.goal_digest)
        return result

    def request(self):
        return dict(
            binding=self.binding,
            after=self.position,
            previous=self.digest,
            until=self.goal if self.goal > self.position else 0,
            limit=PAGE,
            challenge=key(),
        )

    def advance(self, request, data, issuer):
        """Derive local actions only after checking the complete page."""
        _require(
            set(data)
            == set(request) | {"head", "head_sha256", "entries", "page_sha256"}
        )
        for name, value in request.items():
            _require(type(data[name]) is type(value) and data[name] == value)
        goal = integer(data["head"], self.goal)
        end = digest(data["head_sha256"])
        if request["until"]:
            _require((goal, end) == (self.goal, self.goal_digest))
        rows = data["entries"]
        _require(type(rows) is list and len(rows) == min(PAGE, goal - self.position))
        chain = self.digest
        actions = []
        for seq, row in enumerate(rows, self.position + 1):
            _require(type(row) is dict and set(row) == {"sequence", "notice"})
            _require(integer(row["sequence"], 1) == seq)
            notice = row["notice"]
            _require(type(notice) is dict and len(notice) == 1)
            name, value = next(iter(notice.items()))
            if name == "jti":
                value = issuer.reference(issuer.issuer, value)
            else:
                _require(name in ("drive_feed", "inventory_scope"))
                ident(value)
            actions.append((name, value))
            chain = sha(encode([chain, seq, notice]).encode())
        _require(chain == data["page_sha256"])
        position = self.position + len(rows)
        if position == goal:
            _require(chain == end)
        return Cursor(self.binding, position, chain, goal, end), actions


@contextmanager
def _owner_tx(app):
    """A change from the owner must survive withdrawal of the triggering user."""
    previous = app._session_check.set(None)
    try:
        with app.tx():
            yield
    finally:
        app._session_check.reset(previous)


def ensure_mode(app, workspaces):
    """A previously subscribed store cannot open a legacy listener."""
    with app.cv:
        state = Cursor.read(app)
        if state is not None and (
            workspaces is None
            or not workspaces.sync
            or workspaces.sync.binding != state.binding
        ):
            raise ValueError("Current revocation stream required")


def sync_offline(app, config):
    """Run one bounded drain with the listener closed and no employee work."""
    from office_identity import Issuer, Workspaces

    owner = Issuer.load(config)
    if not owner.revocation_stream:
        raise ValueError("Missing stream")
    sync = Workspaces(app, owner).sync
    complete = sync._update(_now())
    cursor = Cursor.read(app)
    return dict(position=cursor.position, goal=cursor.goal, complete=complete)


class Subscription:
    def __init__(self, spaces):
        self.spaces = spaces
        self.owner = owner = spaces.issuer
        self.app = spaces.app
        self.binding = sha(
            encode(
                [
                    "prytaneia.revocations.v1",
                    owner.issuer,
                    owner.audience,
                    owner.client_id,
                    owner.application,
                    owner.revocation_stream,
                ]
            ).encode()
        )
        self._lock = threading.Lock()
        self._as_of = None
        self._failed_at = -1

    def _apply(self, before, after, actions):
        """Commit durable withdrawal and position under the same writer lock.

        The grant maps never survive a process. Finish in-memory invalidations
        before unlocking so readers cannot observe an intermediate state.
        """
        a = self.app
        spaces = self.spaces
        sessions, feeds, scopes = set(), set(), set()
        with a.cv:
            _require(not spaces._fenced and Cursor.read(a) == before)
            if before is not None and not actions:
                return
            with _owner_tx(a):
                if before is None:
                    # Pin the authority only on a verified first page. A bad
                    # first connection or typo must not strand a fresh ledger.
                    a.db.execute(
                        "INSERT INTO revocation_cursor VALUES(1,?,0,?,0,?)",
                        (self.binding, self.binding, self.binding),
                    )
                    a.event("revocation-stream", self.binding, OPERATOR)
                for name, value in actions:
                    if name == "jti":
                        sessions.add(value)
                        feeds.update(spaces._retire(value))
                    elif name == "drive_feed":
                        a.drive._close(value)
                        feeds.add(value)
                    else:
                        scopes.add(value)
                a.db.execute(
                    "UPDATE revocation_cursor SET position=?,digest=?,goal=?,goal_digest=? WHERE singleton=1",
                    (after.position, after.digest, after.goal, after.goal_digest),
                )
            a.drive.bound.difference_update(feeds)
            for ref in sessions:
                spaces._forget(ref)
            for scope in scopes:
                a.erp.revoke(scope)

    def _pause(self):
        # An old worker cannot finish after the service becomes current again.
        self._as_of = None
        self.spaces._pause()

    def _expire_snapshot(self, prior):
        if prior is not None and _now() - prior >= MAX_SILENCE:
            self._as_of = None
            # With nobody signed in, a quiet night is normal. There is
            # nothing to invalidate before the first morning admission.
            if self.spaces._live:
                self.spaces._pause()

    def require(self):
        # Called with the Office condition held, including at output chunks.
        _require(self._as_of is not None and 0 <= _now() - self._as_of < MAX_SILENCE)

    def _update(self, started):
        prior = self._as_of
        for _ in range(MAX_PAGES):
            with self.app.cv:
                _require(not self.spaces._fenced)
                before = Cursor.read(self.app)
                _require(before is None or before.binding == self.binding)
            cursor = before or Cursor(self.binding, 0, self.binding, 0, self.binding)
            query = cursor.request()
            stamp = _now()
            _require(stamp - started < MAX_SILENCE)
            reply = self.owner._post(
                "/prytaneia/withdrawals",
                {"stream": self.owner.revocation_stream, "checkpoint": encode(query)},
                lambda: None,
            )
            after, actions = cursor.advance(query, reply, self.owner)
            with self.app.cv:
                self._expire_snapshot(prior)
                complete = not query["until"] and after.position == after.goal
                if not complete:
                    # More withdrawals are already known to exist.
                    self._as_of = None
                self._apply(before, after, actions)
                if complete:
                    _require(0 <= _now() - started < MAX_SILENCE)
                    self._as_of = stamp
                    return True
        return False

    def refresh(self):
        """Every caller requires a poll started after its own identity check."""
        started = _now()
        _require(self._lock.acquire(timeout=MAX_SILENCE))
        try:
            with self.app.cv:
                # Requests already waiting when a poll failed share that failure.
                _require(not self.spaces._fenced and started > self._failed_at)
                self._expire_snapshot(self._as_of)
                if self._as_of is not None and self._as_of > started:
                    return
            try:
                _require(self._update(started))
            except (OSError, Rejected):
                with self.app.cv:
                    self._failed_at = _now()
                    self._pause()
                fail(503, "Cannot confirm current revocations")
            except BaseException:
                # An uncertain database failure needs a clean reopen.
                self.spaces.fence()
                raise
        finally:
            self._lock.release()

    @contextmanager
    def watch(self):
        """Keep long-running requests covered. No polling on an idle desk."""
        stop = threading.Event()

        def pulse():
            while not stop.is_set():
                with self.app.cv:
                    if self.spaces._fenced:
                        return
                    # Schedule from the last actual poll. A login just after
                    # wake-up must not cause a second full waiting interval.
                    self.spaces._expire()
                    delay = CHECK_EVERY
                    if self.spaces._live:
                        delay = (
                            self._as_of + CHECK_EVERY - _now()
                            if self._as_of is not None
                            else 0
                        )
                if delay > 0:
                    stop.wait(min(delay, CHECK_EVERY))
                    continue
                try:
                    self.refresh()
                except Rejected:
                    # _pause cleared the logins. Fresh login will try again.
                    continue

        self.refresh()
        worker = threading.Thread(target=pulse, name="office-withdrawals")
        worker.start()
        try:
            yield
        finally:
            self.spaces.fence()
            stop.set()
            worker.join()
