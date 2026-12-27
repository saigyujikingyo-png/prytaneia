"""Prytaneia backend API. Bearer sessions are provisioned by the local operator."""

import argparse
import base64
import binascii
import collections
import io
import json
import os
import signal
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from central import Rejected, encode
from office_authority import Office, Offline
from office_models import DEFAULT_PROFILE, PROFILES, ProfileChat, model_argument
import office_intake
import office_inventory_watch
import office_drafts
import office_merge
from office_erp import Observation, guard_observation, observe
from office_files import fail, sha
from office_delegation import Checked
from office_security import JsonHandler, local_origin
from office_storage import (
    Attachment,
    MAX_FILE,
    MAX_INLINE,
    backup,
    restore,
    release_restore,
    regular,
)
from office_tools import LocalFixtureSink

MAX_BODY = 3 << 20
# Mandatory and optional request fields are explicit. The actor never comes from a request.
ROUTES = {
    "drive.mine": ("", "before"),
    "drive.status": ("run", ""),
    "drive.catalog": ("feed scan", "after"),
    "drive.report": ("run", ""),
    "drive.cancel": ("run nonce", ""),
    "me": ("", ""),
    "org.mine": ("", ""),
    "flow.get": ("doc", ""),
    "followup.preview": ("ref", ""),
    "followup.take": ("ref pin check_at nonce", ""),
    "followup.wait": ("ref pin doc slot nonce", ""),
    "followup.resume": ("ref pin nonce", ""),
    "followup.release": ("case nonce", ""),
    "followup.handoff": ("case pin nonce", ""),
    "followup.finish": ("case proof nonce", ""),
    "followup.get": ("case", ""),
    "followup.mine": ("", "before"),
    "impact.preview": ("doc", "draft"),
    "contact.preview": ("doc role expires", "slot"),
    "contact.offer": ("doc role expires pin nonce", "slot"),
    "contact.withdraw": ("offer nonce", ""),
    "list": ("project", "query"),
    "search": ("project query", ""),
    "create": ("project title nonce", ""),
    "draft": ("doc body parent source nonce", ""),
    "review": ("doc draft nonce", "basis assignment"),
    "review.invite": ("doc draft reviewer basis expires nonce", ""),
    "review.respond": ("assignment revision response nonce", ""),
    "space.reviews": ("", "assignment"),
    "release.open": ("template title nonce", ""),
    "release.branches": ("doc head", "before"),
    "basis.get": ("doc", ""),
    "comparison.get": ("doc comparison ref", ""),
    "shared.get": ("ref", ""),
    "delivery.inspect": ("doc slot target dispatch", ""),
    "delivery.decide": ("doc slot target dispatch active pin nonce", ""),
    "basis.inspect": ("doc slot", "delivery"),
    "basis.scope": ("doc slot target output", ""),
    "basis.decide": (
        "doc slot source version event expected active expires nonce",
        "anchor onward shared",
    ),
    "handover": ("", "after include_released"),
    "briefing": ("", "since wait_ms advice"),
    "briefing.mark": ("revision nonce", "return_at"),
    "workday.get": ("", "return_at"),
    "workday.trace": ("revision ref", "return_at"),
    "publish": ("doc v expected nonce", "impact"),
    "restore": ("doc v expected nonce", ""),
    "read": ("doc", "v"),
    "download": ("doc", "v"),
    "history": ("doc", ""),
    "diff": ("doc left right", ""),
    "grant": ("doc whom action active expires nonce", ""),
    "access": ("doc action nonce", ""),
    "requests": ("doc", ""),
    "decide": ("doc request approve nonce", ""),
    "watch": ("doc question selector pinned topics ttl budget nonce", ""),
    "watch.switches": ("", ""),
    "watch.switch": ("task pin nonce", ""),
    "cancel": ("task nonce", ""),
    "task": ("task", ""),
    "tasks": ("", ""),
    "inbox": ("", "after task"),
    "inbox.page": ("", "before"),
    "fact": ("doc topic text expected nonce", ""),
    "field.get": ("doc topic", "include_follows"),
    "field.set": ("doc topic version value expected nonce", ""),
    "field.follow": ("doc topic confirmer ttl budget nonce", ""),
    "shipment.follow": ("doc ttl budget nonce", ""),
    "space.put": ("title body ttl nonce", "task"),
    "space.list": ("", "before"),
    "space.get": ("item", "binary"),
    "space.clear": ("item nonce", ""),
    "space.draft": ("item doc parent nonce", ""),
    "space.drafts.plan": ("entries", ""),
    "space.drafts.create": ("entries pin nonce", ""),
    "record.merge.plan": ("doc draft", ""),
    "record.merge.create": ("doc draft pin nonce", ""),
    "tools": ("doc", ""),
    "batch": ("task intent expires calls", ""),
    "sync": ("source cursor", ""),
    "sync.status": ("source", ""),
    "erp.read": ("scope", ""),
    "erp.check": ("scope", ""),
    "propose": ("doc v dest purpose body expiry nonce", ""),
    "preview": ("i", ""),
    "approve": ("i digest nonce", ""),
    "deliver": ("i digest", ""),
    "reconcile": ("i", ""),
    "health": ("", ""),
}
# These are local, side-effect-free projections. Re-evaluating an unchanged
# projection neither reruns a tool nor sends a second business command.
FOLLOWUP_READS = frozenset({"followup.preview", "followup.get", "followup.mine"})
GRAPH_READS = frozenset(
    {
        "delivery.inspect",
        "org.mine",
        "contact.preview",
        "flow.get",
        "impact.preview",
        "workday.trace",
        *FOLLOWUP_READS,
    }
)
READS = {
    "drive.mine",
    "drive.status",
    "drive.catalog",
    "drive.report",
    "me",
    *GRAPH_READS,
    "field.get",
    "basis.get",
    "comparison.get",
    "shared.get",
    "workday.get",
    "basis.inspect",
    "basis.scope",
    "release.branches",
    "handover",
    "briefing",
    "list",
    "search",
    "read",
    "download",
    "history",
    "diff",
    "requests",
    "task",
    "tasks",
    "watch.switches",
    "inbox",
    "inbox.page",
    "space.list",
    "space.reviews",
    "space.drafts.plan",
    "record.merge.plan",
    "space.get",
    "tools",
    "batch",
    "sync.status",
    "erp.read",
    "erp.check",
    "preview",
    "health",
}


def content_search(a, actor, project, query):
    if not isinstance(query, str) or len(query) > 160 or not query.strip():
        fail(400, "Invalid search")
    found = []
    for r in a.listing(actor, project):
        with a.cv:
            if not r["head"] or not a.allowed(actor, r["id"], "read"):
                continue
            size = a.version(actor, r["id"], r["head"])["bytes"]
        b = (
            a.read(actor, r["id"], r["head"], max_bytes=MAX_INLINE)
            if size <= MAX_INLINE
            else b""
        )
        try:
            text = b[:65536].decode()
        except UnicodeError:
            text = ""
        if query.casefold() in (r["title"] + "\n" + text).casefold():
            found.append(r)
    return found


def b64(s):
    if not isinstance(s, str) or len(s) > 4 * ((MAX_INLINE + 2) // 3):
        fail(413, "File too large")
    try:
        data = base64.b64decode(s, validate=True)
        if len(data) > MAX_INLINE:
            fail(413, "Use binary upload")
        return data
    except (binascii.Error, ValueError):
        fail(400, "Invalid content encoding")


class _Upload:
    """A single length-delimited binary HTTP body, read by the staging writer."""

    def __init__(self, stream, remaining, check):
        self.stream = stream
        self.remaining = remaining
        self.check = check

    def read(self, n):
        if self.remaining == 0:
            return b""
        self.check()
        part = self.stream.read(min(n, self.remaining))
        if not part:
            fail(400, "Incomplete upload")
        self.remaining -= len(part)
        return part


def _unique(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        fail(400, "Duplicate JSON field")
    return d


def _metadata(headers):
    encoded = headers.get_all("Prytaneia-Metadata") or []
    if len(encoded) != 1 or not 0 < len(encoded[0]) <= 4096:
        fail(400, "Single bounded upload metadata required")
    raw = base64.b64decode(encoded[0], altchars=b"-_", validate=True)
    if base64.urlsafe_b64encode(raw).decode() != encoded[0]:
        fail(400, "Expected URL-safe base64 metadata")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or "body" in data:
        fail(400, "Invalid metadata")
    return data


def dispatch(a, actor, op, p, sink, *, login=None):
    if op not in ROUTES or not isinstance(p, dict):
        fail(404, "Unknown command")
    req, opt = (set(x.split()) for x in ROUTES[op])
    if not req <= set(p) <= req | opt:
        fail(400, "Missing or unrecognized fields")
    if op == "me":
        with a.cv:
            return {
                "principal": actor,
                "projects": [
                    r[0]
                    for r in a.db.execute(
                        "SELECT project FROM members WHERE person=? ORDER BY project",
                        (actor,),
                    )
                ],
            }
    if op == "health":
        return {
            "backend": a.engine.name,
            "compute": {
                "status": a.engine.health()["status"]
                if hasattr(a.engine, "health")
                else "disabled"
                if a.engine.name == "off"
                else "ready"
            },
        }
    if op == "delivery.inspect":
        return office_inventory_watch.inspect(a, actor, login, **p)
    if op == "delivery.decide":
        return office_inventory_watch.decide(a, actor, login, **p)
    if op == "basis.inspect":
        return a.inspect_basis(actor, **p, login=login)
    if op == "basis.decide":
        return a.attest(actor, **p, login=login)
    if op == "erp.check":
        return a.erp.read(actor, p["scope"], login)
    if op == "erp.read":
        return observe(a, actor, **p)
    if op == "draft":
        return a.draft(
            actor,
            p["doc"],
            p["body"] if isinstance(p["body"], _Upload) else io.BytesIO(b64(p["body"])),
            p["parent"],
            p["source"],
            p["nonce"],
        )
    if op == "space.put":
        if isinstance(p["body"], _Upload):
            return a.workspace_stream(actor, **p)
        return a.workspace_put(actor, **dict(p, body=b64(p["body"])))
    if op == "space.draft":
        return a.workspace_draft(actor, **p)
    if op == "space.drafts.plan":
        return office_drafts.preview(a, actor, **p)
    if op == "space.drafts.create":
        return office_drafts.create(a, actor, **p)
    if op == "record.merge.plan":
        return office_merge.preview(a, actor, **p)
    if op == "record.merge.create":
        return office_merge.create(a, actor, **p)
    if op == "restore":
        return a.publish(actor, **p, restore=True)
    if op == "download":
        return a.attachment(actor, **p)
    if op == "read":
        body = a.read(actor, **p, max_bytes=MAX_INLINE)
        try:
            return {"text": body.decode("utf-8")}
        except UnicodeError:
            fail(415, "Binary object; use authorized download")
    if op == "space.get":
        if type(p.get("binary", False)) is not bool:
            fail(400, "Invalid binary flag")
        if p.get("binary"):
            return a.workspace_attachment(actor, p["item"])
        data = a.workspace_get(actor, p["item"], max_bytes=MAX_INLINE)
        return {"base64": base64.b64encode(data).decode()}
    if op == "tasks":
        with a.cv:
            return [
                a.report(actor, x[0])
                for x in a.db.execute(
                    "SELECT tasks.id FROM tasks JOIN work ON work.task=tasks.id WHERE owner=? ORDER BY tasks.id DESC LIMIT 100",
                    (actor,),
                )
            ]
    if op == "search":
        return content_search(a, actor, **p)
    if op in ("deliver", "reconcile"):
        return (a.deliver if op == "deliver" else a.reconcile_effect)(
            actor, **p, sink=sink
        )
    fn = {
        "drive.mine": a.drive.mine,
        "drive.status": a.drive.status,
        "drive.catalog": a.drive.catalog,
        "drive.report": a.drive.report,
        "drive.cancel": a.drive.cancel,
        "list": a.listing,
        "org.mine": a.organization,
        "flow.get": a.flow,
        "followup.preview": a.followup_preview,
        "followup.take": a.take_followup,
        "followup.wait": a.wait_followup,
        "followup.resume": a.resume_followup,
        "followup.release": a.release_followup,
        "followup.handoff": a.offer_handoff,
        "followup.finish": a.finish_followup,
        "followup.get": a.read_followup,
        "followup.mine": a.my_followups,
        "impact.preview": a.impact,
        "contact.preview": a.contact_preview,
        "contact.offer": a.offer_contact,
        "contact.withdraw": a.withdraw_contact,
        "create": a.create,
        "review": a.review,
        "review.invite": a.invite_review,
        "review.respond": a.respond_review,
        "space.reviews": a.space_reviews,
        "release.open": a.open_release,
        "release.branches": a.release_branches,
        "basis.get": a.basis,
        "comparison.get": a.comparison,
        "shared.get": a.shared_alert,
        "basis.scope": a.basis_scope,
        "handover": a.handover,
        "briefing": a.briefing,
        "briefing.mark": a.mark_briefing,
        "workday.get": a.workday,
        "workday.trace": a.workday_trace,
        "publish": a.publish,
        "history": a.history,
        "diff": a.diff,
        "grant": a.rule,
        "access": a.request_access,
        "requests": a.requests,
        "decide": a.decide,
        "watch": a.watch,
        "watch.switches": a.watch_switches,
        "watch.switch": a.switch_watch,
        "cancel": a.cancel,
        "task": a.report,
        "inbox": a.messages,
        "inbox.page": a.inbox_page,
        "fact": a.fact,
        "field.get": a.get_field,
        "field.set": a.set_field,
        "field.follow": a.follow_field,
        "shipment.follow": a.follow_shipment,
        "space.list": a.workspace,
        "space.clear": a.workspace_clear,
        "tools": a.discover_tools,
        "batch": a.tool_batch,
        "sync": a.sync,
        "sync.status": a.sync_status,
        "propose": a.propose,
        "preview": a.preview,
        "approve": a.approve,
    }[op]
    return fn(actor, **p)


def _stock_output(op, result):
    # A verified original can disappear on disk without a ledger write.
    # Reuse the visible-view check at headers and each chunk, never the
    # upstream inventory request. No extra traversal on ordinary workdays.
    if op == "followup.mine":
        return any(row.get("kind") == "stock_review" for row in result["items"])
    if op in ("workday.trace", "followup.preview", "followup.get"):
        return result.get("kind") in ("inventory", "stock_review")
    if op == "workday.get":
        result = result["briefing"]
    elif op != "briefing":
        return False
    return any("inventory" in item for item in result["items"])


def _delivery_output(op, result):
    """Recheck a projected warning even on file changes outside the ledger."""
    if op == "workday.trace":
        if result.get("kind") == "delivery_watch":
            return True
        if result.get("kind") != "work":
            return False
        op, result = "flow.get", result["flow"]
    if op == "flow.get":
        return any(
            row["action"] == "review_delivery"
            for node in result["nodes"]
            for row in node.get("actions", ())
        )
    if op == "workday.get":
        result = result["briefing"]
    elif op not in ("briefing", "handover"):
        return False
    return any(row["action"] == "review_delivery" for row in result["items"])


def stamp(a, op=None):
    # Cheap fail-closed response fence, conservative when an unrelated record changes.
    with a.cv:
        now = a.now()
        return (
            a.checkpoint(),
            a.erp.stamp(now)
            if op
            in {
                "handover",
                "flow.get",
                "impact.preview",
                "workday.trace",
                *FOLLOWUP_READS,
                "basis.get",
                "comparison.get",
                "shared.get",
                "basis.inspect",
                "delivery.inspect",
                "delivery.decide",
                "space.reviews",
                "review.invite",
                "review.respond",
                "review",
                "preview",
                "briefing",
                "briefing.mark",
                "workday.get",
                "basis.decide",
                "release.branches",
            }
            else None,
            # Dispatch writes a change. Settlement only updates the existing
            # proposal, so an in-flight count also fences outstanding reads.
            # A new dispatch cannot hide a transition: it changes checkpoint.
            a.one("SELECT count(*) FROM proposals WHERE state='inflight'")[0]
            if op
            in (
                "handover",
                "flow.get",
                "impact.preview",
                "workday.trace",
                *FOLLOWUP_READS,
                "preview",
                "briefing",
                "briefing.mark",
                "shared.get",
                "workday.get",
            )
            else None,
            a.one("SELECT count(*) FROM shift_marks WHERE return_at<=?", (now,))[0]
            if op in ("workday.get", "workday.trace")
            else None,
            a.one(
                "SELECT count(*) FROM contact_offers WHERE closed IS NULL AND expires<=?",
                (now,),
            )[0]
            if op in GRAPH_READS
            else None,
            a.one(
                "SELECT count(*) FROM followups WHERE closed IS NULL AND check_at<=?",
                (now,),
            )[0]
            if op
            in (
                *FOLLOWUP_READS,
                "workday.trace",
                "workday.get",
                "briefing",
            )
            else None,
            a.one("SELECT count(*) FROM drive_feeds WHERE expires<=?", (now,))[0]
            if op and op.startswith("drive.")
            else None,
            a.one("SELECT count(*) FROM grants WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM workspaces WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM proposals WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM attestations WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM review_evidence WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM work WHERE deadline<=?", (now,))[0],
            a.one(
                "SELECT count(*) FROM review_assignments WHERE expires<=? AND stage IN ('invited','accepted','declined')",
                (now,),
            )[0],
        )


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # The inherited backlog can be only five. Keep the existing upper
    # bound on active handlers and admit one burst of that same size.
    connection_limit = 24
    request_queue_size = connection_limit

    def __init__(self, port, app, sink=None, gateway=None, *, workspaces=None):
        if workspaces is not None and (
            gateway is not None or workspaces.app is not app
        ):
            raise ValueError("Require one identity provider for this authority")
        if isinstance(app, Office):
            from office_withdrawals import ensure_mode

            ensure_mode(app, workspaces)
        self.workspaces = workspaces
        self.gateway = gateway
        self.before_chunk = (
            None  # Optional local test barrier, never client-controlled.
        )
        self.app, self.sink = app, sink
        self.net_slots = threading.BoundedSemaphore(self.connection_limit)
        self.rate = collections.OrderedDict()
        self.rate_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, address):
        if not self.net_slots.acquire(False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.net_slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.net_slots.release()

    def principal(self, token):
        if self.workspaces is not None or token.startswith("enterprise:"):
            fail(401, "Authentication required")
        return (
            self.gateway.verify(token, self.app)
            if self.gateway
            else self.app.identity(token)
        )

    def throttle(self, actor):
        with self.rate_lock:
            now = time.monotonic()
            bucket = self.rate.setdefault(actor, collections.deque())
            while bucket and bucket[0] + 60 <= now:
                bucket.popleft()
            if len(bucket) >= 240:
                fail(429, "Please defer and retry")
            bucket.append(now)


class Handler(JsonHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(7)

    def send_body(self, status, body, mime="application/json", guard=None):
        return self.send_parts(status, (body,), len(body), mime, guard)

    def send_parts(self, status, parts, length, mime, guard):
        if guard:
            guard()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        if mime == "application/octet-stream":
            self.send_header(
                "Content-Disposition", 'attachment; filename="office-document.bin"'
            )
        self.end_headers()
        pos = 0
        try:
            for part in parts:
                for i in range(0, len(part), 16384):
                    if guard:
                        if self.server.before_chunk:
                            self.server.before_chunk(pos)
                        guard()
                    chunk = part[i : i + 16384]
                    self.wfile.write(chunk)
                    pos += len(chunk)
        except Exception:
            # Headers have been sent. A short response must fail Content-Length,
            # and no second HTTP message may be appended to the binary bytes.
            self.close_connection = True

    def serve(self):
        try:
            local_origin(self)
            if (
                self.command != "POST"
                or not self.path.startswith("/api/")
                or "?" in self.path
            ):
                fail(404)
            op = self.path[5:]
            if len(self.headers.get_all("Content-Type") or []) != 1:
                fail(415, "One content type required")
            mime = self.headers.get_content_type()
            binary = mime == "application/octet-stream" and op in ("draft", "space.put")
            if not binary and mime != "application/json":
                fail(415, "Unsupported request format")
            if self.headers.get_all("Content-Encoding"):
                fail(415, "Encoded requests are unsupported")
            auth = self.headers.get_all("Authorization") or []
            if len(auth) != 1 or not auth[0].startswith("Bearer "):
                fail(401, "Authentication required")
            a = self.server.app
            token = auth[0][7:]
            if self.headers.get_all("X-Actor") or self.headers.get_all(
                "X-Office-Principal"
            ):
                fail(403, "Identity override rejected")
            workspaces = self.server.workspaces
            opening = op == "workspace.open"
            closing = op == "workspace.close"
            if workspaces is None:
                actor = self.server.principal(token)
                self.server.throttle(actor)
            elif (
                op not in ROUTES
                and not opening
                and not closing
                and op not in ("workspace.jobs", "workspace.read")
            ):
                fail(404, "Unknown command")
            if (
                self.headers.get_all("Transfer-Encoding")
                or len(self.headers.get_all("Content-Length") or []) != 1
            ):
                fail(400, "Length required")
            length = self.headers["Content-Length"]
            if not length.isascii() or not length.isdecimal():
                fail(400, "Invalid length")
            n = int(length)
            if binary:
                if n > MAX_FILE:
                    fail(413, "File limit exceeded")
                data = _metadata(self.headers)
            else:
                if self.headers.get_all("Prytaneia-Metadata"):
                    fail(400, "Unexpected upload metadata")
                if not 0 < n <= MAX_BODY:
                    fail(413, "Request size exceeded")
                raw = self.rfile.read(n)
                if len(raw) != n:
                    fail(400, "Incomplete request")
                data = json.loads(raw, object_pairs_hook=_unique)

            if workspaces is not None:
                if (opening or closing) and data != {}:
                    fail(400, "An empty object is required")
                bearer = token
                session = workspaces.authenticate(
                    bearer,
                    opening=opening,
                    throttle=None if closing else self.server.throttle,
                )
                token, actor = session.token, session.person
                if closing:
                    workspaces.close(session)
                    return self.send_body(200, b'{"closed":true}')

            def receipt_scope():
                # These acknowledgements contain only a durable ID. A second
                # employee can commit another change before the first response.
                if op == "space.put":
                    task = data.get("task")
                    return actor, a._workspace_signature(
                        actor, task
                    ) if task is not None else None
                if op in {"field.set", "field.follow", "shipment.follow", "draft"}:
                    doc = data["doc"]
                    a.need(actor, doc, "edit" if op == "draft" else "read")
                    if op == "field.set":
                        a.need(actor, doc, "publish")
                    return tuple(
                        a.one("SELECT head,epoch FROM docs WHERE id=?", (doc,))
                    )
                return stamp(a, op)

            def session_check(committing=False):
                nonlocal current
                if workspaces is not None:
                    workspaces.require(session)
                elif self.server.principal(token) != actor:
                    fail(401, "Session changed")
                if op == "batch" and isinstance(data, dict) and "expires" in data:
                    if (
                        isinstance(data["expires"], (int, float))
                        and a.now() >= data["expires"]
                    ):
                        fail(409, "Task scope expired")
                if committing and op not in READS:
                    # Capture our own revision while the SQLite writer still
                    # holds the lock. Never adopt a later caller's permission state.
                    current = receipt_scope()

            current = stamp(a, op)
            session_check()
            if binary:
                data["body"] = _Upload(self.rfile, n, session_check)
            login = sha(token.encode()) if self.server.gateway is None else None
            binding = a._session_check.set(session_check)
            drive_binding = a.drive.login.set(login)
            try:
                if workspaces is not None and opening:
                    result = session.public()
                elif workspaces is not None and op in (
                    "workspace.jobs",
                    "workspace.read",
                ):
                    if workspaces.reads is None:
                        fail(404)
                    result = workspaces.reads.dispatch(session, bearer, op, data)
                else:
                    result = dispatch(a, actor, op, data, self.server.sink, login=login)
            finally:
                a.drive.login.reset(drive_binding)
                a._session_check.reset(binding)

            stock_output = _stock_output(op, result)
            delivery_output = _delivery_output(op, result)
            unchanged = result.unchanged if isinstance(result, Attachment) else None

            def guard():
                binding = a.drive.login.set(login)
                try:
                    recheck()
                finally:
                    a.drive.login.reset(binding)

            def recheck():
                nonlocal unchanged, current
                with a.cv:
                    session_check()
                    if op == "workspace.jobs":
                        if workspaces.reads.jobs(session) != result:
                            fail(409, "Approved reads changed")
                        return
                    if op == "workspace.read":
                        workspaces.reads.guard(session, result)
                        return
                    if op == "workspace.open":
                        return
                    if (
                        op in ("workday.get", "workday.trace")
                        and data.get("return_at") is not None
                        and data["return_at"] <= a.now()
                    ):
                        fail(409, "Return time passed")
                    if op == "contact.preview" and result["expires"] <= a.now():
                        fail(409, "Contact period passed")
                    if isinstance(result, Checked):
                        a.erp.guard(actor, login, result)
                    if isinstance(result, Observation):
                        guard_observation(a, actor, result)
                    if isinstance(result, Attachment):
                        # This shortcut lives only for this response. Every
                        # write or deadline forces selection from live state.
                        if (
                            unchanged is not None
                            and a.db.total_changes == unchanged[0]
                            and a.now() < unchanged[1]
                        ):
                            return
                        # Recheck the selected version, principal, policy epoch
                        # and task basis. Other employees can keep working.
                        selected = (
                            a.attachment(actor, **data)
                            if op == "download"
                            else a.workspace_attachment(actor, data["item"])
                        )
                        if selected != result:
                            fail(409, "File authority changed")
                        unchanged = selected.unchanged
                    elif stock_output or delivery_output or receipt_scope() != current:
                        # A long poll may have waited across many commits.
                        # Only release the exact view still visible to this
                        # session. A co-worker's unrelated commit is silent.
                        if op in ("record.merge.plan", "record.merge.create"):
                            current = stamp(a, op)
                            plan = op == "record.merge.plan"
                            _, linked = office_merge.recheck(
                                a,
                                actor,
                                data["doc"],
                                data["draft"],
                                result["pin"] if plan else data["pin"],
                            )
                            expected = (
                                result.get("candidate") if plan else result["draft"]
                            )
                            if (linked["id"] if linked else None) != expected:
                                fail(409, "Submitted branch changed")
                            if current == stamp(a, op):
                                return
                        if op in ("space.drafts.plan", "space.drafts.create"):
                            current = stamp(a, op)
                            office_drafts.recheck(
                                a, actor, data["entries"], result["pin"]
                            )
                            if current == stamp(a, op):
                                return
                        if op in GRAPH_READS or (op == "handover" and delivery_output):
                            # A plan can keep its revision when a named contact
                            # withdraws. Compare every visible byte, not just
                            # the workday revision or publication digest.
                            current = stamp(a, op)
                            fresh = dispatch(
                                a, actor, op, data, self.server.sink, login=login
                            )
                            session_check()
                            if encode(fresh) == encode(result) and current == stamp(
                                a, op
                            ):
                                return
                        if op in ("briefing", "workday.get"):
                            current = stamp(a, op)
                            fresh = (
                                a.briefing(actor)
                                if op == "briefing"
                                else a.workday(actor, **data)
                            )
                            if fresh["revision"] == result[
                                "revision"
                            ] and current == stamp(a, op):
                                return
                        fail(409, "Authority changed; refresh")

            if isinstance(result, Attachment):
                with a.store.verified(result.digest, result.size) as chunks:
                    return self.send_parts(
                        200, chunks, result.size, "application/octet-stream", guard
                    )
            if isinstance(result, (Observation, Checked)):
                return self.send_body(200, encode(result.body).encode(), guard=guard)
            if isinstance(result, bytes):
                return self.send_body(200, result, "application/octet-stream", guard)
            return self.send_body(200, encode(result).encode(), guard=guard)
        except Rejected as e:
            self.send_body(e.status, encode({"error": str(e)}).encode())
        except (
            ValueError,
            TypeError,
            KeyError,
            UnicodeError,
            OverflowError,
            RecursionError,
        ):
            self.send_body(400, b'{"error":"Invalid request"}')
        except (BrokenPipeError, ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            self.send_body(503, b'{"error":"Service unavailable"}')

    do_GET = serve
    do_POST = serve


def serve_api(server, *, revocations=None):
    """CLI owner only. Finish accepted requests before closing the ledger."""
    stopping = False

    def request_stop(*_):
        # Never throw from Thread.start(). A worker can already have returned
        # its semaphore slot while the accepting thread is still inside start.
        nonlocal stopping
        stopping = True

    from contextlib import nullcontext

    previous = {}
    sync = server.workspaces.sync if server.workspaces else None
    try:
        with server, sync.watch() if sync else nullcontext():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, request_stop)
            if isinstance(server.app, Office):
                server.app.enable_preparation()
            server.timeout = 0.1
            print(
                f"Prytaneia API http://127.0.0.1:{server.server_port}/api/", flush=True
            )
            if revocations is not None:
                import selectors
                from office_revocation import receive

                if server.workspaces is None:
                    raise ValueError("Private notices require enterprise sessions")
                # A notice already waiting at admission takes precedence.
                with selectors.DefaultSelector() as waiting:
                    waiting.register(revocations, selectors.EVENT_READ)
                    waiting.register(server, selectors.EVENT_READ)
                    while not stopping:
                        ready = waiting.select(0.1)
                        if any(k.fileobj is revocations for k, _ in ready):
                            receive(revocations, server.workspaces)
                        elif ready:
                            server.handle_request()
            else:
                while not stopping:
                    server.handle_request()
    finally:
        if (revocations is not None or sync) and server.workspaces is not None:
            server.workspaces.fence()
        # The listener is closed. Account for every admitted handler before
        # closing SQLite. ThreadingMixIn may otherwise join a thread whose
        # start failed. Failed admissions return their slot synchronously.
        try:
            for _ in range(server.connection_limit):
                server.net_slots.acquire()
            server.net_slots.release(server.connection_limit)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def demo_seed(a):
    people = ["alice", "ben", "cara", "dan", "eli", "faye", "gia", "hui", "ian", "jo"]
    return a.seed(
        people,
        {"atlas": people[:6], "birch": people[4:]},
        [("buyers", "atlas", people[1:4]), ("editors", "birch", people[6:9])],
    )


def _operator_json(path, limit=128 << 10):
    with regular(path) as f:
        source = f.read(limit + 1)
    if len(source) > limit:
        fail(413, "Operator file too large")
    return json.loads(source.decode("utf-8"), object_pairs_hook=_unique)


def _staff_args(sub):
    for name in ("staff-current", "staff-plan", "staff-apply"):
        parser = sub.add_parser(name)
        parser.add_argument("--data", type=Path, required=True)
        if name == "staff-current":
            parser.add_argument("--actor", required=True)
        else:
            parser.add_argument("--file", type=Path, required=True)
        if name == "staff-apply":
            parser.add_argument("--pin", required=True)
            parser.add_argument("--nonce", required=True)


def _staff(a, args):
    operator = "local-operator"
    if args.cmd == "staff-current":
        return a.staff.current(operator, args.actor)
    rows = _operator_json(args.file)
    if args.cmd == "staff-plan":
        return a.staff.preview(operator, rows)
    return a.staff.apply(operator, rows, args.pin, args.nonce)


def _intake_args(sub):
    for name in ("capacity", "plan-import", "apply-import", "import-status"):
        parser = sub.add_parser(name)
        parser.add_argument("--data", required=True, type=Path)
        if name == "capacity":
            parser.add_argument("--expect-bytes", type=int)
            parser.add_argument("--limit-bytes", type=int)
            parser.add_argument("--nonce")
            continue
        parser.add_argument("--actor", required=True)
        if name != "import-status":
            parser.add_argument("--approved-root", required=True, type=Path)
        if name == "plan-import":
            parser.add_argument("--selection", required=True, type=Path)
            parser.add_argument("--out", required=True, type=Path)
        else:
            parser.add_argument("--pin", required=True)
            parser.add_argument("--nonce", required=True)
            if name == "apply-import":
                parser.add_argument("--plan", required=True, type=Path)


def _intake(a, args):
    if args.cmd == "capacity":
        if all(x is None for x in (args.limit_bytes, args.expect_bytes, args.nonce)):
            return office_intake.capacity(a)
        return office_intake.set_capacity(
            a, args.expect_bytes, args.limit_bytes, args.nonce
        )
    if args.cmd == "plan-import":
        selection = _operator_json(args.selection)
        if not isinstance(selection, dict) or set(selection) != {"files"}:
            fail(400, "Expected an explicit file selection")
        result = office_intake.preview(
            a, args.actor, args.approved_root, selection["files"]
        )
        if args.out.resolve().is_relative_to(a.store.root.resolve()):
            fail(400, "Save the plan outside the service")
        # Never overwrite a plan, source or link. Save names only in the operator file.
        with os.fdopen(
            os.open(
                args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            ),
            "wb",
        ) as f:
            f.write(encode(result.pop("plan")).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        return result
    if args.cmd == "apply-import":
        return office_intake.apply_import(
            a,
            args.actor,
            args.approved_root,
            _operator_json(args.plan),
            args.pin,
            args.nonce,
        )
    return office_intake.import_status(a, args.actor, args.pin, args.nonce)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    _intake_args(sub)
    _staff_args(sub)
    for name in ("init-demo", "serve", "backup", "gc", "inventory", "import", "rotate"):
        r = sub.add_parser(name)
        r.add_argument("--data", required=True, type=Path)
        if name == "init-demo":
            r.add_argument("--tokens", required=True, type=Path)
        if name == "rotate":
            r.add_argument("--actor", required=True)
            r.add_argument("--tokens", required=True, type=Path)
        if name == "serve":
            r.add_argument("--port", type=int, default=8788)
            r.add_argument(
                "--model",
                choices=("reference", "off", "native", "http", *PROFILES),
                type=model_argument,
                help="Default: glimmer for the Codex harness, otherwise reference",
            )
            r.add_argument(
                "--harness",
                choices=("direct", "codex"),
                default="direct",
                help="Use an isolated Codex turn with a reviewed local model",
            )
            r.add_argument(
                "--codex-bin", type=Path, help="Absolute path to the pinned Codex CLI"
            )
            auth = r.add_mutually_exclusive_group()
            auth.add_argument("--gateway-key", type=Path)
            auth.add_argument(
                "--enterprise", type=Path, help="Private workspace issuer configuration"
            )
            r.add_argument(
                "--revocation-fd", type=int, help="Inherited private revocation socket"
            )
            r.add_argument("--weights", type=Path)
            r.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
            r.add_argument("--served-model", type=model_argument)
            r.add_argument("--context", type=int, default=argparse.SUPPRESS)
            r.add_argument("--output-budget", type=int, default=argparse.SUPPRESS)
            r.add_argument(
                "--http-synthetic-only",
                action="store_true",
                help="Acknowledges operator-only synthetic endpoint and data",
            )
            r.add_argument("--enable-local-effect-fixture", action="store_true")
        if name == "backup":
            r.add_argument("--out", required=True, type=Path)
        if name in ("import", "inventory"):
            for arg in ("approved-root", "name"):
                r.add_argument("--" + arg, required=True)
        if name == "import":
            for arg in ("actor", "nonce", "manifest"):
                r.add_argument("--" + arg, required=True)
    sync = sub.add_parser(
        "sync-withdrawals",
        help="Catch up one batch of owner withdrawals without serving requests",
    )
    sync.add_argument("--data", required=True, type=Path)
    sync.add_argument("--enterprise", required=True, type=Path)
    policy = sub.add_parser(
        "configure-release", help="Bind a new document to trusted local rules"
    )
    policy.add_argument("--data", required=True, type=Path)
    policy.add_argument("--plan", required=True, type=Path)
    for name in ("restore", "unfence"):
        r = sub.add_parser(name)
        r.add_argument("--snapshot", required=True, type=Path)
        r.add_argument("--data", required=True, type=Path)
        r.add_argument("--pin", required=True)
    args = p.parse_args()
    if getattr(args, "revocation_fd", None) is not None:
        if not args.enterprise or args.revocation_fd < 3:
            p.error("A supervisor descriptor requires --enterprise and fd >= 3")
        os.set_inheritable(args.revocation_fd, False)
    intake = args.cmd in ("capacity", "plan-import", "apply-import", "import-status")
    staff = args.cmd.startswith("staff-")
    if (staff or intake or args.cmd == "sync-withdrawals") and not (
        args.data / "ledger.sqlite"
    ).is_file():
        p.error("An existing ledger is required")
    if args.cmd == "configure-release":
        with regular(args.plan) as f:
            raw = f.read(65537)
        if len(raw) > 65536:
            p.error("Oversized release plan")
        plan = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(plan, dict) or set(plan) - {"reusable", "checks"} != {
            "doc",
            "purpose",
            "inputs",
            "reviewers",
            "recipients",
            "entities",
            "nonce",
        }:
            p.error("Invalid release plan fields")
        if "checks" in plan and not isinstance(plan["checks"], list):
            p.error("Omit checks or supply a list")
        if not (args.data / "ledger.sqlite").is_file():
            p.error("An existing ledger is required")
    if args.cmd == "restore":
        return print(restore(args.snapshot, args.data, args.pin))
    if args.cmd == "unfence":
        return release_restore(args.data, args.snapshot, args.pin)
    codex = getattr(args, "harness", "direct") == "codex"
    if args.cmd == "serve" and args.model is None:
        args.model = DEFAULT_PROFILE.key if codex else "reference"
    if codex and (args.model not in PROFILES or not args.codex_bin):
        p.error("Codex requires a reviewed local profile and --codex-bin")
    if not codex and getattr(args, "codex_bin", None) is not None:
        p.error("--codex-bin requires --harness codex")
    engine = None
    if args.cmd == "sync-withdrawals" or getattr(args, "model", None) == "off":
        engine = Offline()
    if getattr(args, "model", None) == "native":
        from office_compute import ProcessEngine
        from office_resident import SupervisedResident

        if not args.weights:
            p.error("Native requires a verified staged weight directory")
        engine = SupervisedResident(
            lambda: ProcessEngine(
                "native",
                str(args.weights),
                dict(
                    context=getattr(args, "context", 2048),
                    output_budget=getattr(args, "output_budget", 192),
                ),
                startup=150,
            )
        )
    if getattr(args, "model", None) in PROFILES:
        if not args.http_synthetic_only:
            p.error(
                "Local profiles require --http-synthetic-only and a synthetic store"
            )
        if (
            args.served_model is not None
            or args.weights is not None
            or hasattr(args, "context")
            or hasattr(args, "output_budget")
        ):
            p.error(
                "Local profiles use a fixed model, revision and generation settings"
            )
        try:
            if codex:
                from office_codex import CodexChat

                engine = CodexChat(args.base_url, args.model, args.codex_bin)
            else:
                engine = ProfileChat(args.base_url, args.model)
        except ValueError as exc:
            p.error(str(exc))
    if getattr(args, "model", None) == "http":
        from inference import LocalChat

        if not args.served_model or not args.http_synthetic_only:
            p.error(
                "HTTP requires an operator-approved synthetic-only fixture and explicit served model ID"
            )
        engine = LocalChat(args.base_url, args.served_model)
    a = Office(args.data, engine, workers=2 if args.cmd == "serve" else 0)
    try:
        if args.cmd == "sync-withdrawals":
            from office_withdrawals import sync_offline

            try:
                status = sync_offline(a, args.enterprise)
            except (OSError, Rejected, ValueError):
                p.error("Cannot confirm current revocations")
            print(encode(status))
            if not status["complete"]:
                raise SystemExit(3)
        elif intake or staff:
            try:
                print(encode(_staff(a, args) if staff else _intake(a, args)))
            except Rejected as exc:
                p.error(str(exc))
            except (OSError, ValueError, RecursionError):
                p.error("Check the private paths, available space and operator files")
        elif args.cmd == "init-demo":
            with os.fdopen(
                os.open(
                    args.tokens,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                ),
                "w",
            ) as f:
                json.dump(demo_seed(a), f)
            print("Created ten synthetic identities in a private operator file.")
        elif args.cmd == "configure-release":
            print(encode(a.configure_release("local-operator", **plan)))
        elif args.cmd == "rotate":
            with os.fdopen(
                os.open(
                    args.tokens,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                ),
                "w",
            ) as f:
                json.dump({args.actor: a.rotate_token(args.actor)}, f)
        elif args.cmd == "serve":
            sink = (
                LocalFixtureSink(args.data / "fixture-sink")
                if args.enable_local_effect_fixture
                else None
            )
            gateway = None
            if args.gateway_key:
                from office_security import Gateway

                with regular(args.gateway_key) as f:
                    if os.fstat(f.fileno()).st_mode & 0o077:
                        raise ValueError("Private gateway key file required")
                    secret = f.read(129)
                    if len(secret) > 128:
                        raise ValueError("Invalid gateway key")
                    gateway = Gateway(secret)
            workspaces = None
            if args.enterprise:
                from office_identity import Issuer, Workspaces

                workspaces = Workspaces(a, Issuer.load(args.enterprise))
            from contextlib import nullcontext
            from office_revocation import private_channel

            notices = (
                private_channel(args.revocation_fd)
                if args.revocation_fd is not None
                else nullcontext()
            )
            with notices as channel:
                serve_api(
                    Server(args.port, a, sink, gateway, workspaces=workspaces),
                    revocations=channel,
                )
        elif args.cmd == "backup":
            print(backup(a, args.out))
        elif args.cmd == "gc":
            print(
                encode(
                    {
                        "expired_drive_grants": a.drive.expire(),
                        "expired_workspace": a.clean_workspace(),
                        "orphans": a.collect_orphans(),
                    }
                )
            )
        elif args.cmd == "inventory":
            print(encode(a.inventory(args.approved_root, args.name)))
        elif args.cmd == "import":
            manifest = _operator_json(args.manifest, 8192)
            if not isinstance(manifest, dict):
                p.error("A file inventory is required")
            print(
                encode(
                    a.import_fixture(
                        args.actor, args.approved_root, args.name, args.nonce, manifest
                    )
                )
            )
    finally:
        a.stop()
        if hasattr(engine, "close"):
            engine.close()


if __name__ == "__main__":
    main()
