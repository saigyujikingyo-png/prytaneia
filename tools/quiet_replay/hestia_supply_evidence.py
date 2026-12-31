"""Bounded offline evidence port. No ERP adapter, registration, SQL or side effects.

Only the trusted host creates the source and selects an opaque grant. The model
may choose a tool name. Its arguments and its arithmetic are never authoritative.
"""

from collections import defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Callable, Protocol


TOOLS = ("demand", "availability", "replenishment", "schedule")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_AMOUNT = re.compile(r"(0|[1-9][0-9]{0,11})(?:[.]([0-9]{1,6}))?")
_SCALE = 1_000_000


@dataclass(frozen=True)
class Window:
    company: str
    site: str
    warehouse: str
    location: str
    product: str
    spec: str  # authoritative SKU or explicit bulk identity
    unit: str
    pool: str  # source-certified disjoint allocation pool
    as_of: int
    through: int


@dataclass(frozen=True, repr=False)
class Grant:
    actor: str
    project: str
    ref: str
    generation: str
    snapshot: str  # source head for exactly this dependency set
    versions: tuple[str, ...]  # same order as TOOLS
    until: int
    scope: Window
    lines: tuple[str, ...]  # stable canonical demand identities
    tools: frozenset[str]
    persistent: bool
    changes: tuple[tuple[str, str, int], ...] = ()  # authorized hints only


@dataclass(frozen=True)
class Demand:
    line: str
    version: str
    pool: str
    outstanding: str  # after posted issues, before reservations
    status: str = "active"
    replaces: str | None = None


@dataclass(frozen=True)
class Hold:
    key: str
    line: str
    version: str
    quantity: str
    through: int


@dataclass(frozen=True)
class Stock:
    eligible: str  # disjoint, outbound-eligible, before holds
    free: str  # already net of ALL active holds
    holds: tuple[Hold, ...]
    through: int
    reconciled: bool  # movement, quality, expiry, route and common caps verified


@dataclass(frozen=True)
class Arrival:
    key: str  # canonical increment, not the purchase / production document ID
    kind: str
    free: str  # newly unallocated and not counted in the opening pool
    ready_at: int | None  # earliest verified usable time, not purchase ETA
    through: int
    confirmed: bool


@dataclass(frozen=True)
class Slot:
    line: str
    version: str
    need_at: int
    confirmed: bool


@dataclass(frozen=True)
class Page:
    scope: Window
    generation: str
    snapshot: str
    revision: str
    until: int
    complete: bool
    rows: tuple


class Source(Protocol):
    def resolve(self, actor: str, project: str, ref: str) -> Grant | None:
        """Recheck durable grant, source permissions and relevant versions live."""

    def read(self, grant: Grant, tool: str) -> Page | None:
        """Read only on the same current grant. Missing evidence returns None."""


class _Incomplete(Exception):
    pass


def _check(ok, reason="invalid_evidence"):
    if not ok:
        raise _Incomplete(reason)


def _token(value, regex=_TOKEN):
    return type(value) is str and regex.fullmatch(value) is not None


def _stamp(value):
    return type(value) is int and 0 < value < 2**53


def _qty(value, *, zero=False):
    match = type(value) is str and _AMOUNT.fullmatch(value)
    _check(match, "invalid_quantity")
    amount = int(match[1]) * _SCALE + int((match[2] or "").ljust(6, "0"))
    _check(zero or amount > 0, "invalid_quantity")
    return amount


def _text(amount):
    whole, fraction = divmod(amount, _SCALE)
    return f"{whole}.{fraction:06d}".rstrip("0").rstrip(".")


def _pin(*parts):
    data = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(data.encode()).hexdigest()


def _scope_ok(grant, now):
    window = grant.scope
    return (
        type(window) is Window and window.company in ("ALP", "BRV")
        and window.unit in ("kg", "g", "t", "L", "mL", "pc", "bag", "box", "drum")
        and all(_token(value) for value in (
            window.site, window.warehouse, window.location, window.product,
            window.spec, window.unit, window.pool, grant.generation,
        ))
        and _token(grant.snapshot, _DIGEST)
        and type(grant.versions) is tuple and len(grant.versions) == len(TOOLS)
        and all(_token(version, _DIGEST) for version in grant.versions)
        and _stamp(window.as_of) and _stamp(window.through) and _stamp(grant.until)
        and window.as_of <= now < min(window.through, grant.until)
        and type(grant.lines) is tuple and 1 <= len(grant.lines) <= 32
        and all(_token(key) for key in grant.lines)
        and len(set(grant.lines)) == len(grant.lines)
        and type(grant.tools) is frozenset and grant.tools == frozenset(TOOLS)
        and grant.persistent is True
    )


def _rows(data, row_type):
    _check(type(data) is tuple and len(data) <= 128)
    for row in data:
        _check(type(row) is row_type)
        yield row


def _demands(grant, rows):
    groups = defaultdict(dict)
    for row in _rows(rows, Demand):
        _check(_token(row.line) and row.line in grant.lines and _token(row.version))
        _check(row.pool == grant.scope.pool, "different_pool")
        _check(row.status in ("active", "superseded"), "unresolved_order")
        _qty(row.outstanding)
        versions = groups[row.line]
        _check(versions.setdefault(row.version, row) == row, "conflicting_revision")
    _check(set(groups) == set(grant.lines), "missing_demand")
    active = {}
    for key, versions in groups.items():
        matches = [row for row in versions.values() if row.status == "active"]
        _check(len(matches) == 1, "unresolved_order")
        current = active[key] = matches[0]
        # Require the entire witnessed replacement chain. Never choose by date.
        while True:
            _check(versions.pop(current.version, None) == current, "unresolved_order")
            if current.replaces is None:
                break
            _check(_token(current.replaces) and current.replaces in versions, "unresolved_order")
            current = versions[current.replaces]
        _check(not versions, "unresolved_order")
    return active


def _tool(grant, name, rows):
    window = grant.scope
    labels = {key: f"U{i}" for i, key in enumerate(grant.lines, 1)}
    if name == "demand":
        facts = _demands(grant, rows)
        return facts, {"outstanding": {labels[k]: facts[k].outstanding for k in grant.lines}}
    if name == "schedule":
        slots = {}
        for row in _rows(rows, Slot):
            _check(_token(row.line) and row.line in labels and _token(row.version))
            _check(row.confirmed is True and _stamp(row.need_at)
                   and window.as_of <= row.need_at <= window.through, "unconfirmed_schedule")
            _check(slots.setdefault(row.line, row) == row, "conflicting_schedule")
        _check(set(slots) == set(labels), "missing_schedule")
        return slots, {"needAt": {labels[k]: slots[k].need_at for k in grant.lines}}
    if name == "availability":
        stocks = tuple(_rows(rows, Stock))
        _check(len(stocks) == 1, "missing_or_duplicated_pool")
        stock = stocks[0]
        _check(stock.reconciled is True and _stamp(stock.through)
               and stock.through >= window.through, "unverified_availability")
        holds = {}
        ours = defaultdict(int)
        for hold in _rows(stock.holds, Hold):
            _check(_token(hold.key) and _token(hold.line) and _token(hold.version))
            _check(_stamp(hold.through) and hold.through >= window.through, "expiring_hold")
            _check(hold.key not in holds, "duplicate_hold")
            holds[hold.key] = _qty(hold.quantity)
            if hold.line in labels:
                ours[labels[hold.line]] += holds[hold.key]
        _check(_qty(stock.free, zero=True) + sum(holds.values())
               == _qty(stock.eligible, zero=True), "unreconciled_reservations")
        return stock, {"freeAfterHolds": stock.free,
                       "heldForTasks": {k: _text(v) for k, v in ours.items()}}
    increments = {}
    for row in _rows(rows, Arrival):
        _check(_token(row.key) and row.kind in ("purchase", "production"))
        _check(row.kind != "production" or window.company == "ALP", "production_out_of_scope")
        _check(row.confirmed is True and _stamp(row.ready_at)
               and row.ready_at > window.as_of, "unverified_arrival")
        _check(_stamp(row.through) and row.through >= max(window.through, row.ready_at),
               "expiring_arrival")
        _qty(row.free)
        _check(increments.setdefault(row.key, row) == row, "conflicting_arrival")
    ordered = sorted(increments.values(), key=lambda item: (item.ready_at, item.key))
    return ordered, {"increments": [{"kind": a.kind, "readyAt": a.ready_at, "free": a.free}
                                     for a in ordered]}


def _derive(demand, availability, replenishment, schedule):
    held = defaultdict(int)
    for hold in availability.holds:
        if hold.line in demand:
            _check(hold.version == demand[hold.line].version, "unresolved_hold")
            held[hold.line] += _qty(hold.quantity)
    claims = defaultdict(int)
    for key, row in demand.items():
        _check(schedule[key].version == row.version, "schedule_revision")
        remaining = _qty(row.outstanding) - held[key]
        _check(remaining >= 0, "excess_hold")
        claims[schedule[key].need_at] += remaining
    # The source free amount is already net. Matched holds reduce demand only.
    free, gap, first = _qty(availability.free, zero=True), 0, None
    cursor = 0
    for when, need in sorted(claims.items()):
        while cursor < len(replenishment) and replenishment[cursor].ready_at <= when:
            free += _qty(replenishment[cursor].free)
            cursor += 1
        free -= need
        if free < 0:
            first = first or when
            gap = max(gap, -free)
    return {"state": "open" if gap else "done", "reason": "timed_gap" if gap else "covered",
            "gap": _text(gap), "firstGapAt": first}


class Inquiry:
    """Ephemeral, host-owned investigation. No calls can expand the resolved scope."""

    def __init__(self, provider, grant):
        self._provider = provider
        self._grant = grant
        self._until = grant.until
        self._revision = _pin(grant.actor, grant.project, grant.ref, grant.generation,
                              grant.snapshot, grant.versions, asdict(grant.scope), grant.lines)
        self._pages = {}

    def valid(self):
        g = self._grant
        return (self._provider.current(g.actor, g.project, g.ref) == g
                and self._provider.clock() < self._until)

    def _live(self):
        if not self.valid():
            raise PermissionError("evidence_no_longer_current")

    def scene(self):
        self._live()
        g = self._grant
        changes = []
        try:
            _check(type(g.changes) is tuple and len(g.changes) <= len(g.lines))
            for key, amount, when in g.changes:
                _check(key in g.lines and _stamp(when) and g.scope.as_of <= when <= g.scope.through)
                label = g.lines.index(key) + 1
                changes.append({"task": f"U{label}", "quantity": _text(_qty(amount)),
                                "unit": g.scope.unit, "plannedAt": when})
        except (ValueError, TypeError, _Incomplete):
            changes = []
        self._live()
        return {"target": "跟进本周备料", "changed": changes, "unit": g.scope.unit,
                "revision": self._revision, "until": self._until}

    def read(self, tool):
        self._live()
        if type(tool) is not str or tool not in TOOLS:
            raise ValueError("unknown_tool")
        g = self._grant
        if tool not in self._pages:
            page = self._provider.source.read(g, tool)
            self._live()
            try:
                _check(type(page) is Page and page.complete is True, "missing_evidence")
                _check(type(page.scope) is Window and page.scope == g.scope
                       and _stamp(page.scope.as_of) and _stamp(page.scope.through), "scope_mismatch")
                _check(page.generation == g.generation and page.snapshot == g.snapshot
                       and page.revision == g.versions[TOOLS.index(tool)], "mixed_snapshot")
                _check(_stamp(page.until) and page.until > self._provider.clock(), "expired_evidence")
                self._until = min(self._until, page.until)
                facts, answer = _tool(g, tool, page.rows)
                # Planned movements and consumption must be witnessed again when due.
                # A passed date alone cannot become a receipt or posted issue.
                if tool == "schedule":
                    boundary = min(row.need_at for row in facts.values())
                elif tool == "replenishment" and facts:
                    boundary = facts[0].ready_at
                else:
                    boundary = None
                if boundary is not None:
                    _check(boundary > self._provider.clock(), "refresh_required")
                    self._until = min(self._until, boundary)
                answer.update(status="ok", unit=g.scope.unit)
            except _Incomplete as exc:
                facts = None
                answer = {"status": "review", "reason": str(exc)}
            answer.update(revision=self._revision, until=self._until, tool=tool)
            self._pages[tool] = facts, answer
        self._live()
        return json.loads(json.dumps(self._pages[tool][1]))

    def verify(self, readings):
        self._live()
        g = self._grant
        try:
            _check(type(readings) is dict and set(readings) == set(self._pages) == set(TOOLS),
                   "missing_tool")
            for tool in TOOLS:
                facts, shown = self._pages[tool]
                _check(readings[tool] == shown, "changed_reading")
                _check(facts is not None, shown.get("reason", "missing_evidence"))
            result = _derive(**{key: item[0] for key, item in self._pages.items()})
            result.update(unit=g.scope.unit)
        except _Incomplete as exc:
            result = {"state": "review", "reason": str(exc)}
        result.update(revision=self._revision, until=self._until)
        self._live()
        return result


class SupplyEvidence:
    """Requires a live trusted resolver. No implicit grant or default ERP reader."""

    def __init__(self, source: Source, clock: Callable, evidence_type: Callable):
        self.source, self.clock, self.evidence_type = source, clock, evidence_type

    def current(self, actor, project, ref):
        if not (_token(actor) and _token(project) and _token(ref, _DIGEST)):
            return None
        grant = self.source.resolve(actor, project, ref)
        if (type(grant) is Grant and (grant.actor, grant.project, grant.ref) == (actor, project, ref)
                and _scope_ok(grant, self.clock())):
            return grant
        return None

    def inquiry(self, actor, project, ref):
        grant = self.current(actor, project, ref)
        return Inquiry(self, grant) if grant else None

    def __call__(self, actor, project, ref):
        try:
            request = self.inquiry(actor, project, ref)
            if request is None:
                return None
            result = request.verify({tool: request.read(tool) for tool in TOOLS})
            return self.evidence_type(result["revision"], result["until"], result["state"])
        except PermissionError:
            return None
