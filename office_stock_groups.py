"""Exact, opt-in shortage alerts across independently checked inventory orders.

There is no join by SKU, proximity, filename, result quantity or model guess.
The trusted host selects the whole set before issuing jobs. Each independent
source proof must authorize that set, a common balance and a distinct demand.
"""

from dataclasses import asdict, dataclass
from decimal import Context, Decimal, localcontext
import json
from typing import TYPE_CHECKING

from central import Rejected, encode, ident
from office_files import fail, sha
import office_schedule_review as schedule
from office_wedrive import digest, read_json


if TYPE_CHECKING:
    from office_availability import Source


def _hash(value):
    return sha(encode(value).encode())


@dataclass(frozen=True, repr=False)
class Line:
    scope: str
    evidence: "Source"
    original: str
    catalog: str
    source: str
    version: str
    doc: str
    slot: str
    binding: str

    @property
    def run(self):
        return self.evidence.run


@dataclass(frozen=True, repr=False)
class Group:
    team: str
    domain: str
    lines: tuple[Line, ...]
    review_scope: str | None = None
    schedule: str | None = None

    def __post_init__(self):
        ident(self.team)
        digest(self.domain)
        if self.review_scope is not None:
            digest(self.review_scope)
        if self.schedule is not None:
            digest(self.schedule)
            if self.review_scope is not None:
                fail(409, "Scheduling needs its own purpose")
        if (
            type(self.lines) is not tuple
            or not 2 <= len(self.lines) <= 16
            or any(type(r) is not Line for r in self.lines)
            or any(
                len({getattr(r, name) for r in self.lines}) != len(self.lines)
                for name in ("scope", "run", "source", "doc", "catalog")
            )
            or self.lines != tuple(sorted(self.lines, key=lambda r: r.doc))
        ):
            fail(409, "Require 2 to 16 distinct orders and targets in document order")

    @property
    def pin(self):
        # Only the independently approved digest crosses the proof interface.
        body = asdict(self)
        if self.schedule is not None:
            return _hash(["schedule.options.v1", body])
        del body["schedule"]
        if self.review_scope is not None:
            return _hash(["stock.review.v1", body])
        # Preserve both the original, narrower consent and its exact digest.
        del body["review_scope"]
        return _hash(["stock.combined-shortfall.v1", body])

    def check(self, app, scope, run, item, row):
        line, domain = _member(
            app, self.team, scope, run, item, row, self.schedule is not None
        )
        if domain != self.domain or line not in self.lines:
            fail(409, "Inventory input no longer matches the approved combination")
        # Do not spend another employee's read on an already broken group.
        # Only check local authority and metadata. Never open a peer's file,
        # log in on their behalf or disclose which member changed.
        try:
            if self.schedule is not None:
                schedule.authorized(app, self)
            for peer in self.lines:
                if peer.scope != scope:
                    _require_peer(app, peer)
        except Rejected:
            fail(409, "Review the stock group again")


def _require_peer(app, line):
    _, g = app.erp._authorized(line.scope)
    if line.scope in app.erp._gaps or g.binding != line.binding:
        fail()
    if g.preview is not None:
        # _authorized has rechecked the current file, scan and field.
        # An in-flight peer may not have posted a fact yet.
        if g.preview != line.evidence:
            fail()
        fact = app.erp._facts.get(line.scope)
        if fact is not None and (
            fact.status != "ok" or g.stock is None or app.now() >= fact.valid_until
        ):
            fail()
        return
    if line.evidence.verify(app, g) != line.original:
        fail()


def _member(app, team, scope, run, item, row, scheduling=False):
    """Use existing Office authority on each offer and read, even for a host-built plan."""
    from office_availability import Source

    _, grant = app.erp._authorized(scope)
    if not grant.share_conflict or not grant.target or grant.onward:
        fail(409, "Require a shareable direct inventory grant")
    route = app.one("SELECT project FROM teams WHERE id=?", (ident(team),))
    rule = app.erp._rule(grant)
    target = app._plan(grant.target)
    spec = json.loads(rule["erp"])
    evidence, original = Source.current(app, grant, run)
    if (
        not route
        or target["project"] != route[0]
        or rule["topic"] != "stock.required"
        or spec.get("unit") != item.unit
        or "dependencies" in spec
        or original != row["pin"]
    ):
        fail(409, "Confirm a direct order in the receiving project")
    domain = _hash(
        [
            item.company,
            item.resource,
            item.sku,
            item.warehouse,
            item.unit,
            target["project"],
            target["entity"],
            target["purpose"],
        ]
    )
    if scheduling:
        if grant.delivery or target["entity"] != item.company:
            fail(409, "Use dedicated orders in one company")
        domain = schedule.domain(target, team)
    return Line(
        scope,
        evidence,
        original,
        item.catalog,
        grant.access.document,
        grant.access.version,
        grant.target,
        grant.slot,
        grant.binding,
    ), domain


def plan(port, team, orders, *, review_scope=None, scheduling=False):
    """Host-only. Each tuple names an existing session, drive run, grant and Item.

    No permission, read or job is created by planning. A new source version,
    field event or replacement grant requires approval of a new combination.
    """
    if port.verifier is None or port.workspaces.sync is None:
        fail(409, "Require independent proofs and synchronized withdrawals")
    if type(orders) not in (tuple, list) or not 2 <= len(orders) <= 16:
        fail(400, "Expected 2 to 16 orders")
    app = port.app
    with app.cv:
        lines = []
        domains = set()
        for order in orders:
            if type(order) not in (tuple, list) or len(order) != 4:
                fail(400, "Expected session, run, grant and item")
            session, run, scope, item = order
            actor = port.workspaces.for_host(ident(session))
            row, _, _ = port._source(actor, ident(run), ident(scope), item)
            if (
                not scope
                or app.erp._grants[scope].preview
                or scope in app.erp._facts
                or scope in app.erp._gaps
            ):
                fail(409, "Require a new inventory grant")
            line, domain = _member(app, team, scope, run, item, row, scheduling)
            domains.add(domain)
            lines.append(line)
        if len(domains) != 1:
            fail(409, "Require one inventory domain and receiving purpose")
        ordered = tuple(sorted(lines, key=lambda r: r.doc))
        dates = schedule.approval(app, team, ordered) if scheduling else None
        return Group(team, domains.pop(), ordered, review_scope, dates)


@dataclass(frozen=True, repr=False)
class Consent:
    """The witness resolves both identities independently of the requester."""

    group: Group
    balance: str
    demand: str


def scheduled(consent):
    if consent is None:
        return False
    if type(consent) is not Consent or type(consent.group) is not Group:
        fail(409, "Invalid inventory consent")
    return consent.group.schedule is not None


@dataclass(frozen=True, repr=False)
class CheckedLine:
    consent: Consent
    stock: str
    required: str
    authority: str
    planning: schedule.Packet | None = None

    def audit(self):
        c = self.consent
        result = dict(
            group=c.group.pin, balance=c.balance, demand=c.demand, stock=self.stock
        )
        if self.planning is not None:
            result["use"] = "schedule_options"
        return result


def checked_line(grant, scope, query, reply, original):
    consent = reply.consent
    if (
        type(consent) is not Consent
        or type(consent.group) is not Group
        or not reply.authority
        or not grant.share_conflict
        or grant.onward
    ):
        fail(409, "Missing independent inventory consent")
    digest(consent.balance)
    digest(consent.demand)
    if (
        Line(
            scope,
            grant.preview,
            original,
            grant.access.catalog,
            grant.access.document,
            grant.access.version,
            grant.target,
            grant.slot,
            grant.binding,
        )
        not in consent.group.lines
    ):
        fail(409, "Wrong original or release route")
    # Only after the entire response has passed office_availability.project.
    # Equal totals alone cannot exclude different lots or warehouse identities.
    data = read_json(reply.body)
    stock = _hash(
        [
            data[k]
            for k in (
                "company_code",
                "unit",
                "available_quantity",
                "matched_lot_count",
                "buckets",
            )
        ]
    )
    return CheckedLine(
        consent,
        stock,
        json.loads(query.body)["required_quantity"],
        reply.authority,
        schedule.packet(reply, query, consent)
        if consent.group.schedule is not None
        else None,
    )


@dataclass(frozen=True, repr=False)
class StockReview:
    """A current, person-specific proof. Only members survive as a work scope."""

    members: list
    observation: str
    proof: str
    until: float
    short: bool


def _assessment(app, actor, group):
    if not app._in_team(actor, group.team):
        return
    plans = [app._plan(r.doc) for r in group.lines]
    if not all(app._can_coordinate(actor, p) for p in plans):
        return
    if group.schedule is not None:
        return schedule.assessment(app, actor, group, plans)
    members = []
    current = []
    demands = set()
    balances = set()
    deadlines = []
    quantities = []
    for line, target in zip(group.lines, plans, strict=True):
        _, grant, fact = app.erp._live(line.scope)
        checked = grant.stock
        if (
            not checked
            or checked.consent.group != group
            or not grant.inventory_receipt
            or grant.binding != line.binding
            or fact.status != "ok"
        ):
            return
        data = json.loads(fact.data)
        demands.add(checked.consent.demand)
        balances.add(
            (
                fact.revision,
                checked.consent.balance,
                checked.stock,
                data["quantity"],
                data["unit"],
            )
        )
        quantities.append(checked.required)
        if group.review_scope is not None:
            # A different login, grant or intake run is expected after a restart.
            # A different order, use, field confirmation or owner-defined balance
            # family is a different job. Do not persist the source-side identifiers.
            match = _hash(
                [
                    "stock.review.member.v1",
                    group.review_scope,
                    group.domain,
                    line.source,
                    line.version,
                    line.original,
                    line.evidence.event,
                    line.catalog,
                    line.binding,
                    checked.authority,
                    checked.consent.demand,
                ]
            )
            # Use the existing five-field follow-up member shape. A null
            # comparison cannot name any registered comparison on older hosts.
            members.append(
                [line.doc, None, target["epoch"], line.slot, [group.team, match]]
            )
        # Only this recipient's own coordinating permission can shorten
        # their handover. Another person's shift must not affect this view.
        deadlines.append(
            min(
                grant.access.expires,
                fact.valid_until,
                app._coordinator_deadline(actor, line.doc),
            )
        )
        current.append(
            [
                line.doc,
                target["epoch"],
                app._route_epoch(actor, target["recipients"]),
                fact.generation,
                grant.inventory_receipt,
            ]
        )
    if len(balances) != 1 or len(demands) != len(quantities):
        return
    revision, balance, stock, available, unit = balances.pop()
    with localcontext(Context(prec=32)):
        gap = sum(map(Decimal, quantities)) - Decimal(available)
        normalized = format(gap.normalize(), "f")
    proof_inputs = [group.pin, app._route_epoch(actor, group.team), current]
    review = None
    if members:
        # A refreshed receipt is not by itself a changed shortage. Only use
        # the already disclosable gap to prioritize a live review. All proof
        # material, including revision and lot details, still fences writes.
        observation = _hash(["stock.gap.v1", group.review_scope, normalized, unit])
        review = StockReview(
            members,
            observation,
            _hash([actor, proof_inputs, revision, balance, stock, observation]),
            min(deadlines),
            gap > 0,
        )
    if gap <= 0:
        # A positive recheck is only visible via an existing personal case.
        return (None, None, review) if review else None
    jobs = [dict(doc=r.doc, slot=r.slot) for r in group.lines]
    pointer = dict(
        action="coordinate",
        inventory="combined_shortfall",
        doc=jobs[0]["doc"],
        purpose=plans[0]["purpose"],
        orders=len(jobs),
        _expires=min(deadlines),
        _group=_hash(["inventory", group.team, jobs]),
        _current=proof_inputs,
    )
    detail = dict(
        kind="inventory",
        operation="flow.get",
        jobs=jobs,
        shortfall=format(gap, "f"),
        unit=unit,
        preview_only=True,
    )
    return pointer, detail, review


def assessments(app, actor):
    """Under the existing authority lock. Never shrink a group after loss of rights."""
    for scope, grant in app.erp._grants.items():
        if grant.stock is None:
            continue
        group = grant.stock.consent.group
        if scope != group.lines[0].scope:
            continue
        try:
            result = _assessment(app, actor, group)
        except Rejected:
            # An expired source, withdrawn original or missing grant says
            # nothing about the balance. Keep the ordinary per-order tasks.
            continue
        if result:
            yield result
