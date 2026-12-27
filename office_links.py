"""Durable employee preference, short-lived authority. No credentials in the ledger.

The owner supplies two independently verified records. No request field, chat
message, tool or model may name a tenant, user, role, company, or resource.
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
