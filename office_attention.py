"""Default-off, host-private attention trial. No delivery capability or staff RPC."""

from collections import Counter, deque
from dataclasses import dataclass
from threading import Thread
import time

from central import Obsolete, Rejected
from office_attention_cycle import FOLLOW, turn
from office_attention_policy import (
    COST,
    IMPACT,
    REPEAT_SECONDS,
    assess,
    groups,
    priority,
    related,
    render,
    signature,
    worthwhile,
)
from office_attention_receipts import Deferred, Dispatch, Ticket, Unknown
from office_attention_sources import (
    HOST,
    Incomplete,
    Scope,
    next_activation,
    precedent,
    projections,
    read,
)
from office_library import _receipt, digest
from office_reminders import _purpose
from office_resume import start
from office_workflow import visible


@dataclass(frozen=True)
class Signal:
    token: str
    until: float
    impact: float


@dataclass(frozen=True)
class Claim:
    scope: Scope
    snapshot: tuple
    changes: tuple
    covered: tuple
    peak: float
    cycle: int
    admission: int
    until: float
    deadline: float


@dataclass(frozen=True)
class Candidate:
    basis: tuple
    reason: str
    precedent: str | None = None


class Attention:
    """One observer per isolated host. Capture under the Office condition.

    Original workflows continue to run independently. Only authorized handles
    survive a cycle. The disposable worker never writes to Office.
    """

    def __init__(
        self,
        app,
        scopes=(),
        *,
        enabled=False,
        mode="selective",
        judge=None,
        receipts=None,
        capacity=64,
        budget=1024,
        cost=None,
    ):
        self.a, self.enabled = app, False
        self.stats = Counter()
        self.pending, self.active, self.finished, self.results = {}, {}, {}, {}
        self.repeats = {}
        self.mode = mode
        self.capacity = capacity
        self.cost = COST.copy() if cost is None else cost.copy()
        self.cycle = 0
        self.incomplete = set()
        self.turns = Dispatch(
            receipts, judge, self.stats, clock=app.now, ceiling=budget
        )
        self.scopes = deque()
        if enabled is not True:
            return
        with app.cv:
            marker = _receipt(app, "local-operator", HOST, "sandbox")
            if (
                app.stopping
                or app._session_check.get() is not None
                or not marker
                or marker.get("synthetic") is not True
                or mode not in ("all", "selective", "structured")
                or not 1 <= len(scopes) <= 10
                or len(set(scopes)) != len(scopes)
                or any(type(s) is not Scope for s in scopes)
                or type(capacity) is not int
                or not 1 <= capacity <= 64
                or (judge is not None and receipts is None)
            ):
                raise ValueError(
                    "Expected a private synthetic host and bounded observer"
                )
            self.start = marker["start"]
            self.scopes.extend(scopes)
            self.day = start(app.now())
            self.enabled = True

    def _host(self):
        return (
            self.enabled and not self.a.stopping and self.a._session_check.get() is None
        )

    def close(self):
        with self.a.cv:
            self.enabled = False
            self.cycle += 1
            self.turns.foreground(True)
            self.turns.parents.clear()
            for items in (
                self.pending,
                self.finished,
                self.results,
                self.active,
                self.repeats,
            ):
                items.clear()
            self.incomplete.clear()
            self.a.cv.notify_all()

    def foreground(self, busy):
        with self.a.cv:
            self.turns.foreground(busy)
            self.a.cv.notify_all()

    def _current(self, scope, live):
        keep = self.results.setdefault(scope, {})
        for key, candidate in tuple(keep.items()):
            if not self._matches(live, candidate.basis):
                del keep[key]
                self.stats["invalidated"] += 1
        self.finished.setdefault(scope, set()).intersection_update(live)
        pending = self.pending.setdefault(scope, {})
        by_doc = {e.doc: e for e in live}
        now = self.a.now()
        for e, previous in tuple(pending.items()):
            retained = tuple(mark for mark in previous if mark.until > now)
            if e in live:
                pending[e] = retained
                continue
            del pending[e]
            self.stats["superseded"] += 1
            newer = by_doc.get(e.doc)
            # Keep only scoped, unexpired opaque references to a direct
            # predecessor. A withdrawal or re-grant clears the whole chain.
            if (
                newer
                and newer.parent == e.version
                and newer.revision > e.revision
                and newer.generation[:2] == e.generation[:2]
                and newer.generation[3] == e.generation[3]
                and retained
            ):
                pending[newer] = self._fold(newer, retained)
                self.stats["events"] += 1
        self.repeats[scope] = {
            doc: x
            for doc, x in self.repeats.get(scope, {}).items()
            if any(e.doc == doc and e.generation == x[3] for e in live)
        }

    def _fold(self, event, previous=()):
        mark = Signal(
            event.token, event.until, 1.0 if event.urgent else IMPACT[event.kind]
        )
        if len(previous) >= 64:
            # Do not silently discard an unseen severe change. Preserve
            # the peak and newest available references when saturated.
            self.stats["dropped_refs"] += 1
            lowest = min(range(len(previous)), key=lambda i: previous[i].impact)
            previous = previous[:lowest] + previous[lowest + 1 :]
        return (*previous, mark)

    @staticmethod
    def _matches(snapshot, basis):
        return set(basis) <= set(snapshot) and (
            basis[0].kind != "pack_order" or related(snapshot, basis[0]) == basis
        )

    def capture(self):
        """Called after commit or an expiry. A capture never acknowledges work."""
        a = self.a
        with a.cv:
            if not self._host() or a.db.in_transaction:
                return
            if self.day != start(a.now()):
                self.day = start(a.now())
                self.repeats.clear()
                self.stats["day_changes"] += 1
            for scope in self.scopes:
                try:
                    live = projections(a, scope)
                    self._current(scope, live)
                except Incomplete:
                    self.incomplete.add(scope)
                    for cache in (
                        self.results,
                        self.repeats,
                        self.pending,
                        self.finished,
                        self.active,
                    ):
                        cache.pop(scope, None)
                    self.stats["incomplete"] += 1
                    continue
                pending = self.pending[scope]
                fresh = [
                    e
                    for e in live
                    if e not in pending and e not in self.finished[scope]
                ]
                available = self.capacity - len(pending)
                for e in fresh[:available]:
                    pending[e] = self._fold(e)
                    self.stats["events"] += 1
                if len(fresh) > available:
                    self.stats["overflow"] += len(fresh) - available
                    self.incomplete.add(scope)
                else:
                    self.incomplete.discard(scope)
                self.stats["peak_backlog"] = max(
                    self.stats["peak_backlog"], self.backlog
                )

    @property
    def backlog(self):
        return sum(map(len, self.pending.values()))

    def claim(self):
        with self.a.cv:
            self.capture()
            if not self._host():
                return
            for _ in range(len(self.scopes)):
                s = self.scopes[0]
                self.scopes.rotate(-1)
                if s in self.active or not self.pending.get(s):
                    continue
                try:
                    snapshot = projections(self.a, s)
                except Incomplete:
                    continue
                changes = tuple(e for e in self.pending[s] if e in snapshot)
                if not changes:
                    continue
                # In the all-event comparison each change gets its own turn.
                if self.mode == "all":
                    changes = changes[:1]
                until = min(self.a.now() + 120, *(e.until for e in changes))
                covered = tuple(mark for e in changes for mark in self.pending[s][e])
                peak = max(mark.impact for mark in covered)
                item = Claim(
                    s,
                    snapshot,
                    changes,
                    covered,
                    peak,
                    self.cycle,
                    self.turns.epoch,
                    until,
                    time.monotonic() + 120,
                )
                self.active[s] = item
                self.stats["batches"] += 1
                return item

    def current(self, item, basis=()):
        with self.a.cv:
            if not (
                self._host()
                and self.active.get(item.scope) is item
                and item.cycle == self.cycle
                and self.a.now() < item.until
                and time.monotonic() < item.deadline
            ):
                return False
            try:
                live = projections(self.a, item.scope)
                if basis:
                    return self._matches(live, basis)
                return set(item.changes) <= set(live)
            except (Incomplete, Rejected):
                return False

    def prepare(self, item):
        """Read only the selected neighborhood, outside the Office writer."""
        if not self.current(item):
            raise Obsolete("Stale claim")
        parts = tuple(groups(item.snapshot, item.changes))
        values = {
            e: read(self.a, e) for e in dict.fromkeys(e for b in parts for e in b)
        }
        self.stats["reads"] += len(values)
        checks = tuple(assess(b, values, self.start) for b in parts)
        return checks, values

    def _priority(self, item, check, values):
        now = self.a.now()
        first = check.basis[0]
        sig = signature(check, values)
        old = self.repeats[item.scope].get(first.doc)
        count = 0
        if (
            old
            and old[0] == sig
            and now < old[1] + REPEAT_SECONDS
            and old[3] == first.generation
        ):
            count = min(16, old[2] + 1)
            self.stats["repeated_value"] += 1
        strength = priority(
            check, set(check.basis).intersection(item.changes), now, count
        )
        self.stats["max_priority_milli"] = max(
            self.stats["max_priority_milli"], round(1000 * strength)
        )
        return strength, (sig, now, count, first.generation)

    def _ask(self, item, check, values, strength, prior):
        selective = worthwhile(check, strength, self.cost)
        if self.mode != "all" and (self.mode == "structured" or not selective):
            self.stats["rule_stops"] += 1
            return None
        self.stats["model_selected"] += 1
        basis = check.basis
        actor = item.scope
        job = digest([actor.actor, actor.company, actor.purpose, basis[0].doc])
        binding = digest([[e.token for e in basis], prior])
        evidence = [(e.kind, values[e]) for e in basis]

        expires, deadline = item.until, item.deadline

        def current():
            return (
                not self.turns.busy
                and self.a.now() < expires
                and time.monotonic() < deadline
                and self.turns.epoch == item.admission
                and self.current(item, basis)
                and (not prior or precedent(self.a, basis[0]) == prior)
            )

        try:
            view = turn(
                evidence, check.reason, case=len(evidence) + 1 if prior else None
            )
        except ValueError:
            self.stats["withheld_source"] += 1
            return None
        choice = self.turns.choose(
            Ticket(job, binding, 1, expires, deadline), view, current, item.admission
        )
        if choice and choice["action"] in FOLLOW:
            expires, deadline = self.turns.parents.pop(job, (expires, deadline))
            if not current():
                raise Obsolete("No continuation")
            follow = dict(action=choice["action"], refs=choice["refs"])
            if choice["action"] == "ACT":
                (ref,) = choice["refs"]
                e = basis[ref - 1]
                if read(self.a, e) != values[e]:
                    raise Obsolete("Changed original")
                self.stats["reads"] += 1
                follow["verified"] = ref
            elif choice["action"] == "RECALL":
                if not prior or precedent(self.a, basis[0]) != prior:
                    raise Obsolete("No authorized prior")
                follow["reference_only"] = prior[1]
                self.stats["reads"] += 1
            view = turn(evidence, check.reason, followup=follow)
            choice = self.turns.choose(
                Ticket(job, binding, 2, expires, deadline),
                view,
                current,
                item.admission,
            )
        return choice

    def finish(self, item, prepared=None):
        """Acknowledge exactly the covered references at a final live fence."""
        a, s = self.a, item.scope
        try:
            if not self.current(item):
                raise Obsolete("Obsolete before decision")
            if self.turns.busy or item.admission != self.turns.epoch:
                self.stats["foreground_deferred"] += 1
                raise Deferred
            if type(self.turns.remaining) is not int or self.turns.remaining <= 0:
                self.stats["budget_rejected"] += 1
                raise Deferred
            checks, values = prepared if prepared is not None else self.prepare(item)
            decisions = []
            for check in checks:
                with a.cv:
                    if not self.current(item, check.basis):
                        raise Obsolete("Superseded before interpretation")
                    strength, signal = self._priority(item, check, values)
                prior = (
                    precedent(a, check.basis[0])
                    if check.reason == "applicability" and self.mode != "structured"
                    else None
                )
                try:
                    choice = self._ask(item, check, values, strength, prior)
                except Unknown:
                    choice = None
                keep = check.reason in ("shortfall", "unit") or (
                    check.reason == "applicability"
                    and choice
                    and choice["action"] == "ASK"
                )
                decisions.append((check, signal, keep, prior))
            with a.cv:
                if (
                    not self.current(item)
                    or self.turns.epoch != item.admission
                    or self.turns.busy
                    or not all(self.current(item, c.basis) for c in checks)
                    or any(
                        p and precedent(a, c.basis[0]) != p for c, _, _, p in decisions
                    )
                ):
                    raise Obsolete("Superseded before commit")
                for check, signal, keep, prior in decisions:
                    doc = check.basis[0].doc
                    self.repeats[s][doc] = signal
                    if keep:
                        self.results[s][doc] = Candidate(
                            check.basis, check.reason, prior[0] if prior else None
                        )
                        self.stats["recorded"] += 1
                    else:
                        self.results[s].pop(doc, None)
                for e in item.changes:
                    self.pending[s].pop(e, None)
                    self.finished[s].add(e)
                self.stats["covered"] += len(item.changes)
                self.stats["coalesced"] += sum(
                    mark.until > a.now() for mark in item.covered
                ) - len(item.changes)
                self.stats["peak_impact_milli"] = max(
                    self.stats["peak_impact_milli"], round(1000 * item.peak)
                )
            return "covered"
        except Deferred:
            return "pending"
        except (Obsolete, Rejected):
            self.stats["stale_blocked"] += 1
            return "stale"
        except (Incomplete, OSError, ValueError):
            self.stats["incomplete"] += 1
            return "incomplete"
        finally:
            with a.cv:
                if self.active.get(s) is item:
                    del self.active[s]

    def drain(self, limit=64):
        """Caller may schedule a fresh activation on work, time or budget change."""
        held = set()
        for _ in range(limit):
            item = self.claim()
            if item is None:
                break
            outcome = self.finish(item)
            if outcome in ("pending", "incomplete"):
                held.add(item.scope)
                if len(held) >= sum(bool(p) for p in self.pending.values()):
                    break
            elif outcome == "stale" and not self.enabled:
                break

    def inspect(self, scope):
        """Private lab readback, never a desktop API or delivery envelope."""
        a = self.a
        with a.cv:
            self.capture()
            if not self._host() or scope not in self.scopes or scope in self.incomplete:
                return ()
            candidates = tuple(self.results.get(scope, {}).values())
        rows = []
        for candidate in candidates:
            try:
                values = {e: read(a, e) for e in candidate.basis}
                check = assess(candidate.basis, values, self.start)
                if check.reason != candidate.reason:
                    continue
                rows.append(
                    dict(
                        kind=check.kind,
                        reason=check.reason,
                        gap=check.gap,
                        sources=len(check.basis),
                        due=check.due,
                        text=render(check, values),
                        central="unregistered",
                    )
                )
            except (Obsolete, Incomplete, Rejected, OSError):
                return ()
        with a.cv:
            if not self._host() or candidates != tuple(
                self.results.get(scope, {}).values()
            ):
                return ()
            try:
                live = projections(a, scope)
                for candidate in candidates:
                    if not self._matches(live, candidate.basis):
                        return ()
                    if candidate.precedent:
                        prior = precedent(a, candidate.basis[0])
                        if not prior or prior[0] != candidate.precedent:
                            return ()
            except (Incomplete, Obsolete, Rejected):
                return ()
            return tuple(rows)

    def formal(self, actor):
        """All-event control on an existing workflow, never a reminder trigger."""
        a = self.a

        def present():
            with a.cv:
                if not self._host():
                    return
                board = visible(a, actor, shared_only=True)
                if board["limited"] or len(board["matters"]) != 1:
                    return
                row = board["matters"][0]
                if len(row["sources"]) != 2 or row["state"] == "verify":
                    return
                return row

        if not self._host():
            return
        row = present()
        if row is None:
            self.stats["ineligible"] += 1
            return
        self.stats["formal_events"] += 1
        if self.mode != "all":
            self.stats["rule_stops"] += 1
            return
        epoch, deadline = self.turns.epoch, time.monotonic() + 120

        def current():
            return (
                not self.turns.busy
                and self.turns.epoch == epoch
                and time.monotonic() < deadline
                and present() == row
            )

        evidence = [
            (s["side"], {k: s["note"][k] for k in ("sku", "date", "quantity", "unit")})
            for s in row["sources"]
        ]
        view = turn(evidence, "review" if _purpose(actor, row) else None)
        job = Ticket(
            digest([actor, row["company"], row["id"]]),
            row["revision"],
            1,
            a.now() + 120,
            deadline,
        )
        try:
            self.turns.choose(job, view, current, epoch)
        except (Unknown, Deferred, Obsolete):
            self.stats["formal_unsettled"] += 1


class Resident:
    """Separate opt-in condition worker. Never occupies the shift reader."""

    def __init__(self, observer):
        self.observer = observer
        self.thread = Thread(target=self._run, name="attention-lab", daemon=True)

    def __enter__(self):
        if not self.observer.enabled:
            raise ValueError("Observer is off")
        self.thread.start()
        return self.observer

    def __exit__(self, *_):
        self.observer.close()
        self.thread.join(10)
        if self.thread.is_alive():
            raise RuntimeError("Attention call is still returning")

    def _run(self):
        o, a = self.observer, self.observer.a
        previous = None
        while True:
            with a.cv:
                while True:
                    if not o._host():
                        return
                    try:
                        wake = next_activation(a, o.scopes)
                    except Incomplete:
                        wake = a._presence.boundary()
                    stamp = (
                        a.checkpoint(),
                        wake,
                        o.turns.epoch,
                        o.turns.busy,
                        o.turns.remaining,
                    )
                    if stamp != previous or a.now() >= stamp[1]:
                        break
                    a.cv.wait(max(0, stamp[1] - a.now()))
                previous = stamp
            o.drain()
            with a.cv:
                a.cv.notify_all()
