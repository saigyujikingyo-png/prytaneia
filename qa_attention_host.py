"""Ten fresh Office desks, real identities and approvals, entirely in process."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from central import encode
from office_attention_sources import (
    HOST,
    KINDS,
    OPTIONAL,
    PURPOSE,
    USE,
    Scope,
    fields,
    index,
)
from office_authority import Office, Offline
from office_files import key
from office_identity import Workspaces
from office_library import _receipt, team
from office_records import FORMAT
from office_resume import ZONE
from office_team import Team
from office_workflow import visible
from qa_team_vault import Issuer, TEAM
from qa_workweek import OP, apply
from test_office_workflow import choice, publish

D = datetime(2031, 3, 3, 9, tzinfo=ZONE)
START = int(D.timestamp())
A, B = "lib-jb", "lib-prk"
PEOPLE = dict(
    sales="qa",
    warehouse="clerk",
    buyer="buyer",
    planning="engineer",
    reviewer="planner",
    coordinator="manager",
    reader="viewer",
    finance="bookkeeper",
    sales_b="editor",
    warehouse_b="lead",
)
AUTHOR = dict(
    pack_order="qa", stock="clerk", supply="buyer", schedule="engineer", edit="qa"
)
SCOPES = tuple(Scope(person, A) for person in ("manager", "engineer"))
SOURCE = frozenset(KINDS)
FORMAL = frozenset(("warehouse", "take", "submit", "confirm", "return", "release"))


def provision(a):
    roles = {
        A: {
            "editor": ["qa", "clerk"],
            "reviewer": ["planner"],
            "reader": ["engineer", "viewer", "bookkeeper", "manager"],
        },
        B: {"editor": ["lead"], "reviewer": ["editor"], "reader": []},
    }
    groups = [(team(p, r), p, people) for p in roles for r, people in roles[p].items()]
    projects = {
        p: [actor for role in roles[p].values() for actor in role] for p in roles
    }
    projects[A].append("buyer")
    groups.append((team(A, PURPOSE), A, ["manager"]))
    a.seed(TEAM, projects, groups)
    rows = [a.staff.current(OP, actor) for actor in TEAM]
    for row in rows:
        del row["revision"]
    apply(a, rows, "attention-start")
    with a.tx():
        marker = dict(synthetic=True, start=START)
        a.remember(OP, HOST, "sandbox", marker, lambda: marker)
        a.event("lab-sandbox", HOST, OP)


class World:
    """This adapter is the fixture writer. The observer has no desk handle."""

    def __init__(self, path):
        self.path = path
        self.at = 0
        self.docs = {}
        self.sessions = {}
        self.readers = {}
        self.edition = 1
        self.ready_day = 2
        self.quantity = "120"
        self._open(False)

    def _open(self, resume):
        self.a = a = Office(
            self.path, Offline(), workers=0, clock=lambda: START + self.at
        )
        if not resume:
            provision(a)
        with a.cv:
            if _receipt(a, OP, HOST, "sandbox") != dict(synthetic=True, start=START):
                raise ValueError("Wrong replay ledger")
        self.issuer = Issuer(a)
        self.team = Team(Workspaces(a, self.issuer), participants=TEAM)
        if not resume:
            self.sales = publish(self, date=self.date(3), through=self.date(6))
            self.warehouse = publish(
                self, "仓库", date=self.date(2), through=self.date(6)
            )
            self.close_desks()

    @staticmethod
    def date(day):
        return (D.date() + timedelta(days=day)).isoformat()

    def session(self, actor):
        with self.a.cv:
            old = self.sessions.get(actor)
            if (
                not old
                or old.expires <= self.a.now()
                or self.a.staff.state(actor)["revision"] != old.revision
            ):
                tok = self.issuer.grant(actor)
                self.sessions[actor] = self.team.spaces.authenticate(tok, opening=True)
            return self.sessions[actor]

    def close_desks(self):
        for session in list(self.sessions.values()):
            if (
                session.expires > self.a.now()
                and self.a.staff.state(session.person)["revision"] == session.revision
            ):
                self.team.spaces.close(session)
        self.sessions.clear()

    def close(self):
        self.team.spaces.fence()
        self.a.stop()

    def restart(self):
        self.close()
        self.sessions.clear()
        self._open(True)

    def advance(self, at):
        if type(at) is not int or at < self.at:
            raise ValueError("Non-monotone clock")
        with self.a.cv:
            self.at = at
            self.a.cv.notify_all()

    @contextmanager
    def authenticated(self, actor):
        session = self.session(actor)

        def check(committing=False):
            self.team.spaces.require(session)

        check()
        binding = self.a._session_check.set(check)
        try:
            yield session
        finally:
            self.a._session_check.reset(binding)

    def apply(self, actor, intent):
        with self.authenticated(actor) as session:
            plan, fence = self.team.request(
                session, None, dict(op="plan", intent=intent)
            )
            self.team.guard(session, fence)
            request = dict(op="commit", id=key(), pin=plan["pin"], intent=intent)
            result, _ = self.team.request(session, None, request)
            if result["state"] != "confirmed":
                raise RuntimeError("Missing Office receipt")
            return result["entries"][0] if result["entries"] else None

    def grant(self, actor, active):
        row = self.a.staff.current(OP, actor)
        del row["revision"]
        group = team(A, PURPOSE)
        if active:
            row["teams"].append(group)
        else:
            row["teams"].remove(group)
        apply(self.a, [row], key())

    def business(self, event):
        kind = event["op"]
        if kind == "warehouse":
            if event["revision"] <= self.edition:
                return False
            if self.ready_day == event["ready_day"]:
                self.quantity = "120.0" if self.quantity == "120" else "120"
            self.ready_day = event["ready_day"]
            self.warehouse = publish(
                self,
                "仓库",
                self.warehouse,
                date=self.date(self.ready_day),
                through=self.date(6),
                quantity=self.quantity,
            )
            self.edition = event["revision"]
        elif kind in FORMAL:
            actor = PEOPLE[event["actor"]]
            with self.a.cv:
                (row,) = visible(self.a, actor, shared_only=True)["matters"]
            self.apply(
                actor,
                choice(row, kind, None if kind == "take" else "已核实两份当期原件"),
            )
        elif kind in SOURCE:
            return self.source(event)
        elif kind == "inject" and event["fault"] in ("revoke", "regrant_new_epoch"):
            self.grant("manager", False)
            if event["fault"] == "regrant_new_epoch":
                self.grant("manager", True)
        elif kind == "inject" and event["fault"] == "replace_stock":
            # Make the current purchase requirement fully available using
            # the current published order, even with different test inputs.
            (order,) = [
                info
                for (company, k, _), info in self.docs.items()
                if company == A and k == "pack_order"
            ]
            with self.authenticated("qa"):
                data = fields("pack_order", self.a.read("qa", order[0], order[1]))
            self.source(
                dict(
                    op="stock",
                    material=data["material"],
                    unit=data["unit"],
                    name=data["name"],
                    available=data["units"],
                )
            )
        elif kind == "handover":
            self.grant(PEOPLE[event["actor"]], False)
            self.grant(PEOPLE[event["to"]], True)
        elif kind == "open_desks":
            for actor in TEAM:
                self.session(actor)
        elif kind == "close_desks":
            self.close_desks()
        elif kind not in (
            "idle",
            "receipt_echo",
            "clock",
            "scan",
            "restart",
            "prior_receipt",
            "foreground",
            "settle",
            "inject",
        ):
            raise ValueError("Unsupported rehearsal event")
        return kind in FORMAL

    def source(self, event):
        """No dependency graph. Publish one independent, exact field record."""
        a, kind = self.a, event["op"]
        company = {"A": A, "B": B}[event.get("company", "A")]
        author, reviewer = (
            (AUTHOR[kind], "planner") if company == A else ("lead", "editor")
        )
        base = dict(unit="件", name="防潮内衬", task="primary")
        raw = {name: str(event.get(name, base.get(name, ""))) for name in KINDS[kind]}
        raw.update({n: event[n] for n in OPTIONAL.get(kind, ()) if n in event})
        payload = encode(dict(format=FORMAT, id=kind, fields=raw)).encode()
        record = fields(kind, payload)
        task, material = index(record)
        position = company, kind, (task or material)
        doc, head, previous = self.docs.get(position, (None, None, 0))
        revision = event.get("revision", previous + 1)
        if type(revision) is not int or revision <= 0:
            raise ValueError("Invalid revision")
        if revision <= previous:
            return False
        scope = event.get("scope", "shared")
        purpose = event.get("purpose", PURPOSE)
        audience = (
            ("coordinator", "planning") if company == A else ("sales_b", "warehouse_b")
        )
        readers = [PEOPLE[p] for p in event.get("readers", audience)]
        until = START + event.get("expires_at", self.at + 7 * 86400)
        approved = (
            scope == "shared" and until > a.now() and event.get("published", True)
        )
        with self.authenticated(author):
            if not doc:
                doc = a.create(author, company, "演练 " + kind, key())["doc"]
                for right in ("discover", "read", "publish"):
                    a.rule(author, doc, "p:" + reviewer, right, True, None, key())
            # Each version has its own use contract. Readers need both the
            # underlying document grant and the separately approved purpose.
            draft = a.draft(author, doc, BytesIO(payload), head, "synthetic", key())[
                "draft"
            ]
        if not event.get("published", True) or scope != "shared":
            return False
        if head and company == A:
            # Do not expose a restricted replacement through its parent's ACL.
            with self.authenticated(author):
                for person in self.readers.pop(doc, ()):
                    for right in ("discover", "read"):
                        a.rule(author, doc, "p:" + person, right, False, None, key())
        with self.authenticated(reviewer):
            a.review(reviewer, doc, draft, key())
            version = a.publish(reviewer, doc, draft, head, key())["version"]
        self.docs[position] = (doc, version, revision)
        if approved and company == A:
            # Grant only named readers. A second, independent role controls
            # the cross-document purpose and invalidates every old projection.
            with self.authenticated(author):
                self.readers[doc] = sorted(set(readers) - {author, reviewer})
                for person in self.readers[doc]:
                    for right in ("discover", "read"):
                        a.rule(author, doc, "p:" + person, right, True, until, key())
        if approved:
            # The release belongs to the operator's source inventory. The
            # attention reader and its sidecar never write to Office.
            with a.tx():
                v = a.version(reviewer, doc)
                if v["id"] != version or v["kind"] != "published":
                    raise RuntimeError("Publication changed")
                p = dict(
                    doc=doc,
                    version=version,
                    revision=revision,
                    company=company,
                    purpose=purpose,
                    scope=scope,
                    kind=kind,
                    readers=readers,
                    happened=START + event.get("happened_at", self.at),
                    known=START + event.get("known_at", self.at),
                    published=v["created"],
                    expires=until,
                    task=task,
                    material=material,
                    urgent=kind == "stock" and record["available"] == 0,
                )
                a.remember(OP, USE, version, p, lambda: p)
                a.event("lab-approval", version, OP)
        return True


@contextmanager
def world():
    with TemporaryDirectory() as path:
        host = World(Path(path) / "office")
        try:
            yield host
        finally:
            host.close()
