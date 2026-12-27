"""Prepare a personal shift from current releases. No inbox sends or second writer."""

import json
import sqlite3
import threading
import time

from central import Rejected, encode
from office_briefing import ACTION_LIMIT, _fingerprint
from office_files import fail, finite


def _order(items, links, shared, expiring, *, stock=None):
    """Coalesce only identical work. Preserve every underlying cue for inspection."""
    by_ref = {i["ref"]: i for i in items}
    if len(by_ref) != len(items):
        fail(409, "Overlapping work references")
    comparisons = {
        (i["doc"], i["comparison"]): i["ref"]
        for i in items
        if i.get("comparison") and i["action"] == "coordinate"
    }
    groups = {}
    for ref, detail in shared.items():
        for demand in detail["demands"]:
            for row in demand["orders"]:
                key = row["doc"], row["comparison"]
                if key in comparisons:
                    groups[comparisons[key]] = ref
    # A group can cover an existing single ERP shortage. Keep the individual
    # link in the agenda. Never fold in an unrelated slot or a delivery repair.
    by_input = {
        (job["doc"], job["slot"]): ref
        for ref, detail in (stock or {}).items()
        for job in detail.get("jobs", ())
    }
    if by_input:
        for item in items:
            if item["action"] == "coordinate" and len(item.get("affected", ())) == 1:
                match = by_input.get((item["doc"], item["affected"][0]))
                if match:
                    groups[item["ref"]] = match
    assignments = {
        draft: ref for ref, draft in links.items() if "assignment" in by_ref[ref]
    }
    for ref, draft in links.items():
        if draft in assignments and by_ref[ref]["action"] in ("review", "await_review"):
            groups[ref] = assignments[draft]

    buckets = {}
    for item in items:
        child = item["ref"]
        ref = groups.get(child, child)
        parent = by_ref[ref]
        bucket = buckets.setdefault(
            ref, dict(action=parent["action"], priority=parent["priority"], refs=[ref])
        )
        if child != ref:
            bucket["refs"].append(child)
        bucket["priority"] = min(bucket["priority"], item["priority"])
        if child in expiring:
            bucket["before_return"] = True
            bucket["priority"] = min(bucket["priority"], 2)
    # A volunteer on a shared shortage has not taken each order as well.
    # Open the urgent cue itself, keeping the group first on a tie.
    for ref, bucket in buckets.items():
        if ref in shared or (stock and ref in stock):
            bucket["refs"].sort(
                key=lambda r: min(by_ref[r]["priority"], 2 if r in expiring else 4)
            )
    return sorted(buckets.values(), key=lambda x: x["priority"])


class ShiftPreparation:
    def _expiring(self, actor, until):
        """Same rights as basis.get or the caller's own current decision."""
        rows = self.db.execute(
            """SELECT DISTINCT p.doc FROM release_plans p
             JOIN attestations a ON a.doc=p.doc
             WHERE (a.issuer=? OR EXISTS(SELECT 1 FROM team_members t
                  WHERE t.team=p.recipients AND t.person=?))
             AND a.expires>? AND a.expires<=?
             AND a.id=(SELECT max(id) FROM attestations WHERE doc=a.doc AND slot=a.slot)
             ORDER BY p.doc""",
            (actor, actor, self.now(), until),
        )
        result = []
        for (doc,) in rows:
            plan = self._plan(doc)
            receiving = self._coordinator(actor, plan) and self.allowed(
                actor, doc, "discover"
            )
            for rule in self._slots(doc):
                d = self._latest_decision(doc, rule["slot"])
                if (
                    not d
                    or d["expires"] is None
                    or not self.now() < d["expires"] <= until
                ):
                    continue
                issuing = actor == d["issuer"]
                if not issuing and not receiving:
                    continue
                field = self._latest_field(
                    rule["head"], rule["topic"], metadata_only=True
                )
                ceiling = self._upstream(rule, verify=True)
                if (
                    ceiling is None
                    or d["expires"] > ceiling
                    or not self._released(rule, d, field, verify=True)
                ):
                    continue
                if len(result) >= ACTION_LIMIT:
                    fail(409, "Too many expiring releases for one view")
                result.append(
                    dict(
                        doc=doc,
                        slot=rule["slot"],
                        expires=d["expires"],
                        priority=2,
                        action="review_release" if issuing else "check_expiry",
                        ref=_fingerprint(
                            [
                                "expiry",
                                actor,
                                doc,
                                None if issuing else plan["epoch"],
                                rule["slot"],
                                d["id"],
                            ]
                        ),
                    )
                )
        return sorted(result, key=lambda x: x["expires"])

    def _day(
        self, actor, return_at, *, ahead=False, shared_details=None, stock_details=None
    ):
        # Caller holds the authority lock. Even on a warm read the current
        # view and its permissions must match before using the saved order.
        mark = self._mark(actor)
        if return_at is None and mark:
            return_at = mark["return_at"]
        links, deadlines = {}, {}
        details = {} if shared_details is None else shared_details
        stock = {} if stock_details is None else stock_details
        view, _ = self._brief(
            actor,
            shared_details=details,
            links=links,
            deadlines=deadlines,
            stock_details=stock,
        )
        future = return_at is not None and self.now() < return_at
        extras = self._expiring(actor, return_at) if future else []
        if "intake" in view:
            intake = view["intake"]
            extras.append(
                dict(
                    action="check_intake",
                    priority=3,
                    ref=_fingerprint(["intake", actor, view["revision"]]),
                    expires=intake["first_expiry"],
                )
            )
        deadlines.update({r["ref"]: r["expires"] for r in extras})
        expiring = sorted(k for k, d in deadlines.items() if future and d <= return_at)
        revision = _fingerprint(
            ["workday.v1", actor, view["revision"], return_at, extras, expiring]
        )
        old = self._prepared.get(actor)
        if old and old[0] == revision:
            agenda = json.loads(old[1])
        else:
            agenda = _order(
                view["items"] + extras, links, details, set(expiring), stock=stock
            )
        if ahead:
            # Memory holds opaque links and priority labels only. A fresh
            # login never receives a cached field, title, permission or body.
            if self.now() < return_at:
                self._prepared[actor] = (revision, encode(agenda))
            else:
                self._prepared.pop(actor, None)
            return
        first = next((i["refs"][0] for i in agenda if i["priority"] < 4), None)
        return dict(
            revision=revision,
            return_at=return_at,
            briefing=view,
            reminders=extras,
            before_return=expiring,
            agenda=agenda,
            first=first,
        )

    def workday(self, actor, *, return_at=None):
        """Optional horizon is a read-only preview. Only marking opts in."""
        if return_at is not None:
            return_at = float(finite(return_at))
        with self.cv:
            if return_at is not None and return_at <= self.now():
                fail(400, "Expected a future return time")
            while True:
                if self.stopping:
                    fail(503, "Service stopping")
                check = self._session_check.get()
                if check:
                    check(False)
                deadline = self._next_boundary()
                view = self._day(actor, return_at)
                if deadline is None or self.now() < deadline:
                    return view

    def enable_preparation(self):
        """One reader per serving authority. Offline CLI commands never start it."""
        with self.cv:
            if self.stopping:
                fail(503, "Service stopping")
            if not self._preparer:
                reader = threading.Thread(
                    target=self._prepare_shifts, name="office-preparation", daemon=True
                )
                reader.start()
                self.workers.append(reader)
                self._preparer = reader

    def _prepare_shifts(self):
        # Sleep on the existing change condition. No clock-time sends.
        last, wake = None, None
        while True:
            with self.cv:
                if self.stopping:
                    return
                monitor = getattr(self, "_presence", None)
                stamp = (self.db.total_changes, self.erp.serial, monitor)
                now = self.now()
                if stamp == last and (wake is None or now < wake):
                    delay = (
                        None if wake is None else min(wake - now, threading.TIMEOUT_MAX)
                    )
                    self.cv.wait(delay)
                    continue
                # Let the foreground finish a burst (publish, confirm,
                # release) before scanning all desks. The window never
                # slides. Expiry, foreground reads and shutdown do not wait.
                if last is not None and stamp != last and (wake is None or now < wake):
                    cutoff = time.monotonic() + 0.20
                    while not self.stopping:
                        delay = cutoff - time.monotonic()
                        if wake is not None:
                            delay = min(delay, wake - self.now())
                        if delay <= 0:
                            break
                        self.cv.wait(delay)
                    if self.stopping:
                        return
                    stamp = self.db.total_changes, self.erp.serial, monitor
                    now = self.now()
                last = stamp
                pending = self.db.execute(
                    "SELECT actor,revision,return_at FROM shift_marks WHERE return_at>? ORDER BY actor",
                    (now,),
                ).fetchall()
                for actor in self._prepared.keys() - {row[0] for row in pending}:
                    del self._prepared[actor]
                wake = (
                    monitor.boundary()
                    if monitor
                    else (self._next_boundary() if pending else None)
                )
                if pending:
                    first = min(row[2] for row in pending)
                    wake = first if wake is None else min(first, wake)
            # Release the writer lock between desks. A second change during
            # this pass automatically makes the next pass eligible.
            if monitor:
                monitor.prepare(stamp[:2], wake)
            for actor, revision, _ in pending:
                with self.cv:
                    if self.stopping:
                        return
                    mark = self._mark(actor)
                    if (
                        not mark
                        or mark["revision"] != revision
                        or mark["return_at"] is None
                        or mark["return_at"] <= self.now()
                    ):
                        continue
                    try:
                        self._day(actor, mark["return_at"], ahead=True)
                    except (Rejected, OSError, sqlite3.Error):
                        self._prepared.pop(actor, None)
