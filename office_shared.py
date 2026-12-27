"""Join only current, explicitly shared pairs in one person's authorized read."""

from collections import defaultdict
from decimal import Decimal, localcontext
import json

from central import encode
from office_comparisons import compare
from office_files import fail, sha


def offering(plan, spec, side):
    return dict(
        pool=spec["pool"],
        kind=spec["kind"],
        side=side,
        doc=plan["doc"],
        slot=spec[side],
        team=spec["team"],
        recipients=plan["recipients"],
        purpose=plan["purpose"],
        project=plan["project"],
        entity=plan["entity"],
        **{k: spec[k] for k in ("sku", "unit") if k in spec},
    )


def offer_for(plan, slot):
    for check in json.loads(plan["checks"] or "[]"):
        if "schedule" in check and slot in (check["need"], check["supply"]):
            # A local date release alone cannot authorize cross-order use.
            return dict(
                use="schedule_dates_v1",
                schedule=check["schedule"],
                project=plan["project"],
                entity=plan["entity"],
                purpose=plan["purpose"],
                recipients=plan["recipients"],
                team=check["team"],
                doc=plan["doc"],
                slot=slot,
                dispatch=check["id"],
                disclosure="order_dates_and_shift_options",
            )
        if "pool" in check:
            for side in ("need", "supply"):
                if check[side] == slot:
                    return offering(plan, check, side)
    return None


def permission(plan, slot):
    offer = offer_for(plan, slot)
    return {"shared_offer": offer} if offer else {}


def _totals(kind, sku, unit, entries):
    # The caller has already validated each pair with the single-order
    # parser. A second use of a demand event is a reference, not more units.
    uses = {}
    supply = entries[0]["supply"]
    for x in entries:
        use = uses.setdefault(x["need_event"], {"value": x["need"], "orders": []})
        if use["value"] != x["need"] or x["supply"] != supply:
            fail(409, "Inconsistent shared confirmation")
        use["orders"].append({"doc": x["doc"], "comparison": x["check"]})
    if len(uses) < 2:
        return None
    if kind == "stock":
        with localcontext() as ctx:
            # Up to 15 integer and six fractional digits per input.
            ctx.prec = 48
            available = json.loads(supply)["quantity"]
            total = Decimal(0)
            for row in uses.values():
                row["quantity"] = json.loads(row.pop("value"))["quantity"]
                total += Decimal(row["quantity"])
            gap = total - Decimal(available)
            if gap <= 0:
                return None
            return dict(
                sku=sku,
                unit=unit,
                requested=format(total, "f"),
                available=available,
                shortfall=format(gap, "f"),
                demands=list(uses.values()),
            )
    for x in entries:
        use = uses[x["need_event"]]
        use["days_late"] = x["days_late"]
    for row in uses.values():
        row["needed_on"] = row.pop("value")
    return dict(available_on=supply, demands=list(uses.values()))


class SharedChecks:
    """Per-read state only. Pages may visit the next document twice."""

    def __init__(self, *, audit=False):
        self.groups = defaultdict(dict)
        self.audit = audit

    def add(self, plan, checks, live, inputs, route_epoch):
        values = {i["slot"]: i.get("value") for i in inputs}
        for spec in checks:
            if "pool" not in spec:
                continue
            left = live.get(spec["need"])
            right = live.get(spec["supply"])
            if (
                not left
                or not right
                or left["shared"] != encode(offering(plan, spec, "need"))
                or right["shared"] != encode(offering(plan, spec, "supply"))
            ):
                continue
            (outcome,) = compare([spec], values)
            if outcome["state"] not in ("aligned", "conflict"):
                continue
            if (
                not self.audit
                and spec["kind"] != "stock"
                and outcome["state"] != "conflict"
            ):
                continue
            # A pool name, SKU, date or equal text alone is insufficient.
            # The supply event is a unique committed field in this ledger.
            scope = (
                plan["project"],
                plan["entity"],
                plan["recipients"],
                plan["purpose"],
                spec["team"],
                spec["pool"],
                spec["kind"],
                spec.get("sku"),
                spec.get("unit"),
                right["field_event"],
            )
            self.groups[scope][plan["doc"]] = dict(
                doc=plan["doc"],
                check=spec["id"],
                need_event=left["field_event"],
                need=values[spec["need"]],
                supply=values[spec["supply"]],
                days_late=outcome.get("days_late"),
                pin=[plan["epoch"], route_epoch(spec["team"]), left["id"], right["id"]],
            )

    def condition(self, members):
        """A missing alert proves nothing. Require the same visible members
        and a single current, explicitly shared supply before reporting alignment."""
        wanted = {(doc, check) for doc, check, *_ in members}
        for scope, docs in self.groups.items():
            group = {(x["doc"], x["check"]) for x in docs.values()}
            if not wanted <= group:
                continue
            *_, kind, sku, unit, _ = scope
            if kind != "stock":
                if any(
                    x["days_late"] and (x["doc"], x["check"]) not in wanted
                    for x in docs.values()
                ):
                    return "scope_changed"
                return (
                    "conflict"
                    if any(x["days_late"] for x in docs.values())
                    else "aligned"
                )
            if group != wanted:
                return "scope_changed"
            if len({x["need_event"] for x in docs.values()}) < 2:
                return "unverified"
            return (
                "conflict"
                if _totals(kind, sku, unit, list(docs.values()))
                else "aligned"
            )
        return "unverified"

    def alerts(self, limit):
        for scope, docs in self.groups.items():
            if len(docs) < 2:
                continue
            *_, kind, sku, unit, event = scope
            entries = list(docs.values())
            totals = _totals(kind, sku, unit, entries)
            if totals is None:
                continue
            if len(entries) > limit:
                fail(409, "Too many linked orders for one summary")
            purpose = scope[3]
            pointer = dict(
                doc=entries[0]["doc"],
                purpose=purpose,
                action="coordinate",
                shared=kind,
                orders=len(entries),
                _group=sha(encode(scope).encode()),
                _current=[[x["doc"], x["check"], x["pin"]] for x in entries],
            )
            detail = dict(
                kind=kind,
                purpose=purpose,
                scope="visible_releases",
                orders=len(entries),
                distinct_demands=len(totals["demands"]),
                **totals,
            )
            yield pointer, detail
