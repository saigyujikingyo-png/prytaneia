"""Exact, opt-in shortage alerts across independently checked inventory orders.

There is no join by SKU, proximity, filename, result quantity or model guess.
The trusted host selects the whole set before issuing jobs. Each independent
source proof must authorize that set, a common balance and a distinct demand.
"""

from dataclasses import asdict, dataclass
from decimal import Context, Decimal, localcontext
import json

from central import Rejected, encode, ident
from office_files import fail, sha
from office_wedrive import digest, read_json


def _hash(value):
    return sha(encode(value).encode())


@dataclass(frozen=True, repr=False)
class Line:
    scope: str
    run: str
    original: str
    catalog: str
    source: str
    version: str
    event: int
    doc: str
    slot: str
    binding: str


@dataclass(frozen=True, repr=False)
class Group:
    team: str
    domain: str
    lines: tuple[Line, ...]

    def __post_init__(self):
        ident(self.team)
        digest(self.domain)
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
        return _hash(["stock.combined-shortfall.v1", asdict(self)])

    def check(self, app, scope, run, item, row):
        line, domain = _member(app, self.team, scope, run, item, row)
        if domain != self.domain or line not in self.lines:
            fail(409, "Inventory input no longer matches the approved combination")
        # Do not spend another employee's read on an already broken group.
        # Only check local authority and metadata. Never open a peer's file,
        # log in on their behalf or disclose which member changed.
        try:
            for peer in self.lines:
                if peer.scope != scope:
                    _require_peer(app, peer)
        except Rejected:
            fail(409, "Review the stock group again")


def _require_peer(app, line):
    w, g = app.erp._authorized(line.scope)
    if line.scope in app.erp._gaps or g.binding != line.binding:
        fail()
    if g.preview is not None:
        # _authorized has rechecked the current file, scan and field.
        # An in-flight peer may not have posted a fact yet.
        if g.preview.run != line.run or g.preview.event != line.event:
            fail()
        fact = app.erp._facts.get(line.scope)
        if fact is not None and app.now() >= fact.valid_until:
            fail()
        return
    row, _, _, _ = app.drive._job(w.principal, line.run, issuer=w.login)
    field = app._latest_field(line.version, "stock.required", metadata_only=True)
    if (
        row["state"] != "complete"
        or not row["item"]
        or row["pin"] != line.original
        or not field
        or not field["confirmed"]
        or field["id"] != line.event
    ):
        fail()


def _member(app, team, scope, run, item, row):
    """Use existing Office authority on each offer and read, even for a host-built plan."""
    _, grant = app.erp._authorized(scope)
    if not grant.share_conflict or not grant.target or grant.onward:
        fail(409, "Require a shareable direct inventory grant")
    route = app.one("SELECT project FROM teams WHERE id=?", (ident(team),))
    rule = app.erp._rule(grant)
    target = app._plan(grant.target)
    spec = json.loads(rule["erp"])
    event = app._latest_field(grant.access.version, rule["topic"], metadata_only=True)
    if (
        not route
        or target["project"] != route[0]
        or rule["topic"] != "stock.required"
        or spec.get("unit") != item.unit
        or "dependencies" in spec
        or not event
        or not event["confirmed"]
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
    return Line(
        scope,
        run,
        row["pin"],
        item.catalog,
        grant.access.document,
        grant.access.version,
        event["id"],
        grant.target,
        grant.slot,
        grant.binding,
    ), domain


def plan(port, team, orders):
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
            line, domain = _member(app, team, scope, run, item, row)
            domains.add(domain)
            lines.append(line)
        if len(domains) != 1:
            fail(409, "Require one inventory domain and receiving purpose")
        # In one domain a catalog entry is unique to its order number.
        return Group(team, domains.pop(), tuple(sorted(lines, key=lambda r: r.doc)))


@dataclass(frozen=True, repr=False)
class Consent:
    """The witness resolves both identities independently of the requester."""

    group: Group
    balance: str
    demand: str


@dataclass(frozen=True, repr=False)
class CheckedLine:
    consent: Consent
    stock: str
    required: str

    def audit(self):
        c = self.consent
        return dict(
            group=c.group.pin, balance=c.balance, demand=c.demand, stock=self.stock
        )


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
            grant.preview.run,
            original,
            grant.access.catalog,
            grant.access.document,
            grant.access.version,
            grant.preview.event,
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
    return CheckedLine(consent, stock, json.loads(query.body)["required_quantity"])


def _alert(app, actor, group):
    if not app._in_team(actor, group.team):
        return
    plans = [app._plan(r.doc) for r in group.lines]
    if not all(app._can_coordinate(actor, p) for p in plans):
        return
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
    _, _, _, available, unit = balances.pop()
    with localcontext(Context(prec=32)):
        gap = sum(map(Decimal, quantities)) - Decimal(available)
        if gap <= 0:
            return
    jobs = [dict(doc=r.doc, slot=r.slot) for r in group.lines]
    pointer = dict(
        action="coordinate",
        inventory="combined_shortfall",
        doc=jobs[0]["doc"],
        purpose=plans[0]["purpose"],
        orders=len(jobs),
        _expires=min(deadlines),
        _group=_hash(["inventory", group.team, jobs]),
        _current=[group.pin, app._route_epoch(actor, group.team), current],
    )
    detail = dict(
        kind="inventory",
        operation="flow.get",
        jobs=jobs,
        shortfall=format(gap, "f"),
        unit=unit,
        preview_only=True,
    )
    return pointer, detail


def alerts(app, actor):
    """Under the existing authority lock. Never shrink a group after loss of rights."""
    for scope, grant in app.erp._grants.items():
        if grant.stock is None:
            continue
        group = grant.stock.consent.group
        if scope != group.lines[0].scope:
            continue
        try:
            result = _alert(app, actor, group)
        except Rejected:
            # An expired source, withdrawn original or missing grant says
            # nothing about the balance. Keep the ordinary per-order tasks.
            continue
        if result:
            yield result
