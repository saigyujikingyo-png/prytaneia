"""A voluntary follow-up on a live comparison, never a decision or a send."""

from functools import cache
import json
import math

from central import Rejected, encode, ident
from office_briefing import _fingerprint, _revision
from office_files import fail, finite, key
from office_comparisons import compare
from office_shared import SharedChecks
from office_stock_groups import StockReview
import office_stock_review as stock


def _members(task):
    """Remove the *reader's* routing epoch. Do not merge overlapping sets."""
    pins = task["_current"]
    if "shared" in task:
        return sorted([doc, check, p[0], p[2], p[3]] for doc, check, p in pins)
    return [[task["doc"], task["comparison"], *pins[:3]]]


def _binding(members):
    return _fingerprint(["comparison.members.v1", members])


def _step(row, now):
    if row["check_at"] <= now:
        return "due"
    return "waiting" if row["wait_doc"] else "handling"


class Followup:
    def _routes_for(self, actor, members):
        """Independently authorize every member. A team alone confers no read rights."""
        routes = []
        for doc, check, epoch, _, _ in members:
            plan = self._plan(doc)
            if not self._can_coordinate(actor, plan) or plan["epoch"] != epoch:
                return None
            spec = next(
                (c for c in self._personal_checks(actor, plan) if c["id"] == check),
                None,
            )
            if spec is None:
                return None
            routes.append((plan, spec))
        return routes

    def _consent(self, actor, routes):
        # The same person leaving and later rejoining a routing team
        # cannot make an earlier identity disclosure effective again.
        return _fingerprint(
            [
                actor,
                [
                    [p["doc"], p["epoch"], s["id"], self._route_epoch(actor, s["team"])]
                    for p, s in routes
                ],
            ]
        )

    def _current_handler(self, row, members):
        if not row or row["closed"]:
            return False
        if row["members"] != encode(members):
            fail(409, "Inconsistent follow-up binding")
        routes = self._routes_for(row["owner"], members)
        return bool(routes and row["consent"] == self._consent(row["owner"], routes))

    def _handler_row(self, binding):
        return self.one(
            "SELECT * FROM followups WHERE binding=? ORDER BY opened DESC LIMIT 1",
            (binding,),
        )

    def _wait_route(self, routes, doc, slot):
        for plan, spec in routes:
            if doc == plan["doc"] and slot in (spec["need"], spec["supply"]):
                for rule in self._slots(doc):
                    if rule["slot"] == slot:
                        return plan, rule
        fail(409, "Pick an input in this conflict")

    def _followup_summary(self, actor, task, ref, followups, *, live=None):
        members = live.members if live else _members(task)
        row = self._handler_row(_binding(members))
        if followups is not None:
            followups[ref] = (live or members, row)
        if live:
            return stock.progress(self, actor, live, row)
        if not self._current_handler(row, members):
            return None
        routes = self._routes_for(actor, members)
        if not routes:
            return None
        state = _step(row, self.now())
        assist = False
        if state == "waiting":
            _, rule = self._wait_route(routes, row["wait_doc"], row["wait_slot"])
            assist = self._can_supply(actor, rule)
        return dict(
            state=state,
            mine=row["owner"] == actor,
            check_at=row["check_at"],
            can_help=assist,
            revision=_fingerprint([actor, row["id"], row["revision"], state]),
        )

    def _followup_view(self, actor, ref):
        """Only a live personal alert can select an open conflict or a volunteer."""
        lookup = {}
        self._brief(actor, followups=lookup)
        if ref not in lookup:
            fail()
        members, row = lookup[ref]
        if isinstance(members, StockReview):
            return stock.preview(self, actor, ref, members, row)
        routes = self._routes_for(actor, members)
        if not routes:
            fail()
        active = self._current_handler(row, members)
        state = _step(row, self.now()) if active else "open"
        consent = self._consent(actor, routes)
        previous = [row["id"], row["revision"]] if row else None
        pin = _fingerprint(["followup.v1", ref, members, consent, state, previous])
        public = dict(
            ref=ref,
            pin=pin,
            state=state,
            audience="current_matching_coordinators",
            handler_on_take=actor,
            jobs=[
                dict(
                    doc=p["doc"], comparison=s["id"], need=s["need"], supply=s["supply"]
                )
                for p, s in routes
            ],
        )
        if active:
            public.update(mine=row["owner"] == actor, check_at=row["check_at"])
            if state != "due":
                public["handler"] = row["owner"]
            if public["mine"]:
                public["case"] = row["id"]
        if state == "waiting":
            plan, rule = self._wait_route(routes, row["wait_doc"], row["wait_slot"])
            public["waiting_for"] = dict(doc=plan["doc"], slot=rule["slot"])
            public["contacts"] = self._contacts(actor, plan, "source", rule)
        return public, members, routes, row, consent

    def followup_preview(self, actor, ref):
        _revision(ref)
        return self._read_graph(lambda: self._followup_view(actor, ref)[0])

    def _guard_pair(self, actor, routes, members, check_at):
        """Recheck the selected releases through commit, even for a partial order."""
        ceiling = math.inf
        for (plan, spec), (_, _, _, left, right) in zip(routes, members, strict=True):
            doc = plan["doc"]
            ceiling = min(ceiling, self._coordinator_deadline(actor, doc))
            rules = {r["slot"]: r for r in self._slots(doc)}
            for side, expected in (("need", left), ("supply", right)):
                rule = rules[spec[side]]
                d = self._latest_decision(doc, rule["slot"])
                field = self._latest_field(
                    rule["head"], rule["topic"], metadata_only=True
                )
                if (
                    not d
                    or d["id"] != expected
                    or not self._live_input(rule, d, field, require=True)
                ):
                    fail(409, "Refresh the comparison")
                ceiling = min(ceiling, d["expires"])
        if not self.now() < check_at < ceiling:
            fail(409, "Recheck before the current permissions and releases expire")
        self._valid_until(check_at)

    def take_followup(self, actor, ref, pin, check_at, nonce):
        _revision(ref)
        _revision(pin)
        check_at = float(finite(check_at))
        selected = None
        with self.tx(check_source=lambda: stock.recheck(self, actor, selected)):

            def take():
                nonlocal selected
                view, members, routes, row, consent = self._followup_view(actor, ref)
                if pin != view["pin"] or view["state"] not in (
                    "open",
                    "due",
                    "offered",
                    "changed",
                ):
                    fail(409, "Refresh the handover")
                if isinstance(routes, StockReview):
                    if view["state"] == "offered" and view["mine"]:
                        fail(409, "Await another volunteer")
                    stock.guard_take(self, actor, routes, check_at)
                    selected = routes
                else:
                    self._guard_pair(actor, routes, members, check_at)
                case = key()
                event = self.event("followup.take", case, actor)
                if row and not row["closed"]:
                    self.db.execute(
                        "UPDATE followups SET closed='superseded',revision=? WHERE id=?",
                        (event, row["id"]),
                    )
                self.db.execute(
                    """INSERT INTO followups(id,owner,binding,members,consent,check_at,opened,revision)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        case,
                        actor,
                        _binding(members),
                        encode(members),
                        consent,
                        check_at,
                        event,
                        event,
                    ),
                )
                return dict(case=case)

            return self.remember(
                actor, "followup.take", nonce, [ref, pin, check_at], take
            )

    def offer_handoff(self, actor, case, pin, nonce):
        return stock.change(
            self, actor, ident(case), _revision(pin), nonce, finish=False
        )

    def finish_followup(self, actor, case, proof, nonce):
        return stock.change(
            self, actor, ident(case), _revision(proof), nonce, finish=True
        )

    def wait_followup(self, actor, ref, pin, doc, slot, nonce):
        return self._set_wait(actor, ref, pin, nonce, ident(doc), ident(slot))

    def resume_followup(self, actor, ref, pin, nonce):
        return self._set_wait(actor, ref, pin, nonce, None, None)

    def _set_wait(self, actor, ref, pin, nonce, doc, slot):
        _revision(ref)
        _revision(pin)
        action = "followup.wait" if doc else "followup.resume"
        with self.tx():

            def update():
                view, members, routes, row, _ = self._followup_view(actor, ref)
                if isinstance(routes, StockReview):
                    fail(409, "A stock review cannot assign a source")
                if not view.get("mine"):
                    fail()
                if view["state"] == "due" or view["pin"] != pin:
                    fail(409, "Refresh the handover")
                if (row["wait_doc"], row["wait_slot"]) == (doc, slot):
                    fail(409, "Nothing to update")
                if doc:
                    self._wait_route(routes, doc, slot)
                self._guard_pair(actor, routes, members, row["check_at"])
                event = self.event(action, row["id"], actor)
                self.db.execute(
                    "UPDATE followups SET revision=?,wait_doc=?,wait_slot=? WHERE id=?",
                    (event, doc, slot, row["id"]),
                )
                return dict(case=row["id"])

            return self.remember(actor, action, nonce, [ref, pin, doc, slot], update)

    def _my_case(self, actor, case):
        row = self.one(
            "SELECT * FROM followups WHERE id=? AND owner=?", (ident(case), actor)
        )
        if not row:
            fail()
        return row

    def release_followup(self, actor, case, nonce):
        """A volunteer can always withdraw. This does not resolve any issue."""
        with self.tx():

            def release():
                row = self._my_case(actor, case)
                if row["closed"]:
                    fail(409, "Already released")
                event = self.event("followup.release", case, actor)
                self.db.execute(
                    "UPDATE followups SET closed='released',revision=? WHERE id=?",
                    (event, case),
                )
                return dict(released=case)

            return self.remember(
                actor, "followup.release", nonce, [ident(case)], release
            )

    def my_followups(self, actor, *, before=None):
        """Private outcomes, recomputed on return. No documents, values or names."""

        def page():
            @cache
            def groups():
                return self._audit_groups(actor)

            @cache
            def readings():
                return stock.readings(self, actor)

            def summary(row):
                try:
                    result = self._outcome(actor, row, groups=groups, readings=readings)
                except Rejected as e:
                    if e.status != 404:
                        raise
                    # Only this actor's own promise is retained after loss of access.
                    result = dict(state="unavailable")
                return dict(
                    case=row["id"],
                    check_at=row["check_at"],
                    state=result["state"],
                    **(
                        {"kind": "stock_review"}
                        if result.get("kind") == "stock_review"
                        else {}
                    ),
                )

            limit = (
                self._my_case(actor, before)["opened"] if before is not None else None
            )
            rows = self.db.execute(
                """SELECT * FROM followups WHERE owner=?
                   AND (? IS NULL OR opened<?) ORDER BY opened DESC LIMIT 33""",
                (actor, limit, limit),
            ).fetchall()
            return dict(
                items=[summary(r) for r in rows[:32]],
                before=rows[31]["id"] if len(rows) > 32 else None,
            )

        return self._read_graph(page)

    def read_followup(self, actor, case):
        return self._read_graph(
            lambda: self._outcome(actor, self._my_case(actor, case))
        )

    def _audit_groups(self, actor):
        # Rebuild the same visible supply groups, including now aligned dates.
        groups = SharedChecks(audit=True)
        cursor = None
        while True:
            page = self.handover(actor, after=cursor, _shared=groups)
            cursor = page["after"]
            if cursor is None:
                return groups

    def _case_members(self, row):
        members = json.loads(row["members"])
        if row["binding"] != _binding(members):
            fail(409, "Inconsistent follow-up binding")
        return members

    def _outcome(self, actor, row, *, groups=None, readings=None):
        """Re-evaluate now. No stored 'closed by user' flag can stand in for evidence."""
        members = self._case_members(row)
        if stock.inventory(members):
            return stock.outcome(
                self,
                actor,
                row,
                members,
                readings or (lambda: stock.readings(self, actor)),
            )
        routes = self._routes_for(actor, members)
        if not routes or row["consent"] != self._consent(actor, routes):
            fail()
        result = dict(case=row["id"], check_at=row["check_at"])
        if row["closed"]:
            return dict(result, state=row["closed"])
        jobs = []
        receipts = []
        current = []
        for plan, spec in routes:
            inputs, record, decisions = self._evidence(plan, checks=[spec], verify=True)
            values = {x["slot"]: x.get("value") for x in inputs}
            check = compare([spec], values)[0]
            status, sent = self._delivery_status(plan, record)
            jobs.append(dict(doc=plan["doc"], comparison=spec["id"], delivery=status))
            receipts.append(sent["terminal"] if status == "delivered" else None)
            current.append(
                [
                    plan["doc"],
                    spec["id"],
                    plan["epoch"],
                    decisions.get(spec["need"]),
                    decisions.get(spec["supply"]),
                ]
            )
        if len(routes) > 1:
            condition = (groups() if groups else self._audit_groups(actor)).condition(
                members
            )
        else:
            condition = check["state"]
            if condition == "waiting":
                condition = "unverified"
        result.update(jobs=jobs, condition=condition)
        if condition == "conflict":
            state = _step(row, self.now()) if current == members else "changed"
            if state == "waiting":
                result["waiting_for"] = dict(doc=row["wait_doc"], slot=row["wait_slot"])
        elif condition == "aligned":
            statuses = {x["delivery"] for x in jobs}
            state = next(
                (s for s in ("check_receipt", "correct_delivery") if s in statuses),
                "verified",
            )
            if state == "verified":
                result["proof"] = _fingerprint(
                    ["followup.result.v1", row["id"], current, receipts]
                )
        else:
            state = condition
        return dict(result, state=state)
