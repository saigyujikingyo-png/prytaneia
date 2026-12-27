"""Read-only, bounded dispatch alternatives for a single witnessed order group.

All dates are from locally released pairs. The owner defines the free pools,
unfulfilled demands, job ownership, dispatch priority and alternative shifts.
No changes to a schedule, stock or promises are performed by this module.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Context, Decimal, localcontext
from itertools import product
from math import prod
import re

from office_supply import (
    ZERO,
    Stock,
    Slot,
    arrivals,
    calendar,
    check,
    day,
    fields,
    jobs_for,
    name,
    qty,
    rows,
    stock_pools,
)

MODE = "supply.schedule.v1"
SCOPE = "prytaneia.delivery.schedule"
MAX_BYTES = 12288
MAX_NODES = 4096
MAX_PATTERNS = 256


@dataclass(frozen=True)
class Member:
    ref: str
    demand: str
    balance: str
    lots: str
    stock: Stock
    required: str
    earliest: str
    promised: str


@dataclass(frozen=True)
class Order:
    ref: str
    pool: str
    amount: Decimal
    first: date
    due: date
    rank: int
    jobs: tuple


@dataclass(frozen=True)
class Load:
    """An all-or-nothing claim at the actual use time, including packaging."""

    pool: str
    when: datetime
    amount: Decimal
    finished: bool


@dataclass(frozen=True)
class Choice:
    cut: datetime
    slots: tuple[Slot, ...]
    loads: tuple[Load, ...]
    swapped: bool


def _key(value):
    check(type(value) is str and re.fullmatch("[0-9a-f]{64}", value))
    return value


def envelope(data, company, revision):
    fields(
        data, "schema company revision as_of cutoffs stocks orders purchases works busy"
    )
    check(data["schema"] == MODE and data["company"] == name(company))
    check(
        type(revision) is int
        and 0 < revision < 2**63
        and type(data["revision"]) is int
        and data["revision"] == revision
    )
    # A product can have several SKUs and warehouses with one common ceiling.
    # Use canonical company product keys, independently checked against previews.
    for pool in rows(data["stocks"], 24, required=True):
        fields(pool, "id sku product warehouse unit quantity through")
        check(re.fullmatch("p-[1-9][0-9]{0,18}", name(pool["product"])))
    orders = rows(data["orders"], 16, required=True)
    check(len(orders) >= 2)
    result = {}
    ranks = set()
    for row in orders:
        fields(row, "id rank pool quantity unit jobs")
        key = _key(row["id"])
        name(row["pool"])
        name(row["unit"])
        qty(row["quantity"], positive=True)
        rank = row["rank"]
        check(type(rank) is int and 1 <= rank <= 9999 and rank not in ranks)
        ranks.add(rank)
        check(type(row["jobs"]) is list and len(row["jobs"]) <= 16)
        for j in row["jobs"]:
            name(j)
        result[key] = row
    return result


def verify_line(row, pools, stock, required):
    pool = row["pool"]
    check(
        qty(required, positive=True) == qty(row["quantity"])
        and row["unit"] == stock.unit
    )
    check(pool in pools)
    actual = pools[pool]
    check(
        actual["quantity"] is None
        and actual["sku"] == stock.sku
        and actual["warehouse"] == stock.warehouse
        and actual["unit"] == stock.unit
    )


def _problem(data, company, revision, members):
    by_id = envelope(data, company, revision)
    check(type(members) in (tuple, list))
    check(all(type(m) is Member and type(m.stock) is Stock for m in members))
    check(len(members) == len(by_id) == len({m.ref for m in members}))
    check({m.demand for m in members} == set(by_id))
    now, cutoffs, busy = calendar(data)
    pools = {p["id"]: p for p in rows(data["stocks"], 24, required=True)}
    witnessed, identities, balances = {}, {}, {}
    for m in members:
        name(m.ref)
        row = by_id[m.demand]
        pool = row["pool"]
        verify_line(row, pools, m.stock, m.required)
        # Neither a coincident total nor equal SKU text proves a shared pool.
        ident = (_key(m.balance), _key(m.lots))
        check(identities.setdefault(pool, ident) == ident)
        check(balances.setdefault(m.balance, pool) == pool)
        check(m.stock.available is not None)
        check(witnessed.setdefault(pool, m.stock) == m.stock)
    units, portions, issues = stock_pools(data, now, witnessed)
    arrivals(data, units, portions, issues, now)
    jobs = jobs_for(data, units, witnessed)
    index = {
        r["id"]: j
        for r, j in zip(
            sorted(data["works"], key=lambda r: r["priority"]), jobs, strict=True
        )
    }
    orders = []
    for m in members:
        row = by_id[m.demand]
        available = []
        for key in row["jobs"]:
            check(key in index)
            j = index.pop(key)
            check(j.pool == row["pool"])
            available.append(j)
        orders.append(
            Order(
                m.ref,
                row["pool"],
                qty(m.required),
                day(m.earliest),
                day(m.promised),
                row["rank"],
                tuple(sorted(available, key=lambda j: j.priority)),
            )
        )
    check(not index)
    check(sum(prod(1 + len(j.slots) for j in o.jobs) for o in orders) <= MAX_PATTERNS)
    supplies = {k: [] for k in units}
    for part in portions:
        supplies[part.pool].append(part)
    for group in supplies.values():
        # Earliest expiry first is feasible for interval-constrained quantities.
        group.sort(key=lambda p: (p.through or date.max, p.ready, p.origin))
    return sorted(orders, key=lambda o: o.rank), supplies, issues, now, cutoffs, busy


def _allocate(chosen, supplies):
    """Replay by consumption time, even when priority and chronology disagree.

    For each supply pool, serving the earliest request from the eligible supply
    with the earliest expiry preserves later options. Each trial starts fresh.
    """
    shifts = []
    claims = defaultdict(list)
    transit = set()
    problems = set()
    for i, c in enumerate(chosen):
        if c is None:
            continue
        for slot in c.slots:
            if any(slot.window.clashes(other) for other in shifts):
                problems.add("shared_line")
            shifts.append(slot.window)
        for load in c.loads:
            claims[load.pool].append((load.when, i, load.amount, load.finished))
    for pool, needs in claims.items():
        portions = supplies[pool]
        free = [s.amount for s in portions]
        for when, i, amount, finished in sorted(needs):
            for pos, s in enumerate(portions):
                if free[pos] and s.usable(when):
                    used = min(free[pos], amount)
                    free[pos] -= used
                    amount -= used
                    if s.origin == "transit":
                        transit.add(i)
                    if not amount:
                        break
            if amount:
                problems.add("shared_stock" if finished else "shared_material")
                break
    return problems, transit


def _possible(job, now, busy, issues, supplies, why):
    yield None
    if job.status == "cancelled":
        return
    if job.status != "allocated":
        why.add("verify_allocation")
        return
    if not job.slots:
        why.add("missing_schedule")
    for slot in job.slots:
        window = slot.window
        if slot.status == "cancelled":
            continue
        if slot.status != "booked" or window.start < now:
            why.add("verify_slot")
        elif any(window.clashes(other) for other in busy):
            why.add("line_busy")
        elif slot.capacity < job.output:
            why.add("capacity")
        elif slot.release is None:
            why.add("check_final_release")
        else:
            missing = False
            for pool, amount in job.materials:
                available = sum(
                    (
                        part.amount
                        for part in supplies[pool]
                        if part.usable(window.start)
                    ),
                    ZERO,
                )
                if "check_stock" in issues[pool] or available < amount:
                    missing = True
                    why.update(issues[pool])
                    why.add("materials")
                    if job.pending:
                        why.add("substitution_pending")
                    if any(p.ready > window.start for p in supplies[pool]):
                        why.add("receipt_after_start")
            if not missing:
                yield job, slot


def _choices(order, supplies, issues, now, cutoffs, busy):
    """One approved interval at most per dedicated job. No partial dispatch."""
    dates = [c for c in cutoffs if c >= now and c.date() >= order.first]
    if not dates:
        return [], {"calendar"}
    why = set(issues[order.pool])
    options = []
    factors = [_possible(j, now, busy, issues, supplies, why) for j in order.jobs]
    for pattern in product(*factors):
        runs = [pair for pair in pattern if pair]
        output = sum((j.output for j, s in runs), ZERO)
        # Never start a redundant extra work order or sell a dedicated surplus twice.
        if any(output - j.output >= order.amount for j, s in runs):
            continue
        slots = tuple(s for j, s in runs)
        if any(
            s.window.clashes(t.window) for i, s in enumerate(slots) for t in slots[:i]
        ):
            why.add("line_busy")
            continue
        inputs = tuple(
            Load(pool, s.window.start, amount, False)
            for j, s in runs
            for pool, amount in j.materials
        )
        left = max(order.amount - output, ZERO)
        swap = any(j.substituted for j, s in runs)
        seen = set()
        for cut in dates:
            if any(s.release > cut for s in slots):
                if cut == dates[-1]:
                    why.add("missed_cutoff")
                continue
            if any(s.through is not None and s.through < cut.date() for s in slots):
                why.add("expired")
                continue
            # Without any new eligible portions, waiting longer cannot free
            # inventory for another order. Keep the earliest such dispatch.
            eligible = tuple(
                i for i, x in enumerate(supplies[order.pool]) if left and x.usable(cut)
            )
            if eligible in seen:
                continue
            seen.add(eligible)
            loads = inputs + ((Load(order.pool, cut, left, True),) if left else ())
            option = Choice(cut, slots, loads, swap)
            conflicts, _ = _allocate((option,), supplies)
            if conflicts:
                if "shared_stock" in conflicts:
                    why.add("stock_short")
                if "shared_material" in conflicts:
                    why.add("materials")
                    for load in inputs:
                        why.update(issues[load.pool])
            else:
                options.append(option)
    options.sort(
        key=lambda x: (x.cut, len(x.slots), tuple(s.window.start for s in x.slots))
    )
    return options, why


def _greedy(orders, menus, supplies, sequence):
    trial = [None] * len(orders)
    for i in sequence:
        for option in menus[i]:
            trial[i] = option
            if not _allocate(trial, supplies)[0]:
                break
            trial[i] = None
    return tuple(trial)


def _metrics(orders, selected, transit):
    delays = []
    tight = 0
    for i, c in enumerate(selected):
        if c is None:
            continue
        delay = (c.cut.date() - orders[i].due).days
        delays.append(max(delay, 0))
        tight += int(delay == 0 and bool(c.slots or i in transit))
    return dict(
        unplaced=len(orders) - len(delays),
        late=sum(d > 0 for d in delays),
        late_days=sum(delays),
        worst_days=max(delays, default=0),
        tight=tight,
    )


def _score(metrics, chosen):
    return (
        metrics["unplaced"],
        metrics["late"],
        metrics["late_days"],
        metrics["worst_days"],
        metrics["tight"],
        tuple(c.cut.date() if c else date.max for c in chosen),
        sum(len(c.slots) for c in chosen if c),
    )


def _search(orders, menus, supplies, seeds, limit):
    """Always evaluate named policies first. Bound enumeration by nodes, not clock."""

    def score(picks):
        conflicts, transit = _allocate(picks, supplies)
        check(not conflicts)
        return _score(_metrics(orders, picks, transit), picks)

    best = min(seeds, key=score)
    best_score = score(best)
    picks = [None] * len(orders)
    nodes = 0

    def visit(i, unplaced, late, days, worst):
        nonlocal nodes, best, best_score
        if (unplaced, late, days, worst) > best_score[:4]:
            return True
        if i == len(orders):
            value = score(picks)
            if value < best_score:
                best, best_score = tuple(picks), value
            return True
        for c in [*menus[i], None]:
            if nodes >= limit:
                return False
            nodes += 1
            picks[i] = c
            if c is not None and _allocate(picks[: i + 1], supplies)[0]:
                continue
            d = max(0, (c.cut.date() - orders[i].due).days) if c else 0
            if not visit(
                i + 1,
                unplaced + int(c is None),
                late + int(d > 0),
                days + d,
                max(worst, d),
            ):
                return False
        return True

    complete = visit(0, 0, 0, 0, 0)
    return best, nodes, complete


def _obstacles(index, selected, menus, supplies, orders):
    """A witness for why the earliest solo option conflicts with this arrangement."""
    if not menus[index]:
        return [], []
    candidate = menus[index][0]
    if candidate == selected[index]:
        return [], []
    other = list(selected)
    other[index] = candidate
    kinds = _allocate(other, supplies)[0]
    peers = set()
    for kind in sorted(kinds):
        # Keep a minimal conflicting subset, not spurious bystanders.
        subset = other.copy()
        for j, c in enumerate(other):
            if j == index or c is None:
                continue
            subset[j] = None
            if kind not in _allocate(subset, supplies)[0]:
                subset[j] = c
                peers.add(orders[j].ref)
    return sorted(kinds), sorted(peers)


def _describe(orders, menus, supplies, reasons, selected, baseline, lanes):
    conflicts, transit = _allocate(selected, supplies)
    check(not conflicts)
    lines = []
    improved = []
    deferred = []
    for i, (order, c, prior) in enumerate(zip(orders, selected, baseline, strict=True)):
        when = c.cut.date() if c else None
        then = prior.cut.date() if prior else None
        if (when or date.max) < (then or date.max):
            improved.append(order.ref)
        elif (when or date.max) > (then or date.max):
            deferred.append(order.ref)
        delay = max(0, (when - order.due).days) if when else None
        conflicts, peers = _obstacles(i, selected, menus, supplies, orders)
        if c is None:
            if menus[i]:
                state = "contested"
            else:
                known = {"materials", "line_busy", "capacity", "expired", "stock_short"}
                state = "blocked" if reasons[i] and reasons[i] <= known else "unknown"
        elif delay:
            state = "late"
        elif c.slots or i in transit:
            state = "tight" if when == order.due else "forecast"
        else:
            state = "ready"
        lines.append(
            dict(
                doc=order.ref,
                priority=order.rank,
                earliest=order.first.isoformat(),
                promised=order.due.isoformat(),
                alone_on=menus[i][0].cut.date().isoformat() if menus[i] else None,
                planned_on=when.isoformat() if when else None,
                state=state,
                days_late=delay,
                review=state not in ("ready", "forecast"),
                reasons=conflicts if menus[i] else sorted(reasons[i]),
                competes_with=peers,
                uses_transit=i in transit,
                uses_substitution=bool(c and c.swapped),
                shifts=[
                    dict(
                        line=lanes[s.window.line],
                        start=s.window.start.isoformat(),
                        end=s.window.end.isoformat(),
                        release=s.release.isoformat(),
                    )
                    for s in c.slots
                ]
                if c
                else [],
            )
        )
    return dict(
        totals=_metrics(orders, selected, transit),
        orders=lines,
        earlier=improved,
        later=deferred,
    )


def compare(data, *, company, revision, members, limit=MAX_NODES):
    """A single decision point, never a general query over existing grants."""
    check(type(limit) is int and 0 < limit <= MAX_NODES)
    with localcontext(Context(prec=42)):
        orders, supplies, issues, now, cutoffs, busy = _problem(
            data, company, revision, members
        )
        menus, reasons = zip(
            *(_choices(o, supplies, issues, now, cutoffs, busy) for o in orders),
            strict=True,
        )
        indices = list(range(len(orders)))
        priority = _greedy(orders, menus, supplies, indices)
        due = _greedy(
            orders, menus, supplies, sorted(indices, key=lambda i: orders[i].due)
        )
        solo = tuple(m[0] if m else None for m in menus)
        conflicts, _ = _allocate(solo, supplies)

        protected = None
        for i, choice in enumerate(priority):
            if menus[i] and (not choice or choice.cut > menus[i][0].cut):
                candidate = _greedy(
                    orders, menus, supplies, [i] + [j for j in indices if j != i]
                )
                if candidate not in (priority, due):
                    protected = candidate
                    break
        seeds = [priority, due] + ([protected] if protected else [])
        best, count, complete = _search(orders, menus, supplies, seeds, limit)
        lines = sorted(
            {slot.window.line for o in orders for job in o.jobs for slot in job.slots}
        )
        aliases = {line: i for i, line in enumerate(lines, 1)}
        variants = {}
        for policy, selected in (
            ("priority", priority),
            ("deadline", due),
            ("coverage", best),
            ("protect", protected),
        ):
            if selected is None:
                continue
            if selected not in variants:
                variants[selected] = dict(
                    policies=[],
                    **_describe(
                        orders, menus, supplies, reasons, selected, priority, aliases
                    ),
                )
            variants[selected]["policies"].append(policy)
        outcomes = list(variants.values())
        return dict(
            advisory_only=True,
            review=bool(conflicts) or any(r["review"] for r in outcomes[0]["orders"]),
            conflicts=sorted(conflicts),
            options=outcomes,
            search_complete=complete,
            visited=count,
        )
