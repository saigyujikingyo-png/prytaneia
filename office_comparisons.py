"""Deterministic advisory checks over separately released order fields."""

from datetime import date
from decimal import Decimal, localcontext
import json

from central import ident
from office_erp import _unique, _validate_value
from office_files import fail

# (what is needed, what can be provided). No formulas or arbitrary field selectors.
TOPICS = {
    "dispatch": ("ship.promised", "ship.earliest"),
    "materials": ("production.need_by", "purchase.expected_on"),
    "stock": ("stock.request", "stock.available"),
}


def _watch(value):
    if not isinstance(value, dict) or set(value) != {"team", "inputs"}:
        fail(400, "Expected delivery audience and prerequisite checks")
    links = value["inputs"]
    if not isinstance(links, list) or not 1 <= len(links) <= 8:
        fail(400, "Expected 1 to 8 delivery prerequisites")
    rows = []
    for link in links:
        if isinstance(link, dict) and set(link) == {"doc", "supply"}:
            slot = ident(link["supply"])
            # An older reader must not mistake this for a stock-only watch.
            rows.append(
                dict(doc=ident(link["doc"]), supply=slot, check="@supply." + slot)
            )
            continue
        if isinstance(link, dict) and set(link) == {"doc", "inventory"}:
            slot = ident(link["inventory"])
            # A name outside the identifier alphabet also fails closed in older readers.
            rows.append(
                dict(doc=ident(link["doc"]), inventory=slot, check="@inventory." + slot)
            )
            continue
        if not isinstance(link, dict) or set(link) - {"allow_days"} != {"doc", "check"}:
            fail(400, "Expected a document and check")
        row = dict(doc=ident(link["doc"]), check=ident(link["check"]))
        if "allow_days" in link:
            days = link["allow_days"]
            if type(days) is not int or not 0 <= days <= 365:
                fail(400, "Expected a calendar allowance of 0 to 365 days")
            row["allow_days"] = days
        rows.append(row)
    return dict(
        team=ident(value["team"]),
        inputs=sorted(rows, key=lambda x: (x["doc"], x["check"])),
    )


def normalize_checks(checks, rules):
    """Only the offline rule installer calls this. A slot is bound to one source."""
    if checks is None:
        return []
    if not isinstance(checks, list) or not 1 <= len(checks) <= 8:
        fail(400, "Expected 1 to 8 coordination checks")
    inputs = {slot: (source, topic) for slot, source, topic, *_ in rules}
    result, ids, pairs = [], set(), set()
    shared_slots, pools = set(), set()
    for spec in checks:
        if not isinstance(spec, dict):
            fail(400, "Invalid coordination check")
        kind = ident(spec.get("kind"))
        fields = {"id", "kind", "need", "supply", "team"}
        if "schedule" in spec:
            if (
                kind != "dispatch"
                or len(checks) != 1
                or "pool" in spec
                or "watch" in spec
            ):
                fail(400, "Scheduling needs one dedicated dispatch pair")
            fields.add("schedule")
        if "pool" in spec:
            fields.add("pool")
        if "watch" in spec:
            if kind != "dispatch" or "pool" in spec:
                fail(400, "Watch requires a dedicated dispatch check")
            fields.add("watch")
        if kind == "stock":
            fields |= {"sku", "unit"}
        if kind not in TOPICS or set(spec) != fields:
            fail(400, "Unsupported comparison or fields")
        spec = {k: _watch(v) if k == "watch" else ident(v) for k, v in spec.items()}
        pair = spec["need"], spec["supply"]
        if spec["id"] in ids or pair in pairs or not all(k in inputs for k in pair):
            fail(400, "Duplicate check or missing slot")
        if "pool" in spec:
            if spec["pool"] in pools or shared_slots.intersection(pair):
                fail(400, "Only one shared comparison per pool and slot")
            pools.add(spec["pool"])
            shared_slots.update(pair)
        left, right = (inputs[k] for k in pair)
        if left[0] == right[0] or (left[1], right[1]) != TOPICS[kind]:
            fail(400, "Check needs two distinct sources with matching topics")
        ids.add(spec["id"])
        pairs.add(pair)
        result.append(spec)
    if sum(len(c["watch"]["inputs"]) for c in result if "watch" in c) > 8:
        fail(400, "Too many delivery prerequisites for one document")
    return sorted(result, key=lambda c: c["id"])


def _stock(spec, need, supply):
    demand, available = (
        json.loads(v, object_pairs_hook=_unique) for v in (need, supply)
    )
    for doc, required in (
        (demand, {"sku", "unit", "quantity"}),
        (available, {"sku", "unit", "quantity", "review_required"}),
    ):
        if not isinstance(doc, dict) or set(doc) != required:
            raise ValueError
        if doc["sku"] != spec["sku"] or doc["unit"] != spec["unit"]:
            return dict(state="unverified", reason="different_sku_or_unit")
        _validate_value("quantity", doc["quantity"])
    _validate_value("review_required", available["review_required"])
    if available["review_required"]:
        return dict(state="unverified", reason="review_required")
    with localcontext() as ctx:
        ctx.prec = 28
        requested = Decimal(demand["quantity"])
        if not requested:
            return dict(state="unverified", reason="nonpositive_request")
        gap = requested - Decimal(available["quantity"])
        if gap > 0:
            return dict(state="conflict", shortfall=format(gap, "f"), unit=spec["unit"])
        return dict(state="aligned")


def _compare(spec, need, supply):
    if need is None or supply is None:
        return dict(state="waiting")
    try:
        if spec["kind"] == "stock":
            return _stock(spec, need, supply)
        for value in (need, supply):
            _validate_value("date", value)
        late = (date.fromisoformat(supply) - date.fromisoformat(need)).days
        return (
            dict(state="conflict", days_late=late)
            if late > 0
            else dict(state="aligned")
        )
    except (ValueError, TypeError, RecursionError):
        return dict(state="unverified", reason="invalid_format")


def compare(checks, values):
    """Missing permission or evidence remains waiting. Details stay on the authorized read."""
    return [
        dict(
            id=r["id"],
            kind=r["kind"],
            need=r["need"],
            supply=r["supply"],
            **_compare(r, values.get(r["need"]), values.get(r["supply"])),
        )
        for r in checks
    ]
