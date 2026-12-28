"""Frozen scheduling and arithmetic for synthetic, single-replenishment orders."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from office_attention_sources import Incomplete
from office_library import digest
from office_resume import ZONE

VERSION = "attention.lab.1"
REPEAT_SECONDS = 300
# Normalized cost ceilings per paired synthetic decision, independent of labels.
# This is a cold-start experiment, not a learned or production utility estimate.
COST = dict(call=0.06, tokens=0.03, latency=0.03, foreground=0.0)
VALUE = 0.20
IMPACT = {
    "pack_order": 0.55,
    "stock": 0.65,
    "supply": 0.65,
    "schedule": 0.6,
    "edit": 0.0,
}


@dataclass(frozen=True)
class Check:
    basis: tuple
    reason: str | None = None
    gap: int | None = None
    due: int | None = None

    @property
    def kind(self):
        if self.reason == "shortfall":
            return "verify"
        if self.reason in ("unit", "applicability"):
            return "clarify"
        return "none"


def related(snapshot, order):
    """Join by exact opaque business keys. Names and notes are never join keys."""
    rows = [order]
    for kind in ("stock", "supply", "schedule"):
        matches = [
            e
            for e in snapshot
            if e.kind == kind
            and (
                e.task == order.task
                if kind == "schedule"
                else e.material == order.material
            )
        ]
        if len(matches) > 1:
            raise Incomplete
        rows.extend(matches)
    return tuple(rows)


def groups(snapshot, changes):
    """A new stock observation may affect multiple independent orders."""
    touched = set(changes)
    used = set()
    for order in snapshot:
        if order.kind != "pack_order":
            continue
        basis = related(snapshot, order)
        if touched.intersection(basis):
            yield basis
            used.update(basis)
    for e in changes:
        if e not in used:
            yield (e,)


def assess(basis, values, start):
    data = {e.kind: values[e] for e in basis}
    if not {"pack_order", "stock", "supply"} <= data.keys():
        return Check(basis)
    order = data["pack_order"]
    stock = data["stock"]
    supply = data["supply"]
    plan = data.get("schedule")
    if not order["material"] == stock["material"] == supply["material"]:
        raise Incomplete
    if plan and plan["task"] != order["task"]:
        raise Incomplete
    day = (plan or order)["need_day"]
    due = int(
        (
            datetime.fromtimestamp(start, ZONE).replace(hour=0, minute=0, second=0)
            + timedelta(days=day)
        ).timestamp()
    )
    if len({r["unit"] for r in data.values()}) != 1:
        return Check(basis, "unit", due=due)
    gap = order["units"] - stock["available"]
    if gap <= 0 or supply["eta_day"] <= day:
        return Check(basis)
    if order.get("condition"):
        if not (plan and plan.get("note")):
            return Check(basis)
        return Check(basis, "applicability", due=due)
    return Check(basis, "shortfall", gap, due)


def signature(check, values):
    return digest([[e.kind, values[e]] for e in check.basis])


def priority(check, changed, now, repeats):
    """Only a verified, identical, non-worsening projection accrues repeats."""
    impact = max((IMPACT[e.kind] for e in changed), default=0)
    risk = {"shortfall": 1.0, "unit": 0.8, "applicability": 0.5}.get(check.reason, 0.0)
    dependency = float(bool(check.reason))
    urgency = 0 if check.due is None else max(0, min(1, 1 - (check.due - now) / 604800))
    return min(
        1.0, max(risk, impact * 0.5**repeats + 0.15 * dependency + 0.10 * urgency)
    )


def worthwhile(check, strength, cost):
    """Known upper cost, never a score supplied by the model."""
    if (
        check.reason != "applicability"
        or set(cost) != set(COST)
        or any(
            type(x) not in (float, int) or not isfinite(x) or x < 0
            for x in cost.values()
        )
    ):
        return False
    return strength * VALUE > sum(cost.values())


def render(check, values):
    """Host-only, private review candidate. No model-produced message text."""
    if check.reason == "shortfall":
        unit = values[check.basis[0]]["unit"]
        return f"按现有资料，需核实 {check.gap} {unit}缺口。请核对物料、单位、可用量、补货与排产。"
    if check.reason == "unit":
        return "请核实需求、库存、补货与排产所用的单位。"
    if check.reason == "applicability":
        return "请对照需求条件与排产说明，核实本批是否适用。"
    return None
