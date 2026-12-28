"""Durable employee preference, short-lived authority. No credentials in the ledger.

The owner supplies two independently verified records. No request field, chat
message, tool or model may assert a tenant, user, role, assignment or resource grant.
A requested ledger is a filter on the four independently authorized reads.
"""

from dataclasses import dataclass
from central import Rejected, ident
from office_files import fail
from office_library import (
    COMPANIES,
    _proof,
    digest,
    exact,
    project_role,
    receipt,
)


@dataclass(frozen=True, repr=False)
class Member:
    issuer: str
    tenant: str
    user: str
    person: str
    project: str
    generation: int
    expires: int
    verified: bool


@dataclass(frozen=True, repr=False)
class Employee:
    issuer: str
    tenant: str
    user: str
    person: str
    account: str
    company: str
    revision: int
    generation: int
    expires: int
    verified: bool


def _latest(a, actor):
    r = a.one(
        """SELECT id,kind,target FROM changes WHERE actor=?
        AND kind IN ('plugin-link','plugin-unlink') ORDER BY id DESC LIMIT 1""",
        (actor,),
    )
    if r is None:
        return 0, None
    return r[0], r[2] if r[1] == "plugin-link" else None


def _live(owner, now):
    return (
        owner
        and owner.verified is True
        and type(owner.expires) is int
        and now < owner.expires
        and type(owner.generation) is int
        and owner.generation >= 1
    )


class Links:
    """Owner.inspect is an in-memory check of current authenticated claims only."""

    def __init__(self, spaces, owner):
        self.spaces = spaces
        self.a = spaces.app
        self.owner = owner
        self.questions = {}
        self.sheets = {}

    def _basis(self, session):
        a = self.a
        actor = self.spaces.require(session)
        person, employee = self.owner.inspect(session)
        if not isinstance(person, Member) or not isinstance(employee, Employee):
            fail(403)
        if not _live(person, a.now()) or not _live(employee, a.now()):
            fail(403)
        if (
            person.issuer != self.owner.directory
            or employee.issuer != self.owner.erp
            or person.tenant != self.owner.tenant
            or person.tenant != employee.tenant
            or person.user != employee.user
            or person.person != actor
            or employee.person != actor
            or person.project not in COMPANIES
            or employee.company != COMPANIES[person.project]
            or type(employee.revision) is not int
            or employee.revision < 2
        ):
            fail(403)
        ident(person.user)
        ident(employee.account)
        role = project_role(a, actor, person.project)
        a._valid_until(min(person.expires, employee.expires))
        fingerprint = digest(
            [
                "erp.preference.v1",
                actor,
                session.revision,
                role,
                person.issuer,
                person.tenant,
                person.user,
                person.generation,
                person.project,
                employee.issuer,
                employee.account,
                employee.company,
                employee.generation,
                employee.revision,
            ]
        )
        return fingerprint, person, employee

    def status(self, session):
        with self.a.cv:
            actor = self.spaces.require(session)
            serial, link = _latest(self.a, actor)
            state, project = "unassigned", None
            try:
                key, person, employee = self._basis(session)
            except (OSError, TimeoutError):
                state = "offline"
            except Rejected:
                state = "unverified" if link else "unassigned"
            else:
                project = person.project
                if link is None:
                    state = "ready"
                else:
                    state = "linked" if key == link else "changed"
            return dict(
                state=state,
                project=project,
                linked=bool(link),
                change=serial,
                erp=self.owner.plugin,
                wecom=self.owner.wecom,
            )

    def plan(self, session, intent):
        exact(intent, "kind")
        actor = self.spaces.require(session)
        kind = intent["kind"]
        with self.a.cv:
            status = self.status(session)
            serial, before = _latest(self.a, actor)
            if kind == "link":
                if status["state"] != "ready" or before or not self.owner.plugin:
                    fail(409)
                key = self._basis(session)[0]
            elif kind == "unlink" and before:
                # Always allow a current employee to forget a link, even if
                # ERP has become unavailable or the company has changed.
                key = before
            else:
                fail(409)
            plan = dict(
                kind=kind,
                label="关联企业微信与 ERP" if kind == "link" else "解除 ERP 关联",
                company=status["project"],
                category="connection",
                entries=[],
                connection=status,
            )
            plan["pin"] = digest(["link/1", actor, session.login, key, serial, plan])
            return plan, key

    def commit(self, session, request):
        a = self.a
        actor = self.spaces.require(session)
        nonce, pin, intent = request["id"], request["pin"], request["intent"]
        with a.tx():
            self.spaces.require(session)
            prior = _proof(a, actor, nonce, pin)
            if not prior:
                plan, key = self.plan(session, intent)
                if pin != plan["pin"]:
                    fail(409)
                kind = plan["kind"]
                stamp = dict(kind=kind, key=nonce, pin=pin)
                a.remember(actor, "shelf.command", nonce, stamp, lambda: stamp)

                def save():
                    event = a.event("plugin-" + kind, key, actor)
                    return dict(event=event, state=kind)

                a.remember(actor, "shelf." + kind, nonce, [pin], save)
        return receipt(a, actor, nonce, pin)

    def _authorized(self, session):
        actor = self.spaces.require(session)
        serial, link = _latest(self.a, actor)
        if not link or not self.owner.plugin:
            fail(403)
        key, member, employee = self._basis(session)
        if key != link:
            fail(409)
        return serial, key, employee

    def question(self, session, request):
        """An opaque, single-use clarification is not an ERP access token."""
        import re
        import secrets
        from office_business_scope import Ask, Read, lookup

        tabular = request.get("tabular") is True
        exact(request, "op", "text", "reply", *(("tabular",) if tabular else ()))
        text, reply = request["text"], request["reply"]
        if (not isinstance(text, str) or not 0 < len(text) <= 180 or
                not isinstance(reply, str) or (reply and not re.fullmatch("[0-9a-f]{32}", reply))):
            fail(400)
        a = self.a
        with a.cv:
            serial, key, employee = self._authorized(session)
            now = a.now()
            boundary = (session.login, session.person, serial, key)
            self.questions = {ref: row for ref, row in self.questions.items() if row[0] > now}
            pending = ""
            if reply:
                old = self.questions.get(reply)
                if not old or old[1] != boundary:
                    fail(409, "Please ask again")
                pending = old[2]
                del self.questions[reply]
            intent = lookup(text, pending)
            end = min(session.expires, employee.expires, now + 180)
            if not isinstance(intent, Read):
                ref = None
                if isinstance(intent, Ask):
                    ref = secrets.token_hex(16)
                    if len(self.questions) >= 256:
                        self.questions.pop(next(iter(self.questions)))
                    self.questions[ref] = (end, boundary, intent.slot)
                    explanation = intent.question
                else:
                    explanation = intent or "请重新说明要查的业务、品名或完整单号。本次未取数。"
                def fresh():
                    if a.now() >= end or (ref and ref not in self.questions):
                        fail(409)
                return (dict(text=explanation, reply=ref, validUntil=end, source="guide"),
                        (serial, key, fresh))
        # Only an independently configured owner can resolve a typed read.
        # No lookup falls back to the model or uses the Desk team membership
        # as a substitute for current ERP roles.
        provider = getattr(self.owner, "employee_read", None)
        if not callable(provider):
            fail(503)
        value, check = provider(session, employee, intent)
        exact(value, "text", "validUntil", "source", *(("table",) if "table" in value else ()))
        value = dict(value)
        table = value.pop("table", None)
        body = value["text"]
        if (not callable(check) or value["source"] not in ("exercise", "erp")
                or not isinstance(body, str) or not body.strip() or len(body.encode()) > 2200
                or re.search(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", body)
                or type(value["validUntil"]) not in (float, int)
                or not a.now() < value["validUntil"] <= min(end, now + 60)):
            fail(409)
        if tabular and table is not None:
            from office_result_tables import compile_rows

            compiled = compile_rows(table, intent, now)
            if compiled["rows"]:
                ref = secrets.token_hex(16)
                with a.cv:
                    self.sheets = {k: s for k, s in self.sheets.items() if s[0] > a.now()}
                    if len(self.sheets) >= 256:
                        self.sheets.pop(next(iter(self.sheets)))
                    self.sheets[ref] = (value["validUntil"], boundary, now, intent,
                                        digest((compiled, value["source"], body)))
                value["sheet"] = dict(compiled, ref=ref)
        def fresh_answer():
            if a.now() >= value["validUntil"]:
                fail(409)
            check()
        fence = (serial, key, fresh_answer)
        with a.tx():
            self.guard(session, fence)
            a.event("plugin-employee-read", intent.kind + "/" + intent.coverage + "/" + key,
                    session.person)
        return dict(value, reply=None), fence


    def sheet(self, session, request):
        """Fresh authorization and exact reprojection on copy and export.
        The caller supplies neither rows nor paths or business identity.
        """
        from office_result_tables import compile_rows

        exact(request, "op", "ref", "operation")
        ref, method = request["ref"], request["operation"]
        if type(ref) is not str or len(ref) != 32 or method not in ("copy", "xlsx"):
            fail(400)
        a = self.a
        with a.cv:
            serial, key, employee = self._authorized(session)
            record = self.sheets.get(ref)
            if not record or record[1] != (session.login, session.person, serial, key):
                fail(409)
            until, _, now, intent, expected = record
            if a.now() >= until:
                self.sheets.pop(ref)
                fail(409)
        provider = getattr(self.owner, "employee_read", None)
        if not callable(provider):
            fail(503)
        result, check = provider(session, employee, intent)
        exact(result, "table", "source", "text", "validUntil")
        compiled = compile_rows(result["table"], intent, now)
        if (digest((compiled, result["source"], result["text"])) != expected
                or type(result["validUntil"]) not in (float, int)
                or not a.now() < result["validUntil"] <= min(session.expires, employee.expires, a.now() + 60)
                or not callable(check)):
            fail(409)

        def fresh():
            if a.now() >= min(until, result["validUntil"]) or self.sheets.get(ref) != record:
                fail(409)
            check()

        fence = (serial, key, fresh)
        with a.tx():
            self.guard(session, fence)
            a.event("plugin-employee-" + method, intent.kind + "/" + intent.coverage + "/" + key,
                    session.person)
        return dict(compiled, ref=ref), fence

    def query(self, session, request):
        exact(request, "op")
        with self.a.cv:
            serial, key, employee = self._authorized(session)
        # The host obtains a fresh read-only connection per use. The ERP
        # implementation checks the company, role and catalog again at invocation.
        projection, check = self.owner.read(session, employee)
        fence = (serial, key, check)
        with self.a.tx():
            self.guard(session, fence)
            self.a.event("plugin-context-read", key, session.person)
        return projection, fence

    def guard(self, session, fence):
        serial, key, check = fence
        with self.a.cv:
            current = self._authorized(session)
            if current[:2] != (serial, key):
                fail(409)
            check()
