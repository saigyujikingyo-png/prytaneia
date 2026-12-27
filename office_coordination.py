"""Explicit use of confirmed fields, including one separately cleared derivative.

Rules belong to the offline operator. An issuer releases exactly one field
event, never the source file or general access to its project.
"""

import json
import math
import re
import office_delivery as delivery
from office_delegation import gate_spec
from office_records import Records, record_spec
from office_comparisons import normalize_checks, compare
from office_shared import offer_for

from central import Rejected, encode, ident, integer
from office_files import fail, finite, scalar, sha
from office_storage import DIGEST


def _digest(record):
    return sha(encode(record).encode())


class Coordination(Records):
    def _in_team(self, person, team):
        return (
            self.one(
                "SELECT 1 FROM team_members WHERE person=? AND team=?", (person, team)
            )
            is not None
        )

    def _route_epoch(self, actor, team):
        # A rejoin invalidates only that person's shared route, without
        # announcing membership changes to unrelated readers.
        row = self.one(
            "SELECT coalesce(joined,0) FROM team_members WHERE person=? AND team=?",
            (actor, team),
        )
        if not row:
            fail()
        return row[0]

    def configure_release(
        self,
        operator,
        doc,
        purpose,
        reviewers,
        recipients,
        inputs,
        entities,
        nonce,
        *,
        reusable=False,
        checks=None,
    ):
        """Trusted provisioning only. Rules cannot be removed by a submitter."""
        if operator != "local-operator":
            fail(403, "Offline operator required")
        ident(doc)
        ident(purpose)
        ident(reviewers)
        ident(recipients)
        if (
            type(reusable) is not bool
            or not isinstance(inputs, list)
            or not 1 <= len(inputs) <= 8
            or not isinstance(entities, dict)
        ):
            fail(400, "Expected 1 to 8 input rules and an entity mapping")
        rules = []
        managed = set()
        gates = {}
        records = {}
        for item in inputs:
            if not isinstance(item, dict) or set(item) - {
                "connector",
                "upstream",
                "erp",
                "record",
            } != {
                "slot",
                "source",
                "topic",
                "team",
            }:
                fail(400, "Invalid input rule")
            if type(item.get("upstream", False)) is not bool:
                fail(400, "Invalid upstream flag")
            if item.get("upstream"):
                managed.add(ident(item["slot"]))
            if "record" in item:
                if item.get("upstream") or "connector" in item or "erp" in item:
                    fail(400, "A local record needs a direct, independent source")
                records[ident(item["slot"])] = record_spec(
                    item["topic"], item["record"]
                )
            if "erp" in item:
                if item.get("upstream") or "connector" in item:
                    fail(400, "Use one primary source per input")
                gates[ident(item["slot"])] = gate_spec(item["topic"], item["erp"])
            rules.append(
                tuple(ident(item[k]) for k in ("slot", "source", "topic", "team"))
                + (ident(item["connector"]) if "connector" in item else None,)
            )
        if (
            len({r[0] for r in rules}) != len(rules)
            or len({r[1:3] for r in rules}) != len(rules)
            or doc in {r[1] for r in rules}
        ):
            fail(400, "Duplicate or self-referencing input")
        checks = normalize_checks(checks, rules)
        for spec in checks:
            if "schedule" in spec and (
                reusable
                or len(rules) != 3
                or len(gates) != 1
                or not any(r[2] == "stock.required" and r[0] in gates for r in rules)
            ):
                fail(
                    400, "Scheduling requires one inventory order and two direct dates"
                )
            if "pool" in spec or "watch" in spec or "schedule" in spec:
                for slot in (spec["need"], spec["supply"]):
                    if (
                        slot in managed
                        or slot in gates
                        or any(r[0] == slot and r[4] is not None for r in rules)
                    ):
                        fail(400, "Shared checks need direct field releases")
        entities = {ident(k): ident(v) for k, v in entities.items()}

        def check_team(document, team):
            row = self.one(
                "SELECT d.project FROM docs d JOIN teams t ON t.project=d.project WHERE d.id=? AND t.id=?",
                (document, team),
            )
            if not row:
                fail()
            return row[0]

        def register():
            # Edges only point into a newly provisioned, empty target. An
            # existing source cannot acquire a new policy behind old grants.
            if self.one(
                """SELECT 1 FROM release_plans WHERE doc=?
                            UNION ALL SELECT 1 FROM versions WHERE doc=?
                            UNION ALL SELECT 1 FROM release_slots WHERE source=? LIMIT 1""",
                (doc, doc, doc),
            ):
                fail(409, "Expected a new, independent target")
            project = check_team(doc, recipients)
            projects = {check_team(doc, reviewers), project}
            delivery.validate(self, doc, project, checks, reusable, check_team)
            for check in checks:
                check_team(doc, check["team"])
            for slot, source, _, team, connector in rules:
                project = check_team(source, team)
                projects.add(project)
                if connector and not self.one(
                    "SELECT 1 FROM connectors WHERE id=? AND project=?",
                    (connector, project),
                ):
                    fail(409, "Connector outside input project")
                parent = self._plan(source)
                if bool(parent) != (slot in managed):
                    fail(409, "Source policy does not match input rule")
                if parent and self.one(
                    "SELECT 1 FROM release_slots WHERE doc=? AND upstream=1", (source,)
                ):
                    fail(409, "A derived release cannot be forwarded again")
            if set(entities) != projects:
                fail(400, "Supply exactly the participating projects")
            for project, entity in entities.items():
                self.db.execute(
                    "INSERT OR IGNORE INTO project_entities VALUES(?,?)",
                    (project, entity),
                )
                if (
                    self.one(
                        "SELECT entity FROM project_entities WHERE project=?",
                        (project,),
                    )[0]
                    != entity
                ):
                    fail(409, "Project entity changed")
            self.db.execute(
                "INSERT INTO release_plans VALUES(?,?,?,?,?,?,NULL,?)",
                (
                    doc,
                    reviewers,
                    recipients,
                    purpose,
                    len(rules),
                    int(reusable),
                    encode(checks) if checks else None,
                ),
            )
            self.db.executemany(
                "INSERT INTO release_slots VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    (doc, *r, int(r[0] in managed), gates.get(r[0]), records.get(r[0]))
                    for r in rules
                ],
            )
            self.event("release.configure", doc, operator)
            return {"doc": doc, "inputs": len(rules)}

        with self.tx():
            return self.remember(
                operator,
                "release.configure",
                nonce,
                [
                    doc,
                    purpose,
                    reviewers,
                    recipients,
                    sorted(rules),
                    entities,
                    reusable,
                ]
                + ([sorted(managed)] if managed else [])
                + ([gates] if gates else [])
                + ([records] if records else [])
                + ([{"checks": checks}] if checks else []),
                register,
            )

    def open_release(self, actor, template, title, nonce):
        """Repeat a provisioned input policy, never another case's access or approvals."""
        ident(template)
        scalar(title)
        with self.tx():
            self.need(actor, template, "read", "publish", "grant")
            plan = self._plan(template)
            if not (
                plan
                and plan["reusable"]
                and self._in_team(actor, plan["reviewers"])
                and self._in_team(actor, plan["recipients"])
            ):
                fail()

            def create():
                # No client-supplied entity, principal or source IDs.
                result = self._new_document(actor, plan["project"], title)
                doc = result["doc"]
                self.db.execute(
                    """INSERT INTO release_plans
                       SELECT ?,reviewers,recipients,purpose,arity,0,doc,checks
                       FROM release_plans WHERE doc=?""",
                    (doc, template),
                )
                count = self.db.execute(
                    """INSERT INTO release_slots
                       SELECT ?,slot,source,topic,team,connector,upstream,erp,record
                       FROM release_slots WHERE doc=?""",
                    (doc, template),
                ).rowcount
                if count != plan["arity"]:
                    fail(409, "Template configuration incomplete")
                self.event("release.open", doc, actor)
                return result

            result = self.remember(
                actor, "release.open", nonce, [template, title], create
            )
            self.need(actor, result["doc"], "discover")
            return result

    def _plan(self, doc):
        return self.one(
            """SELECT p.*,d.project,d.head,d.epoch,pe.entity FROM release_plans p
               JOIN docs d ON d.id=p.doc LEFT JOIN project_entities pe ON pe.project=d.project
               WHERE p.doc=?""",
            (doc,),
        )

    def _slots(self, doc):
        return self.db.execute(
            """SELECT s.*,d.head,d.epoch,pe.entity,
                   EXISTS(SELECT 1 FROM release_plans p WHERE p.doc=s.source) AS managed
               FROM release_slots s
               JOIN docs d ON d.id=s.source LEFT JOIN project_entities pe ON pe.project=d.project
               WHERE s.doc=? ORDER BY s.slot""",
            (doc,),
        ).fetchall()

    def _latest_decision(self, doc, slot):
        return self.one(
            "SELECT * FROM attestations WHERE doc=? AND slot=? ORDER BY id DESC LIMIT 1",
            (doc, slot),
        )

    def _steward(self, actor, rule):
        if not self._in_team(actor, rule["team"]) or not all(
            self.allowed(actor, rule["source"], right) for right in ("read", "publish")
        ):
            return False
        if not rule["upstream"]:
            return True
        parent = self._plan(rule["source"])
        return bool(
            parent
            and self._in_team(actor, parent["reviewers"])
            and self._in_team(actor, parent["recipients"])
        )

    def _derivative_scope(self, parent, doc, slot):
        """Only the registered hand-off. No source title, value or identities."""
        plan = self._plan(doc)
        route = self.one(
            """SELECT topic FROM release_slots
               WHERE doc=? AND slot=? AND source=? AND upstream=1""",
            (doc, slot, parent),
        )
        if not plan or not route or not plan["entity"]:
            fail()
        return dict(
            doc=doc,
            slot=slot,
            topic=route["topic"],
            entity=plan["entity"],
            recipients=plan["recipients"],
            purpose=plan["purpose"],
        )

    def basis_scope(self, actor, doc, slot, target, output):
        """A source steward can check an exact proposed destination, not enumerate it."""
        ident(slot)
        with self.cv:
            rule = next((r for r in self._slots(ident(doc)) if r["slot"] == slot), None)
            if not rule or rule["upstream"] or not self._steward(actor, rule):
                fail()
            return self._derivative_scope(doc, ident(target), ident(output))

    def _upstream(self, rule, *, require=False, verify=False):
        """Return the last authorized instant or None. A second hop is opt-in
        at each original slot. The parent review binds those exact choices.
        Never expand its values into the child's response.
        """
        if rule["managed"] != rule["upstream"]:
            fail(409, "Inconsistent source policy")
        if not rule["upstream"]:
            return math.inf
        parent = self._plan(rule["source"])
        head = self.one(
            """SELECT source FROM versions
               WHERE doc=? AND id=? AND kind='published'""",
            (parent["doc"], parent["head"]),
        )
        if not head:
            return None
        proof = self._review_proof(head["source"])
        _, record, _ = self._evidence(parent, require=require, verify=verify, leaf=True)
        if not self._review_live(parent, proof, record):
            return None
        consent = encode(
            self._derivative_scope(parent["doc"], rule["doc"], rule["slot"])
        )
        if any(len(pin) != 12 or pin[-1] != consent for pin in record[3]):
            return None
        if require:
            self._require_review(parent, proof, record)
        return min(
            proof["expires"] if proof["expires"] is not None else math.inf,
            *(pin[8] for pin in record[3]),
        )

    def _anchor(self, actor, rule):
        # Match this issuer's acknowledged cursor, the current revision and
        # the latest online/change event. A reconnect cannot resurrect a grant.
        if not rule["connector"]:
            return None
        row = self.one(
            """SELECT c.revision,
                (SELECT MAX(id) FROM changes WHERE kind='source-change' AND target=c.id) AS changed
               FROM connectors c JOIN syncs s ON s.source=c.id
               JOIN docs d ON c.project=d.project
               WHERE d.id=? AND c.id=? AND c.online=1 AND s.actor=? AND s.cursor=c.revision""",
            (rule["source"], rule["connector"], actor),
        )
        if row and row["changed"]:
            return dict(row)
        return None

    def attest(
        self,
        actor,
        doc,
        slot,
        source,
        version,
        event,
        expected,
        active,
        expires,
        nonce,
        anchor=None,
        onward=None,
        *,
        login=None,
        shared=None,
    ):
        """Check both the immutable destination and the currently confirmed source event."""
        ident(doc)
        ident(slot)
        ident(source)
        integer(expected)
        if anchor is not None:
            if isinstance(anchor, dict) and set(anchor) in ({"erp"}, {"record"}):
                token = next(iter(anchor.values()))
                if not isinstance(token, str) or not re.fullmatch(
                    "[a-f0-9]{64}", token
                ):
                    fail(400, "Invalid source observation")
            else:
                if not isinstance(anchor, dict) or set(anchor) != {
                    "revision",
                    "changed",
                }:
                    fail(400, "Invalid source revision")
                integer(anchor["revision"], 1)
                integer(anchor["changed"], 1)
        if onward is not None:
            if not isinstance(onward, dict) or set(onward) != {
                "doc",
                "slot",
                "topic",
                "entity",
                "recipients",
                "purpose",
            }:
                fail(400, "Expected an exact onward scope")
            onward = {k: ident(v) for k, v in onward.items()}
        if shared is not None:
            if (
                not isinstance(shared, dict)
                or not shared
                or onward is not None
                or not all(isinstance(v, str) for v in shared.values())
            ):
                fail(400, "Expected a single explicit shared scope")
        if type(active) is not bool:
            fail(400, "Expected a boolean decision")
        if active:
            ident(version)
            integer(event, 1)
            expires = float(finite(expires))
        elif any(
            x is not None for x in (version, event, expires, anchor, onward, shared)
        ):
            fail(400, "Withdrawal needs only the previous decision")

        with self.tx():
            until = self.need(actor, source, "read", "publish")
            rule = next((r for r in self._slots(doc) if r["slot"] == slot), None)
            if not rule or rule["source"] != source or not self._steward(actor, rule):
                fail()

            if shared is not None:
                plan = self._plan(doc)
                if shared.get("use") == delivery.USE:
                    if not delivery.authorized(
                        self, plan, rule, shared, actor, version, event, expected
                    ):
                        fail(409, "Inspect the registered delivery scope")
                elif shared != offer_for(plan, slot):
                    fail(409, "Inspect the registered shared scope")

            def decide():
                previous = self._latest_decision(doc, slot)
                if (previous["id"] if previous else 0) != expected:
                    fail(409, "Release decision changed")
                projection = None
                if active:
                    field = self._latest_field(rule["head"], rule["topic"])
                    if (
                        not field
                        or not field["confirmed"]
                        or rule["head"] != version
                        or field["id"] != event
                    ):
                        fail(409, "Source confirmation changed")
                    if onward is not None and (
                        rule["upstream"]
                        or onward
                        != self._derivative_scope(doc, onward["doc"], onward["slot"])
                    ):
                        fail(409, "Onward scope changed")
                    ceiling = self._upstream(rule, require=True)
                    if ceiling is None:
                        fail(409, "No current authority for the derived field")
                    if rule["upstream"] and field["author"] != actor:
                        fail()
                    if not self.now() < expires <= min(until, ceiling):
                        fail(409, "Release exceeds current authority")
                    if anchor and "record" in anchor:
                        if not rule["record"] or onward is not None:
                            fail(
                                409, "Only a registered direct use can follow a record"
                            )
                        proposed, projection = self._record_offer(rule, actor, field)
                        if not proposed or proposed != anchor:
                            fail(409, "Inspect the effective fields again")
                    elif rule["erp"] is not None:
                        self.erp.issue_check(
                            rule, actor, login, expires, anchor, onward
                        )
                    elif bool(rule["connector"]) != (
                        anchor is not None
                    ) or anchor != self._anchor(actor, rule):
                        fail(409, "Synchronize and check the current source")
                    self._valid_until(expires)
                elif not previous or previous["expires"] is None:
                    fail(409, "No existing release to withdraw")
                n = self.event(
                    "release.allow" if active else "release.withdraw", doc, actor
                )
                self.db.execute(
                    "INSERT INTO attestations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        n,
                        doc,
                        slot,
                        actor,
                        version,
                        event,
                        rule["epoch"],
                        expires,
                        encode(anchor) if anchor else None,
                        _digest(field["text"]) if active else None,
                        encode(onward) if onward else None,
                        encode(shared) if shared else None,
                    ),
                )
                if projection is not None:
                    self._record_receipt(n, version, n, projection, "issued")
                return {"decision": n}

            return self.remember(
                actor,
                "basis.decide",
                nonce,
                [doc, slot, source, version, event, expected, active, expires, anchor]
                + ([onward] if onward else [])
                + ([{"shared": shared}] if shared else []),
                decide,
            )

    def _released(self, rule, decision, field, *, verify=False):
        # Never fall back to an older usable decision. A regrant, even for
        # identical bytes, has a fresh identity and needs a fresh review.
        return bool(
            decision
            and decision["expires"] is not None
            and decision["expires"] > self.now()
            and rule["entity"]
            and decision["epoch"] == rule["epoch"]
            and self._steward(decision["issuer"], rule)
            and (
                self._record_live(rule, decision, verify=verify)
                if rule["record"] and decision["anchor"]
                else (
                    (not decision["anchor"] or rule["connector"] or rule["erp"])
                    and decision["version"] == rule["head"]
                    and field
                    and field["confirmed"]
                    and decision["field_event"] == field["id"]
                )
            )
            and (not rule["upstream"] or field["author"] == decision["issuer"])
            and (rule["erp"] is None or self.erp.supports(rule, decision))
            and (
                not rule["connector"]
                or (
                    decision["anchor"]
                    and decision["anchor"]
                    == encode(self._anchor(decision["issuer"], rule))
                )
            )
        )

    def _confirmed_value(self, event, digest):
        row = self.one("SELECT text FROM events WHERE id=?", (event,))
        if not row or _digest(row[0]) != digest:
            fail(409, "Inconsistent confirmation")
        return row[0]

    def _live_input(self, rule, d, field, *, require=False, verify=False):
        """A route holds only while the original use and every upstream proof hold."""
        ceiling = self._upstream(rule, require=require, verify=verify)
        if not (
            ceiling is not None
            and self._released(rule, d, field, verify=verify or require)
            and d["expires"] <= ceiling
        ):
            return False
        if require:
            self.need(d["issuer"], rule["source"], "read", "publish")
            self._valid_until(d["expires"])
        return True

    def _evidence(
        self,
        plan,
        *,
        require=False,
        expose=False,
        verify=False,
        leaf=False,
        checks=(),
        live=None,
    ):
        inputs, pins = [], []
        selected = {c[key] for c in checks for key in ("need", "supply")}
        candidates = {}
        rules = self._slots(plan["doc"])
        if (
            not plan["entity"]
            or len(rules) != plan["arity"]
            or any(
                not r["entity"]
                or r["managed"] != r["upstream"]
                or (leaf and r["upstream"])
                for r in rules
            )
        ):
            fail(409, "Incomplete release configuration")
        for rule in rules:
            d = self._latest_decision(rule["doc"], rule["slot"])
            field = self._latest_field(rule["head"], rule["topic"], metadata_only=True)
            item = dict(slot=rule["slot"], entity=rule["entity"], state="waiting")
            check_bytes = verify or expose
            if self._live_input(rule, d, field, require=require, verify=check_bytes):
                if rule["slot"] in selected:
                    candidates[rule["slot"]] = (rule, d, field)
                if expose or require or verify:
                    value = self._confirmed_value(d["field_event"], d["value_digest"])
                    if expose:
                        item.update(state="released", value=value, expires=d["expires"])
                        if rule["record"] and d["anchor"]:
                            item["scope"] = "registered_fields"
                        if rule["erp"] and rule["topic"] == "stock.required":
                            item["unit"] = json.loads(rule["erp"])["unit"]
                pins.append(
                    [
                        rule["slot"],
                        d["id"],
                        rule["source"],
                        d["version"],
                        rule["topic"],
                        d["field_event"],
                        rule["entity"],
                        d["issuer"],
                        d["expires"],
                        d["anchor"],
                        d["value_digest"],
                    ]
                    + ([d["onward"]] if d["onward"] else [])
                )
            inputs.append(item)
        # A passive check reads text only for a complete pair under live
        # authority. Never expand unrelated slots into an employee reminder.
        if checks:

            def paired():
                return {
                    c[k]
                    for c in checks
                    if c["need"] in candidates and c["supply"] in candidates
                    for k in ("need", "supply")
                }

            # Verify record bytes and any upstream proof only once both
            # participants have a live release. Losing one cannot turn the
            # remaining side into an alert or leave the route reviewable.
            for slot in sorted(paired()):
                rule, d, field = candidates[slot]
                if not self._live_input(rule, d, field, verify=True):
                    del candidates[slot]
                    pins = [p for p in pins if p[0] != slot]
            matched = paired()
            for item in inputs:
                if item["slot"] in matched:
                    _, d, _ = candidates[item["slot"]]
                    if live is not None:
                        live[item["slot"]] = d
                    item["value"] = self._confirmed_value(
                        d["field_event"], d["value_digest"]
                    )
        ready = len(pins) == plan["arity"]
        if require and not ready:
            fail(409, "A required input is unavailable")
        record = [plan["doc"], plan["purpose"], plan["entity"], pins] if ready else None
        return inputs, record, {pin[0]: pin[1] for pin in pins}

    def _coordinator(self, actor, plan):
        doc = plan["doc"]
        return (
            self._in_team(actor, plan["recipients"])
            and self.allowed(actor, doc, "read")
            and (
                self.allowed(actor, doc, "edit") or self.allowed(actor, doc, "publish")
            )
        )

    def _personal_checks(self, actor, plan):
        # Called only after the existing recipient + document checks. Being
        # on the routing team alone can never authorize a read.
        if not plan["checks"]:
            return []
        return [
            r for r in json.loads(plan["checks"]) if self._in_team(actor, r["team"])
        ]

    def basis(self, actor, doc):
        with self.cv:
            plan = self._plan(ident(doc))
            if not plan or not self._coordinator(actor, plan):
                fail()
            inputs, record, _ = self._evidence(plan, expose=True)
            checks = self._personal_checks(actor, plan)
            return dict(
                doc=doc,
                head=plan["head"],
                purpose=plan["purpose"],
                entity=plan["entity"],
                inputs=inputs,
                basis=_digest(record) if record else None,
                **(
                    {
                        "checks": compare(
                            checks, {i["slot"]: i.get("value") for i in inputs}
                        )
                    }
                    if checks
                    else {}
                ),
            )

    def _active_branches(self, actor, plan, before=None):
        # Private workspace submissions can become obsolete independently
        # of the released inputs. Use the same predicate as document reads.
        doc, head = plan["doc"], plan["head"]
        all_drafts = (
            self._in_team(actor, plan["reviewers"])
            and self.allowed(actor, doc, "history")
            and self.allowed(actor, doc, "publish")
        )

        def visible(draft):
            try:
                row = self.version(actor, doc, draft)
            except Rejected:
                return False
            return (
                row["kind"] == "draft"
                and row["parent"] == head
                and (all_drafts or row["author"] == actor)
            )

        ceiling = None
        if before is not None:
            if not visible(before):
                fail()
            ceiling = self.one("SELECT rowid FROM versions WHERE id=?", (before,))[0]
        rows = self.db.execute(
            """SELECT id,author FROM versions
               WHERE doc=? AND kind='draft' AND parent IS ? AND (author=? OR ?)
               AND (? IS NULL OR rowid<?) ORDER BY rowid DESC""",
            (doc, head, actor, all_drafts, ceiling, ceiling),
        )
        for draft, author in rows:
            if visible(draft):
                yield draft, author

    def release_branches(self, actor, doc, head, before=None):
        """Show active submitted forks without touching private workspace bytes."""
        ident(doc)
        if head is not None:
            ident(head)
        if before is not None:
            ident(before)
        with self.cv:
            plan = self._plan(doc)
            if not plan or not self._coordinator(actor, plan):
                fail()
            if plan["head"] != head:
                fail(409, "Formal head changed")
            _, record, _ = self._evidence(plan)
            items = []
            for draft, author in self._active_branches(actor, plan, before):
                if len(items) == 32:
                    return dict(head=head, items=items, before=items[-1]["draft"])
                proof = self._review_proof(draft)
                state = "unreviewed"
                if proof:
                    state = (
                        "reviewed"
                        if self._review_live(plan, proof, record)
                        else "recheck"
                    )
                items.append(dict(draft=draft, mine=author == actor, state=state))
            return dict(head=head, items=items, before=None)

    def _review_evidence(self, actor, doc, draft, basis):
        plan = self._plan(doc)
        if not plan:
            if basis is not None:
                fail(400, "This document has no configured inputs")
            return
        if not self._in_team(actor, plan["reviewers"]) or not self._in_team(
            actor, plan["recipients"]
        ):
            fail()
        _, record, _ = self._evidence(plan, require=True)
        if basis != _digest(record):
            fail(409, "Inspect and confirm the exact evidence before review")
        until = self.need(actor, doc, "read", "publish")
        if self.one("SELECT 1 FROM review_evidence WHERE draft=?", (draft,)):
            fail(409, "Review already recorded. Use a new draft for a new review.")
        self.db.execute(
            "INSERT INTO review_evidence VALUES(?,?,?,?)",
            (
                draft,
                encode(record),
                plan["epoch"],
                None if math.isinf(until) else until,
            ),
        )

    def _review_proof(self, draft):
        return self.one(
            """SELECT r.actor,b.* FROM review_evidence b JOIN reviews r ON r.draft=b.draft
               WHERE b.draft=?""",
            (draft,),
        )

    def _review_live(self, plan, proof, record):
        return bool(
            proof
            and record
            and proof["evidence"] == encode(record)
            and proof["epoch"] == plan["epoch"]
            and (proof["expires"] is None or self.now() < proof["expires"])
            and self._in_team(proof["actor"], plan["reviewers"])
            and self._in_team(proof["actor"], plan["recipients"])
            and self.allowed(proof["actor"], plan["doc"], "read")
            and self.allowed(proof["actor"], plan["doc"], "publish")
        )

    def _publication_guard(self, actor, doc, draft, restore):
        plan = self._plan(doc)
        if not plan:
            return
        if not self._in_team(actor, plan["recipients"]):
            fail()
        if restore:
            fail(409, "Reissue historical bytes as a new draft with current evidence")
        _, record, _ = self._evidence(plan, require=True)
        self._require_review(plan, self._review_proof(draft), record)

    def _require_review(self, plan, proof, record):
        if not self._review_live(plan, proof, record):
            fail(409, "The reviewed inputs or reviewer changed")
        self.need(proof["actor"], plan["doc"], "read", "publish")
        if proof["expires"] is not None:
            self._valid_until(proof["expires"])

    def _delivery_basis(self, actor, version, purpose, *, historical=False):
        """Only allow the specified use, including on the legacy propose route."""
        plan = self._plan(version["doc"])
        if not plan:
            if not historical and self.one(
                """SELECT 1 FROM docs d JOIN project_entities pe ON pe.project=d.project
                   WHERE d.id=?""",
                (version["doc"],),
            ):
                fail(409, "Managed projects require a configured deliverable")
            return []
        if not self._in_team(actor, plan["recipients"]):
            fail()
        proof = self._review_proof(version["source"])
        if not proof or purpose != plan["purpose"] or version["kind"] != "published":
            fail(409, "Missing approval for this use")
        record = json.loads(proof["evidence"])
        if not historical:
            _, current, _ = self._evidence(plan, require=True)
            self._require_review(plan, proof, current)
        return [_digest(record)]

    def _source_action(self, actor, plan, rule, include_released):
        if not self._steward(actor, rule):
            return None
        previous = self._latest_decision(plan["doc"], rule["slot"])
        field = self._latest_field(rule["head"], rule["topic"], metadata_only=True)
        ceiling = self._upstream(rule)
        released = (
            ceiling is not None
            and self._released(rule, previous, field)
            and previous["expires"] <= ceiling
        )
        if released and not include_released:
            return None
        confirmed = field and field["confirmed"]
        anchor = self._anchor(actor, rule)
        action = "decide" if confirmed else "confirm"
        if rule["erp"] is not None and confirmed:
            state = self.erp.signal(rule, actor)
            if state == "conflict":
                action = "coordinate"
            elif state != "compatible":
                action = "check_erp"
        if rule["connector"] and not anchor:
            action = "sync_source"
        if rule["upstream"]:
            if ceiling is None:
                action = "await_upstream"
            elif confirmed and field["author"] != actor:
                action = "await_issuer"
        return dict(
            action="released" if released else action,
            connector=rule["connector"],
            **({"check": "erp.check"} if rule["erp"] else {}),
            **(
                {"check": "basis.inspect"}
                if rule["record"] or offer_for(plan, rule["slot"])
                else {}
            ),
            anchor=anchor,
            expires=previous["expires"] if released else None,
            doc=plan["doc"],
            entity=plan["entity"],
            purpose=plan["purpose"],
            recipients=plan["recipients"],
            slot=rule["slot"],
            source=rule["source"],
            topic=rule["topic"],
            version=rule["head"],
            event=field["id"] if confirmed else None,
            expected=previous["id"] if previous else 0,
            **(
                {"onward": json.loads(previous["onward"])}
                if released and previous["onward"]
                else {}
            ),
            **({"valid_until": ceiling} if rule["upstream"] else {}),
        )

    def _target_items(self, actor, plan, snapshot, shared=None):
        if not self._coordinator(actor, plan):
            return []
        checks = self._personal_checks(actor, plan)
        live = {}
        inputs, record, decisions = self._evidence(plan, checks=checks, live=live)
        if (
            shared is not None
            and any("pool" in r for r in checks)
            and self.allowed(actor, plan["doc"], "discover")
        ):
            shared.add(
                plan, checks, live, inputs, lambda team: self._route_epoch(actor, team)
            )
        primary = self._target_action(actor, plan, snapshot, inputs, record, decisions)
        items = [primary] if primary else []
        if checks:
            items.extend(
                row
                for row, _ in self._comparison_rows(
                    actor, plan, checks, inputs, decisions, snapshot
                )
            )
            items.extend(
                delivery.alerts(self, actor, plan, checks, inputs, decisions, snapshot)
            )
        return items

    def _comparison_rows(self, actor, plan, checks, inputs, decisions, snapshot):
        # Independent of approval status. Keep the original receipt, correction
        # or review task, including when an unrelated input is still missing.
        values = {i["slot"]: i.get("value") for i in inputs}
        for spec, result in zip(checks, compare(checks, values), strict=True):
            if result["state"] not in ("conflict", "unverified"):
                continue
            row = dict(
                doc=plan["doc"],
                purpose=plan["purpose"],
                comparison=result["id"],
                action="coordinate"
                if result["state"] == "conflict"
                else "check_inputs",
            )
            if snapshot:
                row["_current"] = [
                    plan["epoch"],
                    decisions[result["need"]],
                    decisions[result["supply"]],
                ]
                change = self._route_epoch(actor, spec["team"])
                if change:
                    row["_current"].append(change)
            yield row, result

    def _delivery_status(self, plan, record):
        """An internal head change alone cannot settle a previously sent document."""
        doc = plan["doc"]
        uncertain = self.one(
            """SELECT id,actor FROM proposals WHERE doc=? AND state IN ('inflight','unknown')
               ORDER BY rowid LIMIT 1""",
            (doc,),
        )
        if uncertain:
            return "check_receipt", uncertain
        sent = self.one(
            """SELECT p.id,p.actor,p.terminal,b.evidence,v.source FROM proposals p
               JOIN versions v ON v.id=p.version
               LEFT JOIN review_evidence b ON b.draft=v.source
               WHERE p.doc=? AND p.state='delivered' ORDER BY p.rowid DESC LIMIT 1""",
            (doc,),
        )
        if not sent:
            return "none", None
        if not isinstance(sent["terminal"], str) or not DIGEST.fullmatch(
            sent["terminal"]
        ):
            return "check_receipt", sent
        if not self._review_live(plan, self._review_proof(sent["source"]), record):
            return "correct_delivery", sent
        return "delivered", sent

    def _target_action(self, actor, plan, snapshot, inputs, record, decisions):
        doc = plan["doc"]
        info = dict(doc=doc, entity=plan["entity"], purpose=plan["purpose"])

        if snapshot:
            # Ephemeral input for a per-person fingerprint. Never serialize
            # decision IDs or unexpanded links into the public briefing.
            info["_current"] = [plan["head"], plan["epoch"], decisions]

        def affected(evidence):
            if not evidence:
                return [item["slot"] for item in inputs]
            # Expose labels only. Neither source identity nor old/new values
            # belong in a reminder. An empty list means review authority changed.
            return [
                slot
                for slot, decision, *_ in json.loads(evidence)[3]
                if decisions.get(slot) != decision
            ]

        delivery, last = self._delivery_status(plan, record)
        if delivery == "check_receipt":
            if last["actor"] == actor:
                info["proposal"] = last["id"]
            return dict(info, action="check_receipt")
        # Revalidation can preserve the record. Only a current, explicitly
        # shareable mismatch may be labelled a conflict.
        conflicts = [
            rule["slot"]
            for rule in (self._slots(doc) if self.erp.serial and not record else ())
            if rule["erp"] is not None and self.erp.signal(rule) == "conflict"
        ]

        def changed(action, evidence):
            return dict(
                info,
                action=action,
                affected=affected(evidence),
                **({"conflicts": conflicts} if conflicts else {}),
            )

        if delivery == "correct_delivery":
            return changed(delivery, last["evidence"])
        publisher = self.allowed(actor, doc, "publish")
        reviewer = publisher and self._in_team(actor, plan["reviewers"])
        draft = next(self._active_branches(actor, plan), None)
        if snapshot and draft:
            info["_current"].append(draft[0])
            info["_branch"] = draft[0]
        proof = draft and self._review_proof(draft[0])
        if proof:
            if self._review_live(plan, proof, record):
                return dict(
                    info, action="publish" if publisher else "await_publication"
                )
            return changed("recheck", proof["evidence"])
        if plan["head"]:
            head = self.one("SELECT source FROM versions WHERE id=?", (plan["head"],))
            proof = head and self._review_proof(head[0])
            if not self._review_live(plan, proof, record):
                return changed("recheck", proof and proof["evidence"])
        if conflicts:
            return dict(info, action="coordinate", affected=conflicts)
        if record and draft:
            return dict(info, action="review" if reviewer else "await_review")
        if plan["head"]:
            return None
        if record:
            return dict(
                info,
                action="prepare" if self.allowed(actor, doc, "edit") else "await_draft",
            )
        missing = [item["slot"] for item in inputs if item["slot"] not in decisions]
        return dict(info, action="await_inputs", affected=missing)

    def handover(
        self,
        actor,
        after=None,
        include_released=False,
        *,
        _snapshot=False,
        _shared=None,
    ):
        """Per-person work pointers, computed from the current ledger. No copies of field values."""
        if type(include_released) is not bool:
            fail(400, "Expected a boolean")
        if after is not None:
            ident(after)
        with self.cv:
            # Limit the candidate set before reading the other teams' plans.
            # These joins never authorize access. Each action still checks the
            # live document grant, team membership and individual dependencies.
            docs = self.db.execute(
                """WITH subjects(whom) AS (
                       SELECT 'p:' || ? UNION ALL
                       SELECT 'g:' || team FROM team_members WHERE person=?
                   ), cases(doc,receiving,issuing) AS (
                       SELECT p.doc,1,0 FROM release_plans p
                       JOIN team_members t ON t.team=p.recipients AND t.person=?
                       JOIN grants g ON g.doc=p.doc AND g.action='read'
                       WHERE g.whom IN subjects
                       UNION ALL
                       SELECT s.doc,0,1 FROM release_slots s
                       JOIN team_members t ON t.team=s.team AND t.person=?
                   )
                   SELECT doc, max(receiving), max(issuing) FROM cases
                   WHERE doc>? GROUP BY doc ORDER BY doc""",
                (actor, actor, actor, actor, after or ""),
            )
            items = []
            cursor = None
            for doc, receiving, issuing in docs:
                plan = self._plan(doc)
                group = (
                    self._target_items(actor, plan, _snapshot, _shared)
                    if receiving
                    else []
                )
                if issuing:
                    group.extend(
                        self._source_action(actor, plan, r, include_released)
                        for r in self._slots(doc)
                    )
                group = [item for item in group if item]
                if not group:
                    continue
                if len(items) + len(group) > 32:
                    return dict(items=items, after=cursor)
                items.extend(group)
                cursor = doc
            return dict(items=items, after=None)
