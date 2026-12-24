"""Personal projection of the existing release graph. Never grant access by following a link."""

import json

import office_delivery as delivery
from central import encode, ident
from office_files import fail, finite, sha
from office_briefing import _revision
from office_records import MAX_RECORD, _parse

MAX_ROUTES = 256


def _pin(value):
    return sha(encode(value).encode())


def _summary(rows, preview):
    """Count documents once, even when two fields feed the same deliverable."""
    registered = {r["doc"] for r in rows}
    live = {r["doc"] for r in rows if r["state"] == "current"}
    summary = dict(
        visible_jobs=len(registered),
        current_jobs=len(live),
        waiting_only=len(registered - live),
    )
    if preview:
        changed = {
            r["doc"]
            for r in rows
            if r.get("effect") in ("changed", "version_bound", "upstream", "unverified")
        }
        summary.update(recheck_jobs=len(changed), retained_jobs=len(live - changed))
    return summary


class WorkFlow:
    def _read_graph(self, operation):
        # Rights can expire without a write, including while walking a second hop.
        with self.cv:
            while True:
                if self.stopping:
                    fail(503, "Service stopping")
                check = self._session_check.get()
                if check:
                    check(False)
                now = self.now()
                contact = self.one(
                    "SELECT min(expires) FROM contact_offers WHERE closed IS NULL AND expires>?",
                    (now,),
                )[0]
                boundary = self._next_boundary()
                view = operation()
                end = self.now()
                if (contact is None or contact > end) and (
                    boundary is None or boundary > end
                ):
                    return view

    def _node(self, doc):
        row = self.one(
            """SELECT d.id AS doc,d.title,d.project,p.entity
            FROM docs d JOIN project_entities p ON p.project=d.project WHERE d.id=?""",
            (doc,),
        )
        if not row:
            fail(409, "Incomplete registered document")
        return dict(row)

    def _work_node(self, actor, plan):
        """Called only on a receiving desk with discover + read + edit or publish."""
        doc = plan["doc"]
        checks = self._personal_checks(actor, plan)
        inputs, record, decisions = self._evidence(plan, verify=True, checks=checks)
        primary = self._target_action(actor, plan, False, inputs, record, decisions)
        actions = [] if primary is None else [primary]
        actions.extend(
            t
            for t, _ in self._comparison_rows(
                actor, plan, checks, inputs, decisions, False
            )
        )
        actions.extend(
            delivery.alerts(self, actor, plan, checks, inputs, decisions, False)
        )
        mine = []
        if self.allowed(actor, doc, "edit"):
            mine.append("prepare")
        if self.allowed(actor, doc, "publish"):
            if self._in_team(actor, plan["reviewers"]):
                mine.append("review")
            mine.append("publish")
        # The request is visible only to the original two parties. Volunteers
        # and people currently handling a review are different relationships.
        requests = []
        for row, _ in self._review_queue(actor, doc=doc):
            if len(requests) >= MAX_ROUTES:
                fail(409, "Too many handoffs on this document")
            sending = actor == row["sender"]
            requests.append(
                dict(
                    assignment=row["id"],
                    stage=row["stage"],
                    direction="out" if sending else "in",
                    counterpart=row["reviewer"] if sending else row["sender"],
                )
            )
        return dict(
            self._node(doc),
            kind="work",
            purpose=plan["purpose"],
            head=plan["head"],
            mine=mine,
            inputs_ready=record is not None,
            actions=actions,
            reviewers=self._contacts(actor, plan, "reviewer"),
            requests=requests,
        ), decisions

    def _flow(self, actor, doc):
        plan = self._plan(doc)
        if not self._can_coordinate(actor, plan):
            fail()
        nodes = {}
        edges = []

        def visit(target, depth):
            current = target["doc"]
            if current in nodes:
                return
            if depth > 1 or not self._can_coordinate(actor, target):
                fail(409, "Invalid managed path")
            nodes[current], decisions = self._work_node(actor, target)
            for rule in self._slots(current):
                slot = rule["slot"]
                edge = dict(
                    doc=current,
                    slot=slot,
                    entity=rule["entity"],
                    state="current" if slot in decisions else "waiting",
                    contacts=self._contacts(actor, target, "source", rule),
                )
                edges.append(edge)
                if not self._can_supply(actor, rule):
                    continue
                # Only a person who can already inspect both ends can join
                # them. A consumer sees no source ID, title, topic or depth.
                source = rule["source"]
                edge.update(source=source, topic=rule["topic"])
                if rule["upstream"]:
                    visit(self._plan(source), depth + 1)
                elif source not in nodes:
                    nodes[source] = dict(self._node(source), kind="source")

        visit(plan, 0)
        view = dict(doc=doc, scope="personal", nodes=list(nodes.values()), edges=edges)
        return dict(view, revision=_pin(["flow.v1", actor, view]))

    def flow(self, actor, doc):
        ident(doc)
        return self._read_graph(lambda: self._flow(actor, doc))

    def workday_trace(self, actor, revision, ref, *, return_at=None):
        """Resolve exactly one current pointer. No names ever enter a cached agenda."""
        _revision(revision)
        _revision(ref)
        if return_at is not None:
            return_at = float(finite(return_at))

        def resolve():
            if return_at is not None and return_at <= self.now():
                fail(409, "Return time passed")
            details, stock = {}, {}
            day = self._day(
                actor, return_at, shared_details=details, stock_details=stock
            )
            if day["revision"] != revision:
                fail(409, "Refresh the workday")
            item = next(
                (
                    i
                    for i in day["briefing"]["items"] + day["reminders"]
                    if i["ref"] == ref
                ),
                None,
            )
            if item is None:
                fail()
            if item["action"] == "review_delivery":
                return delivery.trace(self, actor, item)
            if item["action"] == "check_intake":
                return dict(
                    kind="intake",
                    operation="space.list",
                    summary=day["briefing"]["intake"],
                )
            if "inventory" in item:
                return stock[ref]
            if "shared" in item:
                # Give only the already authorized jobs. Expand one diagram
                # at a time. No merged contact list or field values.
                jobs = [
                    j for demand in details[ref]["demands"] for j in demand["orders"]
                ]
                return dict(kind="shared", operation="flow.get", jobs=jobs)
            doc = item["doc"]
            if "slot" in item and item["action"] != "check_expiry":
                rule = next(
                    (r for r in self._slots(doc) if r["slot"] == item["slot"]), None
                )
                if not rule or not self._can_supply(actor, rule):
                    fail()
                usage, _, _ = self._use(actor, rule, writing=False)
                return dict(kind="source", route=usage)
            return dict(kind="work", flow=self._flow(actor, doc))

        return self._read_graph(resolve)

    def _uses(self, actor, source):
        """Follow only the source holder's direct uses. Never list a hidden sibling."""
        docs = self.db.execute(
            """SELECT DISTINCT s.doc FROM release_slots s
                 JOIN team_members m ON m.team=s.team AND m.person=?
                 WHERE s.source=? ORDER BY s.doc""",
            (actor, source),
        )
        for (target,) in docs:
            for rule in self._slots(target):
                if rule["source"] == source and self._can_supply(actor, rule):
                    yield rule

    def _use(self, actor, rule, *, writing):
        """Do not inspect any other input or delivery on a downstream job."""
        doc, slot = rule["doc"], rule["slot"]
        plan = self._plan(doc)
        d = self._latest_decision(doc, slot)
        field = self._latest_field(rule["head"], rule["topic"], metadata_only=True)
        live = self._live_input(rule, d, field, verify=True)
        if writing:
            self.need(actor, rule["source"], "read", "discover", "publish")
            if live and not self._live_input(rule, d, field, verify=True, require=True):
                fail(409, "A release changed")
        if live:
            self._confirmed_value(d["field_event"], d["value_digest"])
        entry = dict(
            doc=doc,
            slot=slot,
            source=rule["source"],
            topic=rule["topic"],
            purpose=plan["purpose"],
            entity=plan["entity"],
            recipients=plan["recipients"],
            state="current" if live else "waiting",
        )
        if not writing:
            entry["contacts"] = self._contacts(actor, plan, "recipient", rule)
        proof = [doc, slot, rule["source"], rule["epoch"], d["id"] if d else None, live]
        return entry, proof, d if live else None

    def _impact(self, actor, doc, draft, raw, *, writing=False):
        self.need(actor, doc, "discover", "read", "publish")
        head, epoch = self.one("SELECT head,epoch FROM docs WHERE id=?", (doc,))
        if draft and (draft["kind"] != "draft" or draft["parent"] != head):
            fail(409, "Refresh the candidate and its parent")
        obj = _parse(raw) if draft else None
        rows = []
        proofs = []
        downstream = {}
        for rule in self._uses(actor, doc):
            if len(rows) >= MAX_ROUTES:
                fail(409, "Too many uses for a complete preview")
            row, proof, live = self._use(actor, rule, writing=writing)
            if draft and live:
                effect = "version_bound"
                if rule["record"] and live["anchor"]:
                    effect, _ = self._record_outcome(rule, live, obj)
                row["effect"] = effect
                proof.append(effect)
            rows.append(row)
            proofs.append(proof)
            if live and live["onward"]:
                # A signed scope alone does not establish consumption. An
                # independently authorized holder must see a live second use.
                scope = json.loads(live["onward"])
                ident_key = (rule["doc"], scope["doc"], scope["slot"])
                downstream.setdefault(ident_key, []).append(rule["slot"])
        for (via, child, slot), parents in sorted(downstream.items()):
            rule = next(
                (
                    r
                    for r in self._slots(child)
                    if r["slot"] == slot and r["source"] == via and r["upstream"]
                ),
                None,
            )
            if not rule or not self._can_supply(actor, rule):
                continue
            row, proof, live = self._use(actor, rule, writing=writing)
            if not live:
                continue
            if len(rows) >= MAX_ROUTES:
                fail(409, "Too many uses for a complete preview")
            row["via_slots"] = parents
            if draft:
                row["effect"] = "upstream"
            rows.append(row)
            proofs.append([proof, parents])
        result = dict(
            doc=doc,
            scope="visible_uses",
            head=head,
            routes=rows,
            summary=_summary(rows, draft is not None),
        )
        if draft:
            result["draft"] = draft["id"]
            # Contacts never take part in release authority. Fence actual
            # uses, the current parent, actor and candidate, not office chat.
            result["pin"] = _pin(
                [
                    "impact.v1",
                    actor,
                    doc,
                    head,
                    epoch,
                    draft["id"],
                    draft["blob"],
                    proofs,
                ]
            )
        return result

    def impact(self, actor, doc, *, draft=None):
        ident(doc)

        def preview():
            if draft is None:
                return self._impact(actor, doc, None, None)
            self.need(actor, doc, "discover", "read", "publish")
            r = self.version(actor, doc, ident(draft))
            # Only small, closed-schema records support projection. Publication
            # still verifies all bytes, including large ordinary documents.
            raw = None
            if r["bytes"] <= MAX_RECORD:
                with self.store.verified(r["blob"], r["bytes"]) as chunks:
                    raw = b"".join(chunks)
            return self._impact(actor, doc, r, raw)

        return self._read_graph(preview)
