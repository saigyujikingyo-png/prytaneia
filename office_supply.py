"""Bounded, read-only assessment of a single complete dispatch.

No I/O, solver, probability model or default calendar. Only allocated, dated
receipts and booked alternatives for existing production jobs can cover a gap.
This determines an advisory date, never an ERP release or a shipping promise.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import re

ZONE = timezone(timedelta(hours=8))
ZERO = Decimal(0)
MODE = "supply.review.v1"
SCOPE = "prytaneia.delivery.plan"
HEADER = "X-Prytaneia-Supply-SHA256"


def check(condition):
    if not condition:
        raise ValueError("Inconsistent supply evidence")


def fields(row, names):
    check(type(row) is dict and set(row) == set(names.split()))
    return row


def name(value):
    check(
        type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value)
    )
    return value


def qty(value, *, positive=False):
    check(
        type(value) is str
        and re.fullmatch(r"(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,6})?", value)
    )
    amount = Decimal(value)
    check(not positive or amount > ZERO)
    return amount


def day(value):
    check(type(value) is str and len(value) == 10)
    result = date.fromisoformat(value)
    check(result.isoformat() == value)
    return result


def stamp(value):
    check(type(value) is str and len(value) == 25)
    result = datetime.fromisoformat(value)
    check(result.tzinfo == ZONE and result.isoformat(timespec="seconds") == value)
    return result


def rows(items, limit, *, required=False):
    check(type(items) is list and int(required) <= len(items) <= limit)
    ids = set()
    for item in items:
        check(type(item) is dict)
        key = name(item.get("id"))
        check(key not in ids)
        ids.add(key)
    return items


def quantity_by_pool(result, pool, amount):
    result[pool] = result.get(pool, ZERO) + amount


@dataclass(frozen=True)
class Portion:
    pool: str
    amount: Decimal
    ready: datetime
    through: date | None
    origin: str

    def usable(self, when):
        return self.ready <= when and (
            self.through is None or self.through >= when.date()
        )


@dataclass(frozen=True)
class Window:
    line: str
    start: datetime
    end: datetime

    def clashes(self, other):
        return (
            self.line == other.line
            and self.start < other.end
            and other.start < self.end
        )


@dataclass(frozen=True)
class Slot:
    window: Window
    release: datetime | None
    capacity: Decimal
    status: str
    through: date | None


@dataclass(frozen=True)
class Job:
    pool: str
    output: Decimal
    priority: int
    status: str
    materials: tuple
    slots: tuple
    substituted: bool
    pending: bool


@dataclass(frozen=True)
class Decision:
    state: str
    planned_on: str | None
    days_late: int | None
    review: bool


@dataclass(frozen=True)
class Estimate:
    """Only these non-identifying derived facts survive a verified request."""

    dates: tuple
    reasons: tuple
    state: str
    conditional: tuple = ()

    def desk(self):
        # This is the separately authorized analyst. No downstream commitment.
        return dict(
            state=self.state,
            planned_on=self.dates[0] if self.dates else None,
            reasons=list(self.reasons),
            advisory_only=True,
        )

    def compare(self, earliest, promised):
        # Both dates belong to the dispatching team and never go to the ERP.
        floor, deadline = day(earliest), day(promised)
        check(floor <= deadline)
        candidate = next((d for d in self.dates if day(d) >= floor), None)
        if candidate is None:
            return Decision(
                self.state if not self.dates else "unknown", None, None, True
            )
        delta = (day(candidate) - deadline).days
        if delta > 0:
            return Decision("late", candidate, delta, True)
        if delta == 0 and candidate in self.conditional:
            return Decision("tight", candidate, 0, True)
        return Decision(
            "forecast" if candidate in self.conditional else "ready",
            candidate,
            0,
            False,
        )


def _through(row):
    return day(row["through"]) if row["through"] is not None else None


def _window(row):
    lane, start, end = name(row["line"]), stamp(row["start"]), stamp(row["end"])
    check(start < end)
    return Window(lane, start, end)


@dataclass(frozen=True)
class Stock:
    sku: str
    warehouse: str
    unit: str
    available: str | None
    through: str | None


def stock_pools(data, now, witnessed):
    """One source-supplied pool per product. Never add two previews of it."""
    stocks, inventory, issues = {}, [], {}
    products, skus = set(), set()
    for row in rows(data["stocks"], 24, required=True):
        fields(row, "id sku product warehouse unit quantity through")
        k = row["id"]
        # Multiple warehouse/SKU projections of one product may share a
        # product-wide ceiling. A source must consolidate that pool first.
        product, sku = name(row["product"]), name(row["sku"])
        check(product not in products and sku not in skus)
        products.add(product)
        skus.add(sku)
        name(row["warehouse"])
        name(row["unit"])
        amount = row["quantity"]
        through = _through(row)
        if k in witnessed:
            item = witnessed[k]
            check(
                amount is None
                and row["warehouse"] == item.warehouse
                and sku == item.sku
                and row["unit"] == item.unit
            )
            amount = item.available
            if item.through is not None:
                bound = day(item.through)
                through = min(through, bound) if through else bound
        stocks[k] = row["unit"]
        issues[k] = set()
        if amount is None:
            issues[k].add("check_stock")
        else:
            inventory.append(Portion(k, qty(amount), now, through, "stock"))
    check(witnessed.keys() <= stocks.keys())
    return stocks, inventory, issues


def arrivals(data, stocks, inventory, issues, now):
    # Quantities already received are never added back to stock. Every
    # cancellation/receipt must be attributable before using a partial load.
    seen = set()
    for po in rows(data["purchases"], 32):
        fields(po, "id pool unit ordered received cancelled loads")
        pool = name(po["pool"])
        check(pool in stocks and po["unit"] == stocks[pool])
        ordered, received, cancelled = (
            qty(po[k]) for k in ("ordered", "received", "cancelled")
        )
        check(ordered > 0 and received + cancelled <= ordered)
        outstanding = ordered - received - cancelled
        portions = []
        total = done = aborted = ZERO
        for load in rows(po["loads"], 16):
            fields(
                load,
                "id basis sent received cancelled departed eta release through status",
            )
            check(load["id"] not in seen)
            seen.add(load["id"])
            sent = qty(load["sent"], positive=True)
            accepted, stopped = qty(load["received"]), qty(load["cancelled"])
            remainder = sent - accepted - stopped
            check(remainder >= 0)
            total += remainder
            done += accepted
            aborted += stopped
            check(load["status"] in ("allocated", "hold", "unallocated"))
            basis = load["basis"]
            check(basis in ("carrier", "dispatch", "expected"))
            left, eta, release = (
                stamp(load[k]) if load[k] is not None else None
                for k in ("departed", "eta", "release")
            )
            through = _through(load)
            if basis == "expected":
                check(left is None and accepted == 0)
            else:
                check(left is not None and left <= now and (eta is None or left <= eta))
            check(release is None or (eta is not None and release >= eta))
            if not remainder:
                continue
            if basis == "expected":
                issues[pool].add("no_dispatch_proof")
            elif load["status"] != "allocated":
                issues[pool].add("receipt_not_allocated")
            elif eta is None or release is None or eta <= now:
                issues[pool].add("check_arrival_and_release")
            else:
                portions.append(Portion(pool, remainder, release, through, "transit"))
        check(done <= received and aborted <= cancelled and total <= outstanding)
        if (done != received or aborted != cancelled) and portions:
            issues[pool].add("match_receipts")
        else:
            inventory.extend(portions)
        if total < outstanding:
            issues[pool].add("no_dispatch_proof")


def jobs_for(data, stocks, demand):
    jobs = []
    approved, priorities, slots = set(), set(), set()
    for row in rows(data["works"], 16):
        fields(row, "id pool unit output priority status materials substitutions slots")
        output = name(row["pool"])
        check(output in demand and row["unit"] == stocks[output])
        order = row["priority"]
        check(type(order) is int and 1 <= order <= 9999 and order not in priorities)
        priorities.add(order)
        check(row["status"] in ("allocated", "planned", "hold", "cancelled"))
        lines = {}

        def material(item):
            k = name(item["pool"])
            # One stage. A work order cannot consume a future output, including its own.
            check(k in stocks and k not in demand and stocks[k] == item["unit"])
            return k

        for item in rows(row["materials"], 24, required=True):
            fields(item, "id pool unit quantity")
            lines[item["id"]] = (material(item), qty(item["quantity"], positive=True))
        amounts = {}
        substituted = pending = False
        for swap in rows(row["substitutions"], 24):
            fields(swap, "id replaces original pool actual unit state")
            check(swap["id"] not in approved)
            approved.add(swap["id"])
            source = name(swap["replaces"])
            check(source in lines)
            k, original = lines[source]
            alt = material(swap)
            check(k != alt)
            remove = qty(swap["original"], positive=True)
            add = qty(swap["actual"], positive=True)
            check(swap["state"] in ("confirmed", "proposed", "withdrawn"))
            if swap["state"] == "confirmed":
                check(original >= remove)
                lines[source] = (k, original - remove)
                quantity_by_pool(amounts, alt, add)
                substituted = True
            elif swap["state"] == "proposed":
                pending = True
        for k, remaining in lines.values():
            if remaining:
                quantity_by_pool(amounts, k, remaining)
        candidates = []
        for option in rows(row["slots"], 16):
            fields(option, "id line start end capacity release status through")
            check(option["id"] not in slots)
            slots.add(option["id"])
            window = _window(option)
            release = (
                stamp(option["release"]) if option["release"] is not None else None
            )
            check(release is None or release >= window.end)
            check(option["status"] in ("booked", "tentative", "cancelled"))
            candidates.append(
                Slot(
                    window,
                    release,
                    qty(option["capacity"]),
                    option["status"],
                    _through(option),
                )
            )
        candidates.sort(
            key=lambda option: (
                option.window.start,
                option.window.end,
                option.window.line,
            )
        )
        jobs.append(
            Job(
                output,
                qty(row["output"], positive=True),
                order,
                row["status"],
                tuple(sorted(amounts.items())),
                tuple(candidates),
                substituted,
                pending,
            )
        )
    return sorted(jobs, key=lambda j: j.priority)


def _take(remaining, portions, when, need):
    """Try the entire material list together. A failed slot consumes nothing."""
    saved = remaining.copy()
    used = set()
    for k, amount in need:
        for index, part in enumerate(portions.get(k, ())):
            if part.usable(when):
                take = min(amount, saved[k, index])
                if take:
                    saved[k, index] -= take
                    amount -= take
                    used.add(part.origin)
            if not amount:
                break
        if amount:
            return None
    remaining.update(saved)
    return used


def _candidate(cut, now, demand, portions, issues, jobs, busy):
    """Try only declared, allocated windows, in the dispatcher's fixed priority."""
    needs = demand.copy()
    good, problems = set(), set()
    remaining = {
        (k, i): part.amount
        for k, group in portions.items()
        for i, part in enumerate(group)
    }
    for k in needs:
        for part in portions.get(k, ()):
            if part.usable(cut):
                used = min(needs[k], part.amount)
                if used:
                    needs[k] -= used
                    good.add(part.origin)
    occupied = list(busy)
    for job in jobs:
        if not needs[job.pool] or job.status == "cancelled":
            continue
        if job.status != "allocated":
            problems.add("verify_allocation")
            continue
        delays = set()
        if not job.slots:
            problems.add("missing_schedule")
        for rank, slot in enumerate(job.slots):
            w = slot.window
            if slot.status == "cancelled":
                continue
            if slot.status != "booked" or w.start < now:
                problems.add("verify_slot")
                continue
            if slot.capacity < job.output:
                problems.add("capacity")
                delays.add("capacity")
                continue
            if any(w.clashes(other) for other in occupied):
                problems.add("line_busy")
                delays.add("line_busy")
                continue
            if not slot.release:
                problems.add("check_final_release")
                continue
            if slot.release > cut:
                problems.add("missed_cutoff")
                continue
            if slot.through is not None and cut.date() > slot.through:
                problems.add("expired")
                continue
            if any("check_stock" in issues[k] for k, _ in job.materials):
                problems.add("check_stock")
                continue
            used = _take(remaining, portions, w.start, job.materials)
            if used is None:
                problems.add("materials")
                if job.pending:
                    problems.add("substitution_pending")
                for pool, amount in job.materials:
                    if (
                        sum(
                            (
                                remaining[pool, i]
                                for i, p in enumerate(portions.get(pool, ()))
                                if p.usable(w.start)
                            ),
                            ZERO,
                        )
                        < amount
                    ):
                        problems.update(issues[pool])
                        if any(
                            p.origin == "transit" and p.ready > w.start
                            for p in portions[pool]
                        ):
                            delays.add("receipt_after_start")
                            problems.add("receipt_after_start")
                continue
            good.update(used)
            good.add("production")
            if job.substituted:
                good.add("substitution")
            if rank:
                good.add("later_slot")
                good.update(delays)
            occupied.append(w)
            needs[job.pool] = max(ZERO, needs[job.pool] - job.output)
            break
    for k, amount in needs.items():
        if amount:
            problems.update(issues[k])
    if any(needs.values()):
        return False, problems or {"uncovered"}
    return True, good


def calendar(data):
    now = stamp(data["as_of"])
    check(type(data["cutoffs"]) is list and len(data["cutoffs"]) <= 45)
    cutoffs = [stamp(c) for c in data["cutoffs"]]
    check(all(0 <= (c.date() - now.date()).days <= 90 for c in cutoffs))
    check(all(x.date() < y.date() for x, y in zip(cutoffs, cutoffs[1:])))
    busy = []
    for row in rows(data["busy"], 64):
        fields(row, "id line start end")
        busy.append(_window(row))
    return now, cutoffs, busy


def assess(data, *, query, document, revision, available, available_through=None):
    """Exact single-snapshot inputs. The primary balance is always external."""
    fields(
        data,
        "schema company document revision as_of cutoffs stocks lines purchases works busy",
    )
    check(
        data["schema"] == MODE
        and data["company"] == query["company_code"]
        and name(data["document"]) == name(document)
    )
    check(
        type(data["revision"]) is int
        and type(revision) is int
        and data["revision"] == revision
        and 0 < revision < 2**63
    )
    now, cutoffs, busy = calendar(data)
    with localcontext() as context:
        context.prec = 42
        main = Stock(
            query["sku_code"],
            query["warehouse_code"],
            query["unit"],
            available,
            available_through,
        )
        stocks, inventory, issues = stock_pools(data, now, {"main": main})
        demand = {}
        for line in rows(data["lines"], 32, required=True):
            fields(line, "id pool quantity unit")
            k = name(line["pool"])
            check(k in stocks and line["unit"] == stocks[k])
            quantity_by_pool(demand, k, qty(line["quantity"], positive=True))
        check(demand.get("main") == qty(query["required_quantity"], positive=True))
        arrivals(data, stocks, inventory, issues, now)
        jobs = jobs_for(data, stocks, demand)
        if any("check_stock" in issues[k] for k in demand):
            return Estimate((), ("check_stock",), "unknown")
        portions = {k: [] for k in stocks}
        for p in inventory:
            portions[p.pool].append(p)
        for group in portions.values():
            group.sort(
                key=lambda p: (p.origin != "stock", p.through or date.max, p.ready)
            )
        choices = []
        conditional = []
        reasons = None
        last = {"calendar"}
        for cut in cutoffs:
            if cut < now:
                continue
            success, flags = _candidate(cut, now, demand, portions, issues, jobs, busy)
            if not success:
                last = flags
                continue
            choices.append(cut.date().isoformat())
            if flags != {"stock"}:
                conditional.append(choices[-1])
            if reasons is None:
                reasons = flags
        if choices:
            return Estimate(
                tuple(choices),
                tuple(sorted(reasons)),
                "ready" if reasons == {"stock"} else "forecast",
                tuple(conditional),
            )
        certain = {"uncovered", "materials", "capacity", "expired", "line_busy"}
        return Estimate(
            (), tuple(sorted(last)), "blocked" if last <= certain else "unknown"
        )
