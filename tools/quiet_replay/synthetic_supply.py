"""Host-only fixtures for a memory-only rehearsal. Never an ERP adapter."""

from dataclasses import replace
from hashlib import sha256

if __package__:
    from .hestia_supply_evidence import (
        TOOLS, Arrival, Demand, Grant, Hold, Page, Slot, Stock, SupplyEvidence, Window,
    )
else:  # Independent, pinned copy in the replay runner.
    from hestia_supply_evidence import (
        TOOLS, Arrival, Demand, Grant, Hold, Page, Slot, Stock, SupplyEvidence, Window,
    )


DAY = 86_400
CASES = ("short", "enough", "earlier", "late", "reserved", "replacement",
         "unit", "split", "unknown", "revoked", "offline", "unseen")


def _digest(value):
    return sha256(repr(value).encode()).hexdigest()


class Synthetic:
    def __init__(self, actor, project, ref, clock, case):
        self.address, self.clock = (actor, project, ref), clock
        self.serial = 0
        self.calls = []
        self.change(case)

    def change(self, case):
        if case not in CASES:
            raise ValueError("unknown synthetic case")
        if getattr(self, "case", None) != case:
            self.serial += 1
        self.case = case
        now = int(self.clock())
        first, second, end = now + 3 * DAY, now + 3 * DAY, now + 7 * DAY
        if case == "unseen":
            first, second = now + DAY, now + 4 * DAY
        window = Window("ALP", "site-a", "material", "bin-a", "part-a", "sku-a", "kg",
                        "pool-a", now, end)
        pool = window.pool
        stock = Stock("80", "80", (), end, True)
        demand = (Demand("a", "v1", pool, "60"), Demand("b", "v1", pool, "60"))
        plan = (Slot("a", "v1", first, True), Slot("b", "v1", second, True))
        supply = ()
        if case == "enough":
            stock = replace(stock, free="120", eligible="120")
        if case == "reserved":
            stock = replace(stock, eligible="120", holds=(Hold("h1", "b", "v1", "40", end),))
        if case == "replacement":
            demand = (replace(demand[0], status="superseded"),
                      Demand("a", "v2", pool, "60", replaces="v1"))
            plan = (Slot("a", "v2", first, True),)
        if case == "split":
            demand = (demand[0], replace(demand[1], pool="pool-b"))
        if case in ("earlier", "late", "unknown"):
            ready = {"earlier": now + DAY, "late": now + 6 * DAY, "unknown": None}[case]
            supply = (Arrival("r1", "purchase", "40", ready, end, True),)
        if case == "unseen":
            stock = replace(stock, eligible="45", free="45")
            supply = (Arrival("r1", "purchase", "5", now + DAY // 2, end, True),
                      Arrival("r2", "production", "70", now + 3 * DAY, end, True))
        values = (demand, (stock,), supply, plan)
        versions = tuple(_digest((name, rows)) for name, rows in zip(TOOLS, values, strict=True))
        self.grant = Grant(*self.address, "grant-1", _digest((self.serial, versions)), versions,
                           end, window, tuple(row.line for row in plan), frozenset(TOOLS),
                           case != "revoked", tuple((row.line, "60", row.need_at) for row in plan))
        self.pages = {
            name: Page(window, self.grant.generation, self.grant.snapshot, version, end, True, rows)
            for name, version, rows in zip(TOOLS, versions, values, strict=True)
        }
        if case == "unit":
            self.pages["availability"] = replace(self.pages["availability"],
                                                   scope=replace(window, unit="g"))

    def resolve(self, actor, project, ref):
        if self.case == "offline":
            raise OSError("synthetic source offline")
        return self.grant if (actor, project, ref) == self.address else None

    def read(self, grant, tool):
        if grant != self.grant or not self.grant.persistent or tool not in self.grant.tools:
            raise PermissionError
        self.calls.append(tool)
        return self.pages[tool]


def make(actor, project, ref, clock, evidence_type, case="short"):
    source = Synthetic(actor, project, ref, clock, case)
    return SupplyEvidence(source, clock, evidence_type), source
