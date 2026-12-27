"""Recipient-only comparison of one explicitly approved group of orders.

Dates never travel to the ERP. The schedule and assignment identifiers stay
out of the Office ledger. Rebuild authority even for a cached computation.
"""

from dataclasses import dataclass, field
import json

from central import encode
from office_files import fail, sha
from office_shared import offer_for
import office_portfolio as portfolio
from office_supply import Stock
from office_wedrive import read_json


def _pin(parts):
    return sha(encode(parts).encode())


def _spec(plan, team):
    checks = json.loads(plan["checks"] or "[]") if plan else []
    if (
        len(checks) != 1
        or "schedule" not in checks[0]
        or checks[0]["team"] != team
        or plan["template"]
        or plan["reusable"]
    ):
        fail(409, "Use dedicated local scheduling orders")
    return checks[0]


def domain(plan, team):
    return _pin(
        [
            portfolio.MODE,
            plan["project"],
            plan["entity"],
            plan["purpose"],
            plan["recipients"],
            team,
            _spec(plan, team)["schedule"],
        ]
    )


def _dates(app, team, line):
    plan = app._plan(line.doc)
    spec = _spec(plan, team)
    rules = {r["slot"]: r for r in app._slots(line.doc)}
    releases = []
    for side in ("supply", "need"):
        slot = spec[side]
        rule = rules.get(slot)
        d = app._latest_decision(line.doc, slot)
        if (
            not rule
            or not d
            or rule["entity"] != plan["entity"]
            or d["shared"] != encode(offer_for(plan, slot))
        ):
            fail(409, "Require both date releases for this review")
        f = app._latest_field(rule["head"], rule["topic"], metadata_only=True)
        if not app._live_input(rule, d, f, verify=True):
            fail(409, "Date release no longer current")
        releases.append(d)
    return tuple(releases)


def _binding(lines, pairs):
    return _pin(
        [
            [r.doc, r.binding, p[0]["id"], p[1]["id"]]
            for r, p in zip(lines, pairs, strict=True)
        ]
    )


def approval(app, team, lines):
    return _binding(lines, [_dates(app, team, line) for line in lines])


def authorized(app, group):
    pairs = [_dates(app, group.team, r) for r in group.lines]
    if _binding(group.lines, pairs) != group.schedule:
        fail(409, "Require current dispatch consents")
    return pairs


@dataclass(frozen=True, repr=False)
class Packet:
    # The immutable plan and one derived answer live only with the grant.
    # Never memoize visibility, attendance, authorizations or receipt lifetime.
    raw: str
    stock: Stock
    identities: frozenset
    memo: dict = field(default_factory=dict, compare=False)


def packet(reply, query, consent):
    from office_availability import stock_through

    try:
        q = json.loads(query.body)
        a = read_json(reply.body)
        stock = Stock(
            q["sku_code"],
            q["warehouse_code"],
            q["unit"],
            a["available_quantity"],
            stock_through(reply.body),
        )
        data = read_json(reply.plan.encode(), portfolio.MAX_BYTES)
        demands = portfolio.envelope(data, q["company_code"], reply.revision)
        if len(demands) != len(consent.group.lines):
            fail(409, "Incorrect demand set")
        pools = {row["id"]: row for row in data["stocks"]}
        row = demands[consent.demand]
        portfolio.verify_line(row, pools, stock, q["required_quantity"])
        product = pools[row["pool"]]["product"]
        seen = set()
        for bucket in a["buckets"]:
            if product != f"p-{bucket['product_id']}":
                fail(409, "Unverified product identity")
            for key in ("lot_id", "product_id", "product_sku_id"):
                if bucket[key] is not None:
                    seen.add(_pin([key, bucket[key]]))
        return Packet(reply.plan, stock, frozenset(seen))
    except (TypeError, KeyError, ValueError, ArithmeticError, RecursionError):
        fail(502, "Invalid order schedule")


def assessment(app, actor, group, plans):
    """The caller already required team membership and coordination of every target."""
    current = []
    sources = []
    until = []
    revisions = set()
    identities = {}
    for line, plan in zip(group.lines, plans, strict=True):
        _, grant, fact = app.erp._live(line.scope)
        checked = grant.stock
        if (
            not checked
            or not checked.planning
            or checked.consent.group != group
            or not grant.inventory_receipt
            or grant.binding != line.binding
            or fact.status != "ok"
            or type(fact.revision) is not int
            or domain(plan, group.team) != group.domain
            or grant.access.organization != plan["entity"]
        ):
            return
        # An ERP lot, product or SKU cannot back two independent ceilings.
        for token in checked.planning.identities:
            if (
                identities.setdefault(token, checked.consent.balance)
                != checked.consent.balance
            ):
                return
        stock = checked.planning.stock
        actual = json.loads(fact.data)
        if (actual["quantity"], actual["unit"]) != (stock.available, stock.unit):
            return
        revisions.add(fact.revision)
        sources.append(checked)
        until.extend(
            [
                grant.access.expires,
                fact.valid_until,
                app._coordinator_deadline(actor, line.doc),
            ]
        )
        current.append(
            [
                line.doc,
                plan["epoch"],
                app._route_epoch(actor, plan["recipients"]),
                fact.generation,
                grant.inventory_receipt,
            ]
        )
    first = sources[0].planning
    if (
        len(revisions) != 1
        or any(s.planning.raw != first.raw for s in sources)
        or len({s.consent.demand for s in sources}) != len(sources)
    ):
        return
    pairs = authorized(app, group)
    members = []
    for line, order, dates in zip(group.lines, sources, pairs, strict=True):
        until.extend(d["expires"] for d in dates)
        days = [
            app._confirmed_value(d["field_event"], d["value_digest"]) for d in dates
        ]
        members.append(
            portfolio.Member(
                line.doc,
                order.consent.demand,
                order.consent.balance,
                order.stock,
                order.planning.stock,
                order.required,
                *days,
            )
        )
    # This packet belongs exclusively to this one exact set of immutable grants.
    # No plan fragments, order data or cache survive reissuance or a restart.
    if "report" not in first.memo:
        try:
            result = portfolio.compare(
                json.loads(first.raw),
                company=plans[0]["entity"],
                revision=next(iter(revisions)),
                members=members,
            )
            first.memo["report"] = encode(result)
        except (TypeError, ValueError, KeyError, ArithmeticError, RecursionError):
            return
    report = json.loads(first.memo["report"])
    if not report["review"] or min(until) <= app.now():
        return
    jobs = [dict(doc=r.doc, slot=r.slot) for r in group.lines]
    item = dict(
        action="coordinate",
        inventory="schedule_options",
        doc=jobs[0]["doc"],
        purpose=plans[0]["purpose"],
        orders=len(jobs),
        _expires=min(until),
        _group=_pin([portfolio.MODE, group.team, jobs]),
        _current=[
            group.pin,
            app._route_epoch(actor, group.team),
            current,
            _pin(report),
        ],
    )
    detail = dict(
        kind="inventory",
        operation="flow.get",
        jobs=jobs,
        preview_only=True,
        schedule=report,
    )
    return item, detail, None
