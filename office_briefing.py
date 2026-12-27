"""Per-person catch-up on the same ledger. No reminders or document bodies are copied."""

import json
import re
import time

from central import encode, ident, integer
from office_files import fail, finite, sha
from office_shared import SharedChecks
from office_stock_review import items as stock_items

ACTION_LIMIT = 256
HISTORY_LIMIT = 64
MAX_WAITS = 10
MAX_WAIT_MS = 3000

# Lower numbers are urgent. An adviser may only permute actions within one band.
PRIORITY = {
    "check_receipt": 0,
    "correct_delivery": 1,
    "recheck": 2,
    "coordinate": 2,
    "review_delivery": 2,
    "review_inventory": 3,
    "check_inputs": 2,
    "check_erp": 3,
    "sync_source": 3,
    "confirm": 3,
    "decide": 3,
    "review": 3,
    "publish": 3,
    "consider_review": 3,
    "choose_reviewer": 3,
    "review_assigned": 3,
    "await_response": 4,
    "await_reviewer": 4,
    "prepare": 3,
    "await_draft": 4,
    "await_publication": 4,
    "await_review": 4,
    "await_issuer": 4,
    "await_inputs": 4,
    "await_upstream": 4,
}


def _fingerprint(data):
    return sha(encode(data).encode())


def _item_key(actor, task):
    if "assignment" in task:
        return _fingerprint([actor, "assignment", task["assignment"]])
    if "_group" in task:
        return _fingerprint([actor, "shared", task["_group"]])
    if "dispatch" in task:
        return _fingerprint([actor, task["doc"], "delivery", task["dispatch"]])
    if "comparison" in task:
        return _fingerprint([actor, task["doc"], "comparison", task["comparison"]])
    return _fingerprint([actor, task["doc"], task.get("slot")])


def _item_ref(actor, last, key, state):
    return _fingerprint([actor, last, key, state])


def _revision(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        fail(400, "Expected a briefing revision")
    return value


def ranking_input(brief):
    """Optional offline ranking receives no document keys, names, values or activity."""
    return {
        "revision": brief["revision"],
        "items": [
            {k: row[k] for k in ("ref", "action", "priority", "change")}
            for row in brief["items"]
        ],
    }


def _rank(brief, advice):
    """No free text, subjects, tools, hidden cases, status changes or omissions."""
    if not isinstance(advice, dict) or set(advice) != {"revision", "order"}:
        fail(400, "Expected a revision and a complete order")
    if _revision(advice["revision"]) != brief["revision"]:
        fail(409, "Refresh the briefing")
    order = advice["order"]
    items = brief["items"]
    lookup = {item["ref"]: item for item in items}
    if (
        not isinstance(order, list)
        or len(order) != len(items)
        or not all(isinstance(x, str) for x in order)
        or set(order) != set(lookup)
        or len(items) != len(lookup)
    ):
        fail(400, "Expected each current reference exactly once")
    arranged = [lookup[x] for x in order]
    if any(x["priority"] != y["priority"] for x, y in zip(items, arranged)):
        fail(409, "Priority is fixed by policy")
    return dict(brief, items=arranged)


class Briefing:
    def _activities(self, actor, lower, upper):
        # Only the actor's own document actions, filtered again on every read.
        # A release belongs to its source steward, who may not read the target.
        rows = self.db.execute(
            """SELECT COALESCE(s.source,c.target),c.kind,COUNT(*),MAX(c.id)
               FROM changes c
               LEFT JOIN attestations a ON a.id=c.id
               LEFT JOIN release_slots s ON s.doc=a.doc AND s.slot=a.slot
               WHERE c.actor=? AND c.id>? AND c.id<=? AND c.kind IN (
                   'draft','publish','review','field.confirm','field.withdraw',
                   'release.allow','release.withdraw','proposal','approve','dispatch','dispatch.stopped',
                   'manual-reconciliation','review.invite','review.accept','review.withdraw','review.decline')
               GROUP BY COALESCE(s.source,c.target),c.kind ORDER BY MAX(c.id) DESC""",
            (actor, lower, upper),
        )
        visible = {}
        items = []
        for doc, kind, count, _ in rows:
            if doc not in visible:
                visible[doc] = self.allowed(actor, doc, "read") and self.allowed(
                    actor, doc, "discover"
                )
            if not visible[doc]:
                continue
            if len(items) == HISTORY_LIMIT:
                return dict(recent=items, more=True)
            items.append(dict(doc=doc, kind=kind, count=count))
        return dict(recent=items, more=False)

    def _mark(self, actor):
        return self.one(
            """SELECT m.revision,m.fingerprints,m.return_at,c.at FROM shift_marks m
               JOIN changes c ON c.id=m.revision AND c.actor=m.actor AND c.kind='briefing.mark'
               WHERE m.actor=?""",
            (actor,),
        )

    def comparison(self, actor, doc, comparison, ref):
        """A reference selects a live personal alert. It grants no access."""
        ident(comparison)
        _revision(ref)
        with self.cv:
            plan = self._plan(ident(doc))
            if not plan or not self._coordinator(actor, plan):
                fail()
            checks = [
                r for r in self._personal_checks(actor, plan) if r["id"] == comparison
            ]
            if not checks:
                fail()
            inputs, _, decisions = self._evidence(plan, checks=checks)
            mark = self._mark(actor)
            last = mark["revision"] if mark else 0
            for task, result in self._comparison_rows(
                actor, plan, checks, inputs, decisions, True
            ):
                if ref == _item_ref(
                    actor, last, _item_key(actor, task), _fingerprint(task)
                ):
                    # Invalid text is never echoed into a warning panel.
                    if result["state"] == "conflict":
                        result["values"] = {
                            item["slot"]: item["value"]
                            for item in inputs
                            if item["slot"] in (result["need"], result["supply"])
                        }
                    return result
            fail(409, "Refresh the briefing")

    def shared_alert(self, actor, ref):
        """Resolve only an alert in the caller's current personal briefing."""
        _revision(ref)
        with self.cv:
            details = {}
            self._brief(actor, shared_details=details)
            if ref not in details:
                fail()
            return details[ref]

    def _brief(
        self,
        actor,
        *,
        shared_details=None,
        links=None,
        deadlines=None,
        followups=None,
        stock_details=None,
    ):
        """Caller holds cv throughout the read, including across handover pages."""
        mark = self._mark(actor)
        last = mark["revision"] if mark else 0
        seen = json.loads(mark["fingerprints"]) if mark else {}
        fingerprints = {}
        items = []
        shared = SharedChecks()

        def add(task, *, live=None):
            if len(items) >= ACTION_LIMIT:
                fail(
                    409,
                    "Briefing too large. Use the paginated handover without marking.",
                )
            # Local join hints stay out of the public item and its fingerprint.
            branch = task.pop("_branch", None)
            expiry = task.pop("_expires", None)
            due = task.pop("_due", False)
            key = _item_key(actor, task)
            # A comparison reference names the evidence, independent of
            # progress. Marking a shift must notice changes to both.
            state = _fingerprint(task)
            ref = _item_ref(actor, last, key, state)
            progress = None
            priority = PRIORITY[task["action"]]
            if task["action"] == "review_inventory":
                if due:
                    priority = 2
                elif task["inventory"] == "unverified":
                    priority = 4
            if task["action"] == "coordinate" and (
                "shared" in task or "comparison" in task or live is not None
            ):
                progress = self._followup_summary(
                    actor, task, ref, followups, live=live
                )
                if progress:
                    state = _fingerprint([state, progress])
                    if live and progress["mine"] and progress["state"] != "handling":
                        expiry = min(expiry, progress["check_at"])
                    if progress["state"] in ("handling", "waiting"):
                        if progress["mine"]:
                            expiry = progress["check_at"]
                        elif live:
                            # A short-lived reading must not wake every observer.
                            expiry = None
                        if not progress["can_help"] and not (
                            progress["mine"] and progress["state"] == "handling"
                        ):
                            priority = PRIORITY["await_response"]
            change = (
                "new"
                if key not in seen
                else "ongoing"
                if seen[key] == state
                else "changed"
            )
            fingerprints[key] = state
            entry = {
                k: task[k]
                for k in (
                    "doc",
                    "slot",
                    "action",
                    "purpose",
                    "affected",
                    "conflicts",
                    "comparison",
                    "dispatch",
                    "shared",
                    "orders",
                    "inventory",
                    "assignment",
                    "proposal",
                )
                if k in task
            }
            items.append(
                dict(
                    entry,
                    priority=priority,
                    change=change,
                    ref=ref,
                    **({"reviewable": True} if live is not None else {}),
                    **({"followup": progress} if progress else {}),
                )
            )
            if branch is not None and links is not None:
                links[ref] = branch
            if expiry is not None and deadlines is not None:
                deadlines[ref] = expiry
            return ref

        after = None
        while True:
            page = self.handover(actor, after=after, _snapshot=True, _shared=shared)
            for task in page["items"]:
                add(task)
            after = page["after"]
            if not after:
                break
        for task, details in shared.alerts(ACTION_LIMIT):
            ref = add(task)
            if shared_details is not None:
                shared_details[ref] = details
        for task, details, live in stock_items(self, actor):
            ref = add(task, live=live)
            if stock_details is not None:
                stock_details[ref] = details
        for task in self._assignment_items(actor):
            add(task)
        items.sort(key=lambda item: item["priority"])
        previous = None
        if last:
            start = self.one(
                """SELECT coalesce(MAX(id),0) FROM changes
                   WHERE actor=? AND kind='briefing.mark' AND id<?""",
                (actor, last),
            )[0]
            previous = self._activities(actor, start, last)
        view = dict(
            marked_at=mark["at"] if mark else None,
            items=items,
            previous=previous,
            current=self._activities(actor, last, self.checkpoint()),
        )
        # Summarize only files actually handed to this person by an operator.
        # Nothing about an employee's own drafts or intake filenames enters advice.
        # Keep the current workspace on the outside of the SQLite lookup.
        # Historical import events accumulate even after private data expires.
        intake = self.one(
            """SELECT count(*),sum(c.id>?),min(w.expires),max(c.id)
               FROM workspaces w CROSS JOIN changes c
               ON c.kind='workspace-import' AND c.target=w.id
               WHERE w.owner=? AND w.task IS NULL AND w.expires>?
               AND NOT EXISTS (SELECT 1 FROM receipts r
                 WHERE r.actor=w.owner AND r.op='shelf.filed' AND r.nonce=w.id)""",
            (last, actor, self.now()),
        )
        revision = [actor, last, view]
        if intake[0]:
            view["intake"] = dict(
                available=intake[0], new=intake[1], first_expiry=intake[2]
            )
            self._valid_until(intake[2])
            # Equal counts and expiries can still denote a different delivery.
            revision.append(intake[3])
        view["revision"] = _fingerprint(revision)
        return view, fingerprints

    def _next_boundary(self):
        # Expiry does not write a change. Schedule only the next in-memory
        # wake for a waiting reader. Never return unrelated times or counts.
        at = self.now()
        office = self.one(
            """SELECT min(deadline) FROM (
              SELECT min(expires) AS deadline FROM grants WHERE expires>?
              UNION ALL SELECT min(expires) FROM attestations WHERE expires>?
              UNION ALL SELECT min(expires) FROM review_evidence WHERE expires>?
              UNION ALL SELECT min(deadline) FROM work WHERE deadline>?
              UNION ALL SELECT min(expires) FROM workspaces WHERE expires>?
              UNION ALL SELECT min(return_at) FROM shift_marks WHERE return_at>?
              UNION ALL SELECT min(check_at) FROM followups WHERE closed IS NULL AND check_at>?
              UNION ALL SELECT min(expires) FROM review_assignments WHERE stage IN ('invited','accepted','declined') AND expires>?
            )""",
            (at,) * 8,
        )[0]
        return min(
            (x for x in (office, self.erp.boundary(at)) if x is not None), default=None
        )

    def briefing(self, actor, *, since=None, wait_ms=0, advice=None):
        """A bounded long poll. Same revision on unrelated wakes. Advice is read-only."""
        integer(wait_ms)
        if since is not None:
            _revision(since)
        if wait_ms > MAX_WAIT_MS or wait_ms and (since is None or advice is not None):
            fail(400, "Wait requires a revision, no advice and at most 3000 ms")
        deadline = time.monotonic() + wait_ms / 1000
        with self.cv:
            if wait_ms:
                if actor in self._waiting or len(self._waiting) >= MAX_WAITS:
                    fail(429, "Too many open briefing requests")
                self._waiting.add(actor)
            try:
                while True:
                    if self.stopping:
                        fail(503, "Service stopping")
                    check = self._session_check.get()
                    if check:
                        check(False)
                    boundary = self._next_boundary()
                    view, _ = self._brief(actor)
                    if "intake" in view:
                        expiry = view["intake"]["first_expiry"]
                        boundary = expiry if boundary is None else min(expiry, boundary)
                    left = deadline - time.monotonic()
                    if boundary is not None:
                        until = boundary - self.now()
                        if until <= 0:
                            continue
                        left = min(left, until)
                    if view["revision"] != since or left <= 0:
                        if advice is not None:
                            return _rank(view, advice)
                        return view
                    self.cv.wait(left)
            finally:
                if wait_ms:
                    self._waiting.remove(actor)

    def mark_briefing(self, actor, revision, nonce, *, return_at=None):
        """Remember which exact pointers were seen. Never authorize or complete work."""
        _revision(revision)
        if return_at is not None:
            return_at = float(finite(return_at))
        with self.tx():

            def record():
                if return_at is not None:
                    if return_at <= self.now():
                        fail(400, "Expected a future return time")
                    self._valid_until(return_at)
                boundary = self._next_boundary()
                if boundary is not None:
                    self._valid_until(boundary)
                current, fingerprints = self._brief(actor)
                if current["revision"] != revision:
                    fail(409, "Refresh the briefing")
                event = self.event("briefing.mark", actor, actor)
                self.db.execute(
                    """INSERT INTO shift_marks(actor,revision,fingerprints,return_at) VALUES(?,?,?,?)
                       ON CONFLICT(actor) DO UPDATE SET
                       revision=excluded.revision, fingerprints=excluded.fingerprints,
                       return_at=excluded.return_at""",
                    (actor, event, encode(fingerprints), return_at),
                )
                receipt = {"marked": revision}
                if return_at is not None:
                    receipt["return_at"] = return_at
                return receipt

            command = [revision] if return_at is None else [revision, return_at]
            return self.remember(actor, "briefing.mark", nonce, command, record)
