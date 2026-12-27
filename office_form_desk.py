"""Personal templates, source-checked working copies and query-only receipts.

Installed only on a lab Team. The private namespace is not a shared document, publication,
tool available to model output, or ERP endpoint. All source hooks here are local snapshots.
"""

import base64
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from contextlib import ExitStack
from contextvars import ContextVar
import json
import re

from central import encode, ident, Rejected
from office_files import fail, key
from office_storage import Attachment
from office_intake import _basename
from office_library import COMPANIES, exact, project_role, team
from office_form_parts import Review, need, MAX_BYTES
import office_forms as form

MUTATIONS = frozenset(
    (
        "form.register",
        "form.fill",
        "form.batch",
        "form.schedule",
        "form.wake",
        "form.stop",
    )
)
LEDGER = "forms.personal.v1"


@dataclass(frozen=True)
class Scope:
    actor: str
    project: str
    company: str
    role: str
    audience: str


def _original(msg):
    name = _basename(msg["name"])
    ext = name.rsplit(".", 1)[-1].lower()
    need(
        ext in ("xlsx", "docx") and len(name.encode()) <= 180 and len(name) <= 118,
        "manual_review",
    )
    body = msg["body"]
    need(type(body) is str and 0 < len(body) <= ((MAX_BYTES + 2) // 3) * 4)
    try:
        raw = base64.b64decode(body, validate=True)
    except ValueError as exc:
        raise Review() from exc
    need(len(raw) <= MAX_BYTES and base64.b64encode(raw).decode() == body)
    return name, raw, ext


def _record(row):
    if not row:
        fail(404)
    return dict(
        id=row["id"],
        kind=row["kind"],
        blob=row["blob"],
        size=row["size"],
        at=row["at"],
        **json.loads(row["meta"]),
    )


def _validate(msg):
    op = msg["op"]
    if op == "form.register":
        exact(msg, "op", "nonce", "name", "body", "digest", "choice", "prior")
    elif op == "form.stop" or op == "form.wake":
        exact(msg, "op", "nonce", "schedule")
        ident(msg["schedule"])
    elif op == "form.batch":
        exact(msg, "op", "nonce", "items")
        if type(msg["items"]) is not list or not 1 <= len(msg["items"]) <= 8:
            fail(400)
    else:
        exact(msg, "op", "nonce", "item")
    for item in msg.get("items", [msg["item"]] if "item" in msg else []):
        exact(item, "template", "quantity", "input")
        ident(item["template"])
        src = item["input"]
        if type(src) is not dict:
            fail(400)
        if src.get("kind") == "manual":
            exact(src, "kind", "customer", "price")
        elif src.get("kind") == "erp":
            exact(src, "kind", "pin")
            if type(src["pin"]) is not str or not re.fullmatch(
                "[0-9a-f]{64}", src["pin"]
            ):
                fail(400)
        else:
            fail(400)


class Forms:
    def __init__(self, broker, provider=None, plugins=None):
        self.broker = broker
        self.a = a = broker.spaces.app
        self.provider = provider
        self.plugins = plugins
        self._artifacts = ContextVar("form_artifacts")
        with a.tx():
            a.db.execute("""CREATE TABLE IF NOT EXISTS form_v1(
              id TEXT PRIMARY KEY, actor TEXT NOT NULL, audience TEXT NOT NULL, at REAL NOT NULL,
              kind TEXT NOT NULL, blob TEXT, size INTEGER NOT NULL, meta TEXT NOT NULL)""")
            a.db.execute(
                "CREATE INDEX IF NOT EXISTS form_v1_owner ON form_v1(actor,audience,kind)"
            )

    def scope(self, session):
        actor = self.broker.spaces.require(session)
        a = self.a
        roles = []
        for project in COMPANIES:
            if a.one(
                "SELECT 1 FROM members WHERE person=? AND project=?", (actor, project)
            ):
                roles.append((project, project_role(a, actor, project)))
        if len(roles) != 1:
            fail(404)
        project, role = roles[0]
        audience = form.checksum(
            [
                actor,
                session.revision,
                project,
                role,
                a._route_epoch(actor, team(project, role)),
            ]
        )
        return Scope(actor, project, COMPANIES[project], role, audience)

    def _link(self, session, scope):
        links = self.broker.links
        need(links and self.provider, "unknown_not_clear")
        try:
            serial, digest, employee = links._authorized(session)
        except OSError as exc:
            raise Review("unknown_not_clear") from exc
        except Rejected as exc:
            if exc.status == 401:
                raise
            raise Review("deny_and_hide") from exc
        need(employee.company == scope.company, "deny_and_hide")
        return serial, digest

    def fact(self, session, scope):
        auth = self._link(session, scope)
        return self.provider.current(scope, auth, self.a.now())

    def _connected(self, session, scope, sales):
        if not self.broker.links or not self.provider:
            return {"status": "unknown_not_clear", "reason": "not_installed"}
        status = self.broker.links.status(session)["state"]
        if status != "linked":
            return {"status": "unknown_not_clear", "reason": status}
        try:
            projection, fence = self.broker.links.query(session, {"op": "connection"})
            with self.a.cv:
                self.broker.links.guard(session, fence)
                auth = self._link(session, scope)
                need(projection["company"] == scope.company, "deny_and_hide")
                return self._evidence(scope, auth, sales)
        except (OSError, Rejected, KeyError) as exc:
            if isinstance(exc, Rejected) and exc.status == 401:
                raise
            return {"status": "unknown_not_clear", "reason": "unverified"}

    def _evidence(self, scope, auth, sales):
        if sales:
            return self.provider.sales(scope, auth, self.a.now())
        return self.provider.current(scope, auth, self.a.now()).public()

    def _rows(self, scope, kind):
        return [
            _record(r)
            for r in self.a.db.execute(
                "SELECT * FROM form_v1 WHERE actor=? AND audience=? AND kind=? ORDER BY rowid DESC",
                (scope.actor, scope.audience, kind),
            )
        ]

    def _get(self, scope, item, kind):
        return _record(
            self.a.one(
                "SELECT * FROM form_v1 WHERE id=? AND actor=? AND audience=? AND kind=?",
                (ident(item), scope.actor, scope.audience, kind),
            )
        )

    def _put(self, scope, kind, meta, data=None):
        a = self.a
        if (
            a.one(
                "SELECT COUNT(*) FROM form_v1 WHERE actor=? AND audience=? AND kind=?",
                (scope.actor, scope.audience, kind),
            )[0]
            >= 512
        ):
            fail(413)
        ident_ = key()
        digest, size = None, 0
        if data:
            # Hold the writer and staged blobs through commit. A failed final
            # permission check drops new objects, never existing shared bytes.
            stack = self._artifacts.get()
            staged = stack.enter_context(a.store.stage(BytesIO(data)))
            digest, size = stack.enter_context(a._link_staged(staged))
        a.db.execute(
            "INSERT INTO form_v1 VALUES(?,?,?,?,?,?,?,?)",
            (
                ident_,
                scope.actor,
                scope.audience,
                a.now(),
                kind,
                digest,
                size,
                encode(meta),
            ),
        )
        a.event("form-" + kind, ident_, scope.actor)
        return ident_

    def _register(self, scope, msg):
        name, raw, ext = _original(msg)
        profile = form.mapping(raw, msg["choice"], msg["digest"], kind=ext)
        prior = msg["prior"]
        existing = self._rows(scope, "template")
        if prior is not None:
            ancestor = self._get(scope, prior, "template")
            family = ancestor["family"]
            latest = next(x for x in existing if x["family"] == family)
            if latest["id"] != prior:
                fail(409)
            number = latest["number"] + 1
        else:
            family = key()
            number = 1
        for row in existing:
            if row["profile"]["version"] == profile["version"] and (
                not prior or row["family"] == family
            ):
                return dict(status="registered", id=row["id"], number=row["number"])
        ref = self._put(
            scope,
            "template",
            dict(profile=profile, name=name, family=family, number=number, prior=prior),
            raw,
        )
        return dict(status="registered", id=ref, number=number)

    def _basis(self, session, scope, item):
        source = item["input"]
        if source["kind"] == "erp":
            fact = self.fact(session, scope)
            need(source["pin"] == fact.proof, "revalidate")
            return fact.basis, fact.stamp()
        customer = source["customer"]
        need(type(customer) is str, "ask_customer")
        basis = form.Basis(
            scope.actor,
            scope.company,
            scope.audience,
            form.PURPOSE,
            "personal-" + form.checksum(customer),
            customer,
            "kg",
            source["price"],
            "manual-" + form.checksum(source)[:16],
            scope.audience,
            self.a.now() + 365 * 86400,
        )
        return basis, None

    def _review(self, session, scope, item):
        row = self._get(scope, item["template"], "template")
        source, stamp = self._basis(session, scope, item)
        env = dict(
            actor=scope.actor,
            company=scope.company,
            audience=scope.audience,
            now=self.a.now(),
        )
        source.check(**env)
        proposal = form.intent(item["quantity"], source.price)
        form.values_for(proposal, source, **env)
        return row, source, stamp, proposal, env

    def _fill(self, session, scope, item, period=None):
        row, source, stamp, proposal, env = self._review(session, scope, item)
        raw = self.a.store.read(row["blob"])
        data, result = form.prepare(raw, row["profile"], proposal, source, **env)
        name = (
            row["name"].rsplit(".", 1)[0]
            + "-个人副本-"
            + result["day"]
            + "."
            + row["profile"]["kind"]
        )
        ref = self._put(
            scope,
            "draft",
            dict(
                name=name,
                template=row["id"],
                report=result,
                basis=stamp,
                period=period,
                origin=row["blob"],
                quantity=item["quantity"],
            ),
            data,
        )
        return dict(status=result["status"], id=ref)

    def _stopped(self, scope):
        return {r["schedule"] for r in self._rows(scope, "stopped")}

    def _schedule(self, session, scope, item):
        row, basis, stamp, proposal, env = self._review(session, scope, item)
        ident_ = form.checksum([scope.audience, item, "month_end", basis.party])
        stopped = self._stopped(scope)
        for s in self._rows(scope, "schedule"):
            if s["pin"] == ident_ and s["id"] not in stopped:
                return dict(status="scheduled", id=s["id"])
        ref = self._put(
            scope,
            "schedule",
            dict(template=row["id"], item=item, basis=stamp, pin=ident_),
        )
        return dict(status="scheduled", id=ref)

    def _wake(self, session, scope, schedule):
        job = self._get(scope, schedule, "schedule")
        need(job["id"] not in self._stopped(scope), "stopped")
        today = date.fromisoformat(form.at_day(self.a.now()))
        need(today.day == monthrange(today.year, today.month)[1], "not_due")
        self._current(session, scope, job)
        period = form.checksum(
            [scope.audience, job["id"], job["pin"], today.strftime("%Y-%m")]
        )
        existing = [r for r in self._rows(scope, "draft") if r.get("period") == period]
        if existing:
            self._current(session, scope, existing[0])
            return dict(status="verified_private_draft", id=existing[0]["id"])
        return self._fill(session, scope, job["item"], period)

    def _current(self, session, scope, row):
        if row.get("basis"):
            self.fact(session, scope).compare(row["basis"], self.a.now())
        if row["kind"] == "draft":
            need(row["report"]["through"] > self.a.now(), "revalidate")

    def asset(self, session, msg):
        exact(msg, "op", "item", "digest", "name")
        with self.a.cv:
            scope = self.scope(session)
            row = self._get(scope, msg["item"], "draft")
            if (msg["name"], msg["digest"]) != (row["name"], row["blob"]):
                fail(409)
            try:
                self._current(session, scope, row)
            except Review:
                fail(409)
            return Attachment(row["blob"], row["size"])

    def _card(self, session, scope, row):
        try:
            self._current(session, scope, row)
        except Review as exc:
            return dict(id=row["id"], at=row["at"], status=exc.code)
        if row["kind"] == "schedule":
            today = date.fromisoformat(form.at_day(self.a.now()))
            return dict(
                id=row["id"],
                at=row["at"],
                template=row["template"],
                status="scheduled",
                quantity=row["item"]["quantity"],
                due=today.day == monthrange(today.year, today.month)[1],
            )
        info = row["report"]
        return dict(
            id=row["id"],
            name=row["name"],
            at=row["at"],
            template=row["template"],
            status=info["status"],
            amount=info["inputs"][-1]["value"],
            source=info["source"],
            period=bool(row["period"]),
            day=info["day"],
        )

    def _view(self, session, scope, op, msg):
        if op == "form.list":
            exact(msg, "op")
            templates = self._rows(scope, "template")
            stopped = self._stopped(scope)
            return dict(
                status="ready",
                company=scope.company,
                role=scope.role,
                today=form.at_day(self.a.now()),
                templates=[
                    dict(
                        id=t["id"],
                        name=t["name"],
                        number=t["number"],
                        kind=t["profile"]["kind"],
                        prior=t["prior"],
                        version=t["profile"]["version"],
                        digest=t["blob"],
                        family=t["family"],
                        choice=t["profile"]["choice"],
                        flags=t["profile"]["meta"]["flags"],
                    )
                    for t in templates
                ],
                drafts=[
                    self._card(session, scope, r) for r in self._rows(scope, "draft")
                ],
                schedules=[
                    self._card(session, scope, r)
                    for r in self._rows(scope, "schedule")
                    if r["id"] not in stopped
                ],
            )
        if op == "form.inspect":
            exact(msg, "op", "item")
            row = self._get(scope, msg["item"], "draft")
            self._current(session, scope, row)
            return dict(
                row["report"],
                name=row["name"],
                id=row["id"],
                template=row["template"],
                digest=row["blob"],
                original=row["origin"],
                size=row["size"],
            )
        if op == "form.neutral":
            exact(msg, "op", "template")
            row = self._get(scope, msg["template"], "template")
            return dict(status="rule_only", rule=form.neutral(row["profile"]))
        if op == "form.receipt":
            exact(msg, "op", "nonce")
            result = self.a.one(
                "SELECT reply FROM receipts WHERE actor=? AND op=? AND nonce=?",
                (scope.actor, LEDGER, ident(msg["nonce"])),
            )
            if result:
                saved = json.loads(result[0])
                if saved["audience"] == scope.audience:
                    return saved["result"]
            return dict(status="unknown")
        fail(404)

    def _action(self, session, scope, msg):
        op = msg["op"]
        if op == "form.register":
            return self._register(scope, msg)
        if op == "form.wake":
            return self._wake(session, scope, msg["schedule"])
        if op == "form.stop":
            job = self._get(scope, msg["schedule"], "schedule")
            if job["id"] not in self._stopped(scope):
                self._put(scope, "stopped", dict(schedule=job["id"]))
            return dict(status="stopped", id=job["id"])
        if op == "form.fill":
            return self._fill(session, scope, msg["item"])
        if op == "form.schedule":
            return self._schedule(session, scope, msg["item"])
        if op == "form.batch":
            results = []
            for item in msg["items"]:
                try:
                    result = self._fill(session, scope, item)
                except Review as exc:
                    result = dict(status=exc.code)
                except Rejected as exc:
                    if exc.status not in (404,):
                        raise
                    result = dict(status="deny_and_hide")
                results.append(result)
            return dict(status="batch", items=results)
        fail(400)

    def _check_outputs(self, session, scope, result):
        # Original receipt IDs are safe to look up. Bytes and all previews require
        # current authority, even after an idempotent replay of a known request.
        for done in result.get("items", [result]):
            if done["status"] in ("verified_private_draft", "scheduled"):
                kind = (
                    "draft"
                    if done["status"] == "verified_private_draft"
                    else "schedule"
                )
                self._current(session, scope, self._get(scope, done["id"], kind))

    def _write(self, session, scope, msg):
        a = self.a
        _validate(msg)
        identity = dict(request=form.checksum(msg), audience=scope.audience)
        day = form.at_day(a.now())

        def check():
            if scope != self.scope(session) or day != form.at_day(a.now()):
                fail(409)
            self._check_outputs(session, scope, record["result"])

        def execute():
            try:
                result = self._action(session, scope, msg)
            except Review as exc:
                result = dict(status=exc.code)
            a.event("form-receipt", msg["nonce"], scope.actor)
            return dict(audience=scope.audience, result=result)

        with a.store.lock, ExitStack() as stack:
            token = self._artifacts.set(stack)
            try:
                with a.tx(check_source=check):
                    if scope != self.scope(session):
                        fail(409)
                    record = a.remember(
                        scope.actor, LEDGER, ident(msg["nonce"]), identity, execute
                    )
            finally:
                self._artifacts.reset(token)
        return record["result"]

    def handle(self, session, msg):
        op = msg["op"]
        a = self.a
        with a.cv:
            scope = self.scope(session)
        check = None
        try:
            if op == "form.file":
                with a.tx():
                    obj = self.asset(session, msg)
                    a.event("form-download-authorized", msg["item"], scope.actor)
                return obj, ("forms", (scope, None))
            if op == "form.scan":
                exact(msg, "op", "name", "body", "prior")
                name, raw, ext = _original(msg)
                summary = form.describe(raw, ext)
                info = dict(status="scanned", name=name, **summary)
                if msg["prior"] is not None:
                    with a.cv:
                        prev = self._get(scope, msg["prior"], "template")
                    detail = form.migration(prev["profile"], raw)
                    detail.pop("current")
                    info["migration"] = detail
            elif op in ("form.source", "form.sales"):
                exact(msg, "op")
                sales = op == "form.sales"
                info = self._connected(session, scope, sales)
                if info["status"] in ("pending", "settled", "verified_source"):
                    check = ("fact", sales, form.checksum(info))
            elif op in ("form.execute", "form.resolve"):
                if op == "form.execute":
                    exact(msg, "op", "action")
                    action = msg["action"]
                    if (
                        type(action) is not dict
                        or type(action.get("op")) is not str
                        or action["op"] not in MUTATIONS
                    ):
                        fail(400)
                    pin = form.checksum(action)
                    nonce = ident(action.get("nonce"))
                    try:
                        self._write(session, scope, action)
                    except Review as issue:
                        # A failed final check rolled the transaction back. Bind
                        # the denial to the original request so a lost reply can
                        # be resolved without submitting the file a second time.
                        reason = issue.code

                        def denied():
                            a.event("form-rejected", nonce, scope.actor)
                            return dict(
                                audience=scope.audience, result=dict(status=reason)
                            )

                        with a.tx():
                            if scope != self.scope(session):
                                fail(409)
                            a.remember(
                                scope.actor,
                                LEDGER,
                                nonce,
                                dict(request=pin, audience=scope.audience),
                                denied,
                            )
                else:
                    exact(msg, "op", "pin", "nonce")
                    pin, nonce = msg["pin"], msg["nonce"]
                    if type(pin) is not str or not re.fullmatch("[a-f0-9]{64}", pin):
                        fail(400)
                with a.cv:
                    _, known = a._receipt(
                        scope.actor,
                        LEDGER,
                        nonce,
                        dict(request=pin, audience=scope.audience),
                    )
                    info = (
                        dict(
                            id=nonce, pin=pin, status="recorded", result=known["result"]
                        )
                        if known
                        else dict(status="unknown")
                    )
            elif op in MUTATIONS:
                info = self._write(session, scope, msg)
            elif op.startswith("form.tool."):
                if not self.plugins:
                    fail(404)
                info, ticket = self.plugins.handle(session, msg, scope)
                check = ("tool", ticket, op)
            else:
                with a.cv:
                    info = self._view(session, scope, op, msg)
                if op in ("form.inspect", "form.list"):
                    check = ("view", msg, form.checksum(info))
        except Review as exc:
            info = dict(status=exc.code)
        return info, ("forms", (scope, check))

    def guard(self, session, fence):
        scope, check = fence
        with self.a.cv:
            if scope != self.scope(session):
                fail(409)
            if not check:
                return
            mode, data, digest = check
            try:
                if mode == "tool":
                    self.plugins.guard(session, scope, data)
                    return
                if mode == "fact":
                    now = self._evidence(scope, self._link(session, scope), data)
                else:
                    now = self._view(session, scope, data["op"], data)
                if form.checksum(now) != digest:
                    fail(409)
            except Review:
                fail(409)
