"""Central-only reminder policy for the isolated Hestia host.

No client commands or contact strings. Only the private host owns the channel.
An accepted frame does not resolve a matter, approve a record or imply a read.
"""

from dataclasses import dataclass
import math
import re
import sqlite3
import threading

from central import Rejected, ident
from office_files import fail, key
from office_library import COMPANIES, digest, project_role, team
from office_links import Member, _live
from office_workflow import active, earlier, visible

REMINDER = "请回到 Hestia AI 工作区，打开「今日待办」核对。"
WINDOW = 300
# One withdrawal before handoff can be proved locally. All other lost
# acknowledgements (including an intent with no result after a crash) hold
# that matter for the original recipient for manual review.
_DDL = (
    """CREATE TABLE IF NOT EXISTS central_notices(
        ticket TEXT PRIMARY KEY, recipient TEXT NOT NULL, route TEXT NOT NULL,
        content TEXT NOT NULL, created REAL NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS by_notice_recipient
        ON central_notices(recipient,created)""",
    """CREATE TABLE IF NOT EXISTS central_reasons(
        ticket TEXT NOT NULL REFERENCES central_notices(ticket),
        matter TEXT NOT NULL, phase TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(ticket,matter))""",
    """CREATE INDEX IF NOT EXISTS by_notice_matter
        ON central_reasons(matter,phase)""",
    """CREATE TABLE IF NOT EXISTS central_results(
        ticket TEXT PRIMARY KEY REFERENCES central_notices(ticket),
        result TEXT NOT NULL CHECK(result IN ('accepted','withheld','unknown')),
        request TEXT, finished REAL NOT NULL)""",
)


@dataclass(frozen=True, repr=False)
class DirectChat:
    """Fresh evidence for this bot's single chat, independent of ERP linking."""

    member: Member
    bot: str
    kind: str
    generation: int
    expires: int
    verified: bool


def verified_chat(directory, actor, bot, now):
    member = directory.recipient(actor)
    chat = directory.chat(actor)
    if (
        type(member) is not Member
        or not _live(member, now)
        or member.person != actor
        or member.project not in COMPANIES
        or member.issuer != directory.directory
        or member.tenant != directory.tenant
        or type(chat) is not DirectChat
        or not _live(chat, now)
        or chat.bot != bot
        or chat.kind != "single"
        or type(chat.member) is not Member
        or chat.member != member
    ):
        fail(403)
    ident(member.user)
    return chat


@dataclass(frozen=True, repr=False)
class Recipient:
    actor: str
    project: str
    user: str
    recipient: str
    route: str
    expires: int


@dataclass(frozen=True)
class Reason:
    matter: str
    phase: str
    reason: str
    until: int


@dataclass(frozen=True)
class Receipt:
    ticket: str
    result: str


def _purpose(actor, row):
    # The viewer must be one of the actual authors or independent publishers,
    # not merely another member with read permission. No one-sided cases.
    if not row["attention"] or len(row["sources"]) < 2:
        return
    author = any(s["author"] == actor for s in row["sources"])
    publisher = any(s["publisher"] == actor for s in row["sources"])
    actions = row["actions"]
    if row["state"] == "open" and author and "take" in actions:
        return "take"
    if (
        row["state"] == "review"
        and publisher
        and actor != row["owner"]
        and "confirm" in actions
    ):
        return "review"
    if row["state"] in ("owned", "ready") and "release" in actions:
        if row["overdue"] and (publisher or (author and actor == row["owner"])):
            return "overdue"
        if author and actor == row["owner"]:
            return "recheck"


def current(a, actor, project):
    """Caller holds the host lock. Use exactly what the named desk can open."""
    if not active(a, actor):
        return ()
    board = visible(a, actor, shared_only=True)
    memory = board.get("memory", {})
    reasons = []
    for kind, group, entries in (
        ("delivery", board, board["matters"]),
        ("coordination", memory, memory.get("records", [])),
    ):
        if group.get("limited"):
            continue
        for row in entries:
            if row["company"] != project:
                continue
            purpose = _purpose(actor, row)
            if not purpose:
                continue
            until = min(s["note"]["until"] for s in row["sources"])
            if row["due"] and not row["overdue"]:
                until = min(until, row["due"])
            if a.now() >= until:
                continue
            case = digest(["central.case/1", actor, project, kind, row["id"]])
            stamp = digest([case, purpose, row["revision"]])
            reasons.append(Reason(case, stamp, purpose, until))
    return tuple(sorted(reasons, key=lambda r: r.matter))


class CentralReminders:
    """One host owner. No staff capabilities and no team/agent RPC dispatcher.

    Directory and transport are selected before serving, never from a message.
    Directory reads are local, fresh, unique and must not do network I/O.
    """

    def __init__(self, app, directory, channel, *, cooldown=WINDOW):
        if type(cooldown) is not int or not 0 <= cooldown <= 86400:
            raise ValueError("Invalid coalescing window")
        self.app = a = app
        self.directory = directory
        self.channel = channel
        self.bot = ident(channel.bot)
        self.issuer = ident(directory.directory)
        self.tenant = ident(directory.tenant)
        self.cooldown = cooldown
        self.closed = False
        self.faults = 0
        self.next_check = math.inf
        self._host()
        with a.tx():
            for statement in _DDL:
                a.db.execute(statement)
        # Capture only authority explicitly bound to this host instance.
        # New recipients and changed bindings require a fresh host grant.
        with a.cv:
            self.routes = {}
            for actor in a._presence.actors:
                try:
                    self.routes[actor] = self._recipient(actor).route
                except (Rejected, OSError):
                    continue

    def _host(self):
        a = self.app
        if (
            self.closed
            or a.stopping
            or a._session_check.get() is not None
            or not getattr(a, "_presence", None)
        ):
            fail(403)

    def _recipient(self, actor):
        self._host()
        a = self.app
        chat = verified_chat(self.directory, actor, self.bot, a.now())
        member = chat.member
        state = a.staff.state(actor)
        if (
            not active(a, actor)
            or not state
            or not state["active"]
            or self.directory.directory != self.issuer
            or self.directory.tenant != self.tenant
            or self.channel.bot != self.bot
            or self.channel.tenant != self.tenant
        ):
            fail(403)
        user = member.user
        role = project_role(a, actor, member.project)
        if role not in ("editor", "reviewer"):
            fail(403)
        recipient = digest(["central.person/1", actor, member.project])
        route = digest(
            [
                recipient,
                self.issuer,
                self.tenant,
                self.bot,
                user,
                member.generation,
                chat.generation,
                state["revision"],
                role,
                a._route_epoch(actor, team(member.project, role)),
            ]
        )
        deadline = min(member.expires, chat.expires)
        a._valid_until(deadline)
        return Recipient(actor, member.project, user, recipient, route, deadline)

    def _eligible(self, actor):
        address = self._recipient(actor)
        if self.routes.get(actor) != address.route:
            fail(403)
        return address, current(self.app, actor, address.project)

    def _new(self, r):
        # A new intent for a changed phase is allowed after acceptance, never
        # when a previous attempt for this person and matter is unresolved.
        return not self.app.one(
            """SELECT 1 FROM central_reasons i
               LEFT JOIN central_results s USING(ticket)
               WHERE i.matter=? AND (s.result IS NULL OR s.result='unknown'
                   OR (s.result='accepted' AND i.phase=?)) LIMIT 1""",
            (r.matter, r.phase),
        )

    def _claim(self, actor):
        a = self.app
        with a.cv:
            # One claim for all pending phases at this desk, without spending
            # a DB writer on idle desks. The same lock fences the transaction.
            recipient, items = self._eligible(actor)
            if not any(self._new(r) for r in items):
                return
            ticket = key()
            with a.tx():
                # The durable duplicate and rate checks also run inside the
                # write transaction, in case another host took the same work.
                if self._recipient(actor) != recipient:
                    fail(409)
                reasons = tuple(r for r in items if self._new(r))
                if not reasons:
                    return
                last = a.one(
                    """SELECT max(n.created) FROM central_notices n
                       LEFT JOIN central_results s USING(ticket)
                       WHERE n.recipient=? AND (s.result IS NULL OR s.result!='withheld')""",
                    (recipient.recipient,),
                )[0]
                if last is not None and a.now() < last + self.cooldown:
                    self.next_check = min(self.next_check, last + self.cooldown)
                    return
                a._valid_until(min(r.until for r in reasons))
                a.db.execute(
                    "INSERT INTO central_notices VALUES(?,?,?,?,?)",
                    (
                        ticket,
                        recipient.recipient,
                        recipient.route,
                        digest(REMINDER),
                        a.now(),
                    ),
                )
                a.db.executemany(
                    "INSERT INTO central_reasons VALUES(?,?,?,?)",
                    [(ticket, r.matter, r.phase, r.reason) for r in reasons],
                )
            return _Handoff(self, ticket, recipient, reasons)

    def status(self, ticket):
        """Private operator lookup, with no participant, address or content."""
        with self.app.cv:
            self._host()
            row = self.app.one(
                """SELECT s.result FROM central_notices n
                   LEFT JOIN central_results s USING(ticket) WHERE ticket=?""",
                (ident(ticket),),
            )
            return Receipt(ticket, row[0] if row and row[0] else "unknown")

    def unsettled(self):
        """Local handover aid. A lost receipt never creates a retry command."""
        with self.app.cv:
            self._host()
            return tuple(
                row[0]
                for row in self.app.db.execute(
                    """SELECT n.ticket FROM central_notices n
                    LEFT JOIN central_results s USING(ticket)
                    WHERE s.result IS NULL OR s.result='unknown'
                    ORDER BY n.created,n.ticket"""
                )
            )

    async def sweep(self):
        """Wake on shared work. Callers cannot specify a recipient or text."""
        a = self.app
        self._host()
        self.next_check = math.inf
        results = []
        for actor in self.routes:
            if self.closed or a.stopping:
                break
            try:
                attempt = self._claim(actor)
            except Rejected:
                continue
            except (OSError, sqlite3.Error, ValueError):
                self.faults += 1
                continue
            if attempt:
                results.append(await attempt.deliver())
        return tuple(results)

    def close(self):
        with self.app.cv:
            self.closed = True
            self.app.cv.notify_all()


class _Handoff:
    """Single-use handoff. The caller cannot sign a previously collected view."""

    def __init__(self, service, ticket, recipient, reasons):
        self.service = service
        self.ticket = ticket
        self.address = recipient
        self.reasons = reasons
        self.started = False
        self.open = False
        self.request = None

    def admit(self, packet, append):
        """Check the exact SDK frame immediately before local inbox admission.

        Only a synchronous local append is allowed in this critical section.
        Production delivery is deliberately not implemented here.
        """
        a = self.service.app
        with a.cv:
            if not self.open or self.request is not None:
                fail(409)
            self.open = False
            headers = packet.get("headers") if type(packet) is dict else None
            req = headers.get("req_id") if type(headers) is dict else None
            if (
                type(req) is not str
                or not re.fullmatch(r"aibot_send_msg_[0-9]{13}_[a-f0-9]{8}", req)
                or packet
                != {
                    "cmd": "aibot_send_msg",
                    "headers": {"req_id": req},
                    "body": {
                        "chatid": self.address.user,
                        "msgtype": "markdown",
                        "markdown": {"content": REMINDER},
                    },
                }
            ):
                fail(403)
            current_route, items = self.service._eligible(self.address.actor)
            if (
                current_route != self.address
                or not set(self.reasons).issubset(items)
                or a.now()
                >= min(self.address.expires, *(r.until for r in self.reasons))
            ):
                fail(409)
            self.request = req
            append(packet)

    def begin(self):
        with self.service.app.cv:
            if self.started:
                fail(409)
            self.started = self.open = True

    def record(self, reply):
        """Settle once, in the host's settlement transaction, including a lost ACK."""
        a = self.service.app
        if not self.started or not a.db.in_transaction:
            fail(409)
        self.open = False
        state = "unknown" if self.request else "withheld"
        if (
            self.request
            and type(reply) is dict
            and reply.get("headers") == {"req_id": self.request}
            and type(reply.get("errcode")) is int
            and reply["errcode"] == 0
        ):
            state = "accepted"
        a.db.execute(
            "INSERT INTO central_results VALUES(?,?,?,?)",
            (
                self.ticket,
                state,
                digest(self.request) if self.request else None,
                a.now(),
            ),
        )
        return Receipt(self.ticket, state)

    async def deliver(self):
        import asyncio

        self.begin()
        reply = None
        try:
            reply = await asyncio.wait_for(
                self.service.channel.offer(self.address.user, self.admit), timeout=6
            )
        except (Rejected, TimeoutError, OSError, RuntimeError, ValueError, TypeError):
            pass
        finally:
            with self.service.app.tx(settlement=True):
                receipt = self.record(reply)
        return receipt


class Resident:
    """An opt-in host worker, independent of individual logins and model calls."""

    def __init__(self, service):
        self.service = service
        self.thread = threading.Thread(
            target=self._run, name="central-inbox", daemon=True
        )

    def __enter__(self):
        self.thread.start()
        return self.service

    def __exit__(self, *_):
        self.service.close()
        self.thread.join(10)
        if self.thread.is_alive():
            raise RuntimeError("Reminder worker did not close")

    def _run(self):
        import asyncio

        service = self.service
        a = service.app
        seen, wake = None, 0
        # Re-read on publication, ownership changes, withdrawal, expiry or
        # cooldown. A slow/offline local directory cannot busy-loop the desk.
        while True:
            with a.cv:
                while True:
                    if service.closed or a.stopping:
                        return
                    stamp = a.checkpoint()
                    now = a.now()
                    if stamp != seen or now >= wake:
                        break
                    a.cv.wait(timeout=max(0, wake - now))
                seen = stamp
            try:
                asyncio.run(service.sweep())
            except Exception:
                # Never log an address or private body. Committed claims still
                # win over restart even if the result could not be persisted.
                service.faults += 1
            with a.cv:
                if service.closed or a.stopping:
                    return
                now = a.now()
                wake = min(earlier(a, now + 60), service.next_check)
