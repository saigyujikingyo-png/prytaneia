"""Explicit WeCom intake for the bound employee. Injected host, no network client.

The authenticated SDK channel owns the bot and tenant. File bytes may come only
from a reviewed transfer, never an arbitrary URL or URL supplied by a message.
"""

from dataclasses import dataclass
import asyncio
import re
import time
import uuid

from central import ident, Rejected
from office_desk import LIMIT, _extract
from office_files import fail, sha
from office_intake import _basename
from office_library import digest, project_role, _receipt
from office_reminders import REMINDER
from office_wedrive import page_request, parse_page, read_request
from base64 import b64encode


@dataclass(frozen=True)
class Assignment:
    actor: str
    project: str
    revision: int
    expires: int
    copy: bool = False
    check_member: object = None

    def require(self, a, *, archive=False):
        state = a.staff.state(ident(self.actor))
        if (
            not state
            or not state["active"]
            or self.revision != state["revision"]
            or a.now() >= self.expires
            or (archive and self.copy is not True)
        ):
            fail(403)
        if self.check_member is not None and self.check_member() is not True:
            fail(403)
        role = project_role(a, self.actor, self.project)
        if archive and role != "editor":
            fail(403)
        a._valid_until(self.expires)


@dataclass(frozen=True)
class OriginalCopy:
    # Host has independently approved the exact original for company archiving.
    employee: str
    project: str
    message: str
    name: str
    content: bytes
    checksum: str


def _inbox(a, assignment, source, reference, name, data, *, reply=False, guard=None):
    actor = assignment.actor
    if type(data) is not bytes or not 0 < len(data) <= LIMIT:
        fail(413)
    name = _basename(name)
    _extract([dict(name=name, body=b64encode(data).decode())])
    info = dict(
        source=source, project=assignment.project, digest=sha(data), reference=reference
    )
    with a.tx(check_source=guard):
        assignment.require(a, archive=True)
        facts = [name, info]
        _, known = a._receipt(actor, "shelf.receive", reference, facts)
        if known is not None:
            return known, False

        def save():
            a._check_workspace(actor, len(data))
            item = a._insert_workspace(
                actor, name, data, info["digest"], len(data), a.now() + 7 * 86400
            )
            a.remember(actor, "shelf.inbound", item, info, lambda: info)
            a.event("shelf-inbox-" + source, item, actor)
            if reply:
                # A crash from here on can leave delivery unknown. Do not resend.
                a.event("shelf-ack-start", reference, actor)
            return dict(item=item, source=source)

        return a.remember(actor, "shelf.receive", reference, facts, save), True


def withdraw_private(a, actor, item):
    """Host-side withdrawal of an unfiled item, separate from published history."""
    with a.tx():
        if not _receipt(a, actor, "shelf.inbound", ident(item)):
            fail()
        a.db.execute(
            "UPDATE workspaces SET expires=? WHERE owner=? AND id=?",
            (a.now(), actor, item),
        )
        a.event("shelf-inbox-withdraw", item, actor)


def receive_drive(
    a, assignment, folder, ticket, original, list_folder, transfer, check_copy
):
    """Only an owner-approved standalone copy, separate from a view-only feed.

    check_copy is a local revocation/expiry check for this exact folder,
    original and generation. All listing and staged transfer run before tx.
    """
    folder.validate()
    original.validate()
    from office_library import COMPANIES

    if (
        folder.mode != "directory"
        or folder.employee != assignment.actor
        or folder.company != COMPANIES.get(assignment.project)
        or folder.purpose != "office-archive"
        or original.size > LIMIT
    ):
        fail(403)
    with a.cv:
        assignment.require(a, archive=True)

    def guard():
        if check_copy(folder, original) is not True:
            fail(403)

    guard()
    cursor, match = "0", None
    seen = set()
    for _ in range(20):
        req = page_request(folder, ticket, cursor)
        cursor, rows = parse_page(req, list_folder(req))
        for row in rows:
            if row.remote in seen:
                fail(409)
            seen.add(row.remote)
            if row.remote == original.remote:
                match = row
        if cursor is None:
            break
        guard()
    if cursor is not None or (
        not match
        or match.kind != "file"
        or match.removed
        or match.revision != original.revision
        or match.size != original.size
    ):
        fail(409)
    guard()
    ask = read_request(folder, ticket, original, 0)
    block = transfer(ask).checked(ask)
    if len(block) != original.size or sha(block) != original.sha256:
        fail(409)
    reference = digest(
        ["wedrive", folder.channel(), folder.generation, match.remote, match.revision]
    )
    return _inbox(a, assignment, "wedrive", reference, match.name, block, guard=guard)


class Intake:
    def __init__(self, app, bot, bindings, staged=None, *, ttl=300, clock=time.time):
        self.a = app
        self.bot = ident(bot)
        self.bindings = dict(bindings)
        self.staged = staged
        self.clock, self.ttl = clock, ttl
        self._bound = None

    def _sender(self, frame):
        if (
            self.a._session_check.get() is not None
            or type(frame) is not dict
            or frame.get("cmd") != "aibot_msg_callback"
            or type(frame.get("body")) is not dict
            or type(frame.get("headers")) is not dict
        ):
            fail(400)
        body = frame["body"]
        sender = body.get("from")
        if (
            body.get("chattype") != "single"
            or body.get("aibotid") != self.bot
            or type(sender) is not dict
            or not isinstance(sender.get("userid"), str)
            or not isinstance(body.get("msgid"), str)
            or not 1 <= len(body["msgid"]) <= 256
            or type(body.get("create_time")) is not int
            or not -30 <= self.clock() - body["create_time"] <= self.ttl
            or not isinstance(frame["headers"].get("req_id"), str)
            or not 1 <= len(frame["headers"]["req_id"]) <= 256
        ):
            fail(403)
        binding = self.bindings.get(sender["userid"])
        if not binding:
            fail(403)
        with self.a.cv:
            binding.require(self.a)
        return (
            body,
            binding,
            digest(["wecom", self.bot, sender["userid"], body["msgid"]]),
        )

    def intake(self, frame):
        body, owner, ref = self._sender(frame)
        if body["msgtype"] == "text" and type(body.get("text")) is dict:
            text = body["text"].get("content")
            if text == "/今日":
                with self.a.tx():
                    owner.require(self.a)
                    if _receipt(self.a, owner.actor, "shelf.day", ref):
                        return None
                    self.a.remember(
                        owner.actor, "shelf.day", ref, [ref], lambda: dict(claimed=True)
                    )
                    self.a.event("shelf-ack-start", ref, owner.actor)
                # The old count omitted shared decisions, including active conflicts.
                return owner, ref, REMINDER
            if (
                type(text) is not str
                or not text.startswith("/上交 ")
                or len(text) > 16000
            ):
                return None
            tag, sep, contents = text.partition("\n")
            name = tag[4:].strip()
            if (
                not sep
                or not contents.strip()
                or not re.fullmatch(r".{1,110}\.(txt|md)", name, re.I)
            ):
                fail(400)
            content = contents.encode()
        elif (
            body["msgtype"] == "file" and self.staged and type(body.get("file")) is dict
        ):
            with self.a.cv:
                owner.require(self.a, archive=True)
            file = self.staged(owner, body["msgid"])
            if (
                not isinstance(file, OriginalCopy)
                or file.employee != owner.actor
                or file.project != owner.project
                or file.message != body["msgid"]
                or type(file.content) is not bytes
                or not 0 < len(file.content) <= LIMIT
                or file.checksum != sha(file.content)
            ):
                fail(409)
            name, content = file.name, file.content
        else:
            return None
        _, fresh = _inbox(self.a, owner, "wecom", ref, name, content, reply=True)
        return (
            (owner, ref, "已放入你的 Office Git 收件箱。请核对原件后提交团队草稿。")
            if fresh
            else None
        )

    async def handle(self, client, frame):
        # Never echo private material or exception details, or follow reply URLs.
        try:
            if self._bound is not None and self._bound is not client:
                fail(403)
            result = self.intake(frame)
            if not result:
                return "ignored"
            owner, ref, text = result
            request = frame["headers"]["req_id"]
            with self.a.cv:
                owner.require(self.a)
        except (
            Rejected,
            KeyError,
            UnicodeError,
            TypeError,
            ValueError,
            OSError,
        ):
            return "rejected"
        state = "unknown"
        try:
            ack = await asyncio.wait_for(
                client.reply_stream(
                    {"headers": {"req_id": request}}, uuid.uuid4().hex, text, True
                ),
                timeout=5,
            )
            if (
                type(ack) is dict
                and type(ack.get("headers")) is dict
                and ack["headers"].get("req_id") == request
                and type(ack.get("errcode")) is int
                and ack["errcode"] == 0
            ):
                state = "accepted"
        except (TimeoutError, OSError, RuntimeError):
            pass
        with self.a.tx(settlement=True):
            self.a.event("shelf-ack-" + state, ref, owner.actor)
        return state

    def bind(self, client):
        """Called only after the host selects an authenticated SDK bot channel."""

        if self._bound is not None or self.a._session_check.get() is not None:
            fail(403)
        self._bound = client

        @client.on("message.text")
        @client.on("message.file")
        async def incoming(frame):
            return await self.handle(client, frame)

        return incoming
