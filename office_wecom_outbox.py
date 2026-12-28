"""Private P0 central reminders. Only an in-memory transport, no SDK or network.

The single local pump owns the opaque session returned by enable(). Scanners
can run on other threads. They queue revocable *intents*, never approved frames.
Only the pump can take a frame and supply an ACK. No desk, agent or model API.
"""

from collections import deque
from dataclasses import dataclass
import secrets
import threading

from central import Rejected, ident
from office_files import fail
from office_library import digest
from office_reminders import CentralReminders, Receipt, REMINDER, WINDOW

# Synthetic transport policy. No claim about an enterprise's actual rate limit.
LIMIT_CODE = 45009
ACK_SECONDS = 6
BACKOFF = 60
CAPACITY = 4


@dataclass(frozen=True, repr=False)
class _Channel:
    tenant: str
    bot: str


def _pump():
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    return threading.current_thread(), loop


class OfflineOutbox:
    """Disabled on every start. A live authenticated *simulator* opts in once."""

    def __init__(self, app, directory, *, tenant, bot):
        self.app = app
        self._hub = CentralReminders(
            app, directory, _Channel(ident(tenant), ident(bot))
        )
        self._owner = self._pump = None
        self._queued = deque()
        self._pending = {}
        # Preserve the #34 hold even if this extension is rolled back. Older
        # code treats all non-successful handoffs as unknown, so cannot retry.
        with app.tx():
            app.db.execute(
                """CREATE TABLE IF NOT EXISTS central_dispatch(
                    ticket TEXT PRIMARY KEY REFERENCES central_notices(ticket),
                    request TEXT NOT NULL UNIQUE,
                    reserved REAL NOT NULL,
                    reason TEXT CHECK(reason IN ('limit','refused')))"""
            )

    def enable(self):
        """Explicit host control. No connector is created or started here."""
        with self.app.cv:
            self._hub._host()
            if (
                len(self._hub.routes) > 4
                or getattr(self.app, "_notice_owner", None) is not None
            ):
                fail(409)
            self._pump = _pump()
            self._owner = self.app._notice_owner = object()
            return self._owner

    def _enabled(self):
        self._hub._host()
        return self._owner is not None and self.app._notice_owner is self._owner

    def _current(self, owner):
        return self._enabled() and owner is self._owner and self._pump == _pump()

    def _paused(self):
        return self.app.one(
            """SELECT 1 FROM central_dispatch JOIN central_results USING(ticket)
               WHERE reason='limit' AND finished>? LIMIT 1""",
            (self.app.now() - BACKOFF,),
        )

    def _cooling(self, recipient):
        return self.app.one(
            """SELECT 1 FROM central_notices
               LEFT JOIN central_dispatch USING(ticket)
               LEFT JOIN central_results USING(ticket)
               WHERE recipient=? AND (result IS NULL OR result!='withheld')
                  AND coalesce(finished,reserved)>? LIMIT 1""",
            (recipient, self.app.now() - WINDOW),
        )

    def scan(self):
        """Return local tickets only. A queue slot must exist before claiming."""
        a = self.app
        with a.cv:
            if not self._enabled() or self._paused():
                return ()
            tickets = []
            busy = {h.address.actor for h in self._queued}
            busy.update(h.address.actor for h, _ in self._pending.values())
            for actor in self._hub.routes:
                if len(self._queued) + len(self._pending) >= CAPACITY:
                    break
                if actor in busy:
                    continue
                try:
                    if self._cooling(self._hub._recipient(actor).recipient):
                        continue
                    attempt = self._hub._claim(actor)
                except (Rejected, OSError):
                    continue
                if attempt:
                    attempt.begin()
                    self._queued.append(attempt)
                    tickets.append(attempt.ticket)
            return tuple(tickets)

    def _settle(self, attempt, reply=None):
        with self.app.tx(settlement=True):
            result = attempt.record(reply)
            if reply and reply["errcode"]:
                reason = "limit" if reply["errcode"] == LIMIT_CODE else "refused"
                self.app.db.execute(
                    "UPDATE central_dispatch SET reason=? WHERE ticket=?",
                    (reason, attempt.ticket),
                )
                return Receipt(attempt.ticket, "rejected")
            return result

    def _reserve(self, attempt):
        a = self.app
        request = f"aibot_send_msg_{int(a.now() * 1000):013d}_{secrets.token_hex(4)}"
        # Never recycle a request even after a failed settlement. Reserving a
        # number is not proof of handoff. Revalidate authority after the commit.
        hashed = digest(request)
        with a.tx():
            if (
                self._paused()
                or self._cooling(attempt.address.recipient)
                or a.one("SELECT 1 FROM central_dispatch WHERE request=?", (hashed,))
                or a.one("SELECT 1 FROM central_results WHERE request=?", (hashed,))
            ):
                fail(409)
            a.db.execute(
                "INSERT INTO central_dispatch VALUES(?,?,?,NULL)",
                (attempt.ticket, hashed, a.now()),
            )
        return request

    def take(self, owner):
        """Last revocable boundary is #34 admit's synchronous local append.

        This is the simulated transport itself. No user-supplied callback,
        socket or model runs in the critical section. Install correlation
        before exposing even a single frame to the receiving event loop.
        """
        a = self.app
        with a.cv:
            if not self._current(owner):
                return
            while self._queued:
                attempt = self._queued.popleft()
                try:
                    request = self._reserve(attempt)
                    frame = {
                        "cmd": "aibot_send_msg",
                        "headers": {"req_id": request},
                        "body": {
                            "chatid": attempt.address.user,
                            "msgtype": "markdown",
                            "markdown": {"content": REMINDER},
                        },
                    }
                    inbox = []
                    attempt.admit(frame, inbox.append)
                except (Rejected, OSError):
                    self._settle(attempt)
                    continue
                self._pending[request] = (attempt, a.now() + ACK_SECONDS)
                return inbox.pop()

    def ack(self, owner, frame):
        """Unrelated, malformed, repeated, late or obsolete results never win."""
        with self.app.cv:
            if not self._current(owner) or type(frame) is not dict:
                return
            headers = frame.get("headers")
            if (
                type(headers) is not dict
                or set(headers) != {"req_id"}
                or type(headers["req_id"]) is not str
                or type(frame.get("errcode")) is not int
                or set(frame) - {"headers", "errcode", "errmsg"}
            ):
                return
            request = headers["req_id"]
            current = self._pending.pop(request, None)
            if current is None:
                return
            attempt, deadline = current
            try:
                route = self._hub._recipient(attempt.address.actor)
            except (Rejected, OSError):
                route = None
            if route != attempt.address or self.app.now() >= deadline:
                return self._settle(attempt)
            # Drop the provider's free-form diagnostic entirely. If settlement
            # itself fails, never try a second commit with a different answer.
            return self._settle(
                attempt, {"headers": {"req_id": request}, "errcode": frame["errcode"]}
            )

    def expire(self, owner):
        """The local pump advances the deadline even if no other traffic arrives."""
        with self.app.cv:
            if not self._current(owner):
                return ()
            stale = [
                request
                for request, (_, until) in self._pending.items()
                if self.app.now() >= until
            ]
            return tuple(self._settle(self._pending.pop(r)[0]) for r in stale)

    def stop(self):
        """Fence first. Only pre-transfer intents can be called withheld."""
        a = self.app
        with a.cv:
            if not self._enabled():
                return
            self._owner = self._pump = a._notice_owner = None
            intents, pending = self._queued, self._pending
            self._queued, self._pending = deque(), {}
            with a.tx(settlement=True):
                for attempt in intents:
                    attempt.record(None)
                for attempt, _ in pending.values():
                    attempt.record(None)

    def rejection(self, ticket):
        with self.app.cv:
            self._hub._host()
            row = self.app.one(
                "SELECT reason FROM central_dispatch WHERE ticket=?", (ident(ticket),)
            )
            return row[0] if row else None

    def status(self, ticket):
        with self.app.cv:
            if self.rejection(ticket):
                return Receipt(ticket, "rejected")
            return self._hub.status(ticket)

    def unsettled(self):
        """Tickets for review include both uncertain results and explicit refusals."""
        return self._hub.unsettled()
