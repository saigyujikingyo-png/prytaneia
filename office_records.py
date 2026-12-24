"""Consent to use an exact projection of a versioned record.

A local operator names the complete field set. An authorized publisher can
choose that scope on one direct release. Ordinary releases stay version-bound.
"""

import json

from central import Rejected, encode, ident
from office_files import fail, scalar, sha
from office_shared import permission
import office_delivery

FORMAT = "prytaneia.record.v1"
MAX_RECORD = 64 * 1024
MAX_FIELDS = 32


def _hash(value):
    return sha(encode(value).encode())


def record_spec(topic, policy):
    if not isinstance(policy, dict) or set(policy) != {"id", "watch", "ignore"}:
        fail(400, "Expected a closed record policy")
    watch, ignore = policy["watch"], policy["ignore"]
    if not all(isinstance(group, list) and group for group in (watch, ignore)):
        fail(400, "List watched and independent fields explicitly")
    names = watch + ignore
    if (
        len(names) > MAX_FIELDS
        or len(set(map(ident, names))) != len(names)
        or topic not in watch
    ):
        fail(400, "Expected disjoint fields including the released topic")
    return encode(
        dict(id=ident(policy["id"]), watch=sorted(watch), ignore=sorted(ignore))
    )


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous record")
    return result


def _parse(raw):
    if not raw or len(raw) > MAX_RECORD:
        return None
    try:
        obj = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
        if (
            not isinstance(obj, dict)
            or set(obj) != {"format", "id", "fields"}
            or obj["format"] != FORMAT
        ):
            return None
        ident(obj["id"])
        values = obj["fields"]
        if not isinstance(values, dict) or not 1 <= len(values) <= MAX_FIELDS:
            return None
        for name, value in values.items():
            ident(name)
            scalar(value, 2000).encode("utf8")
        return obj
    except (Rejected, ValueError, RecursionError):
        return None


def _projection(obj, policy):
    if (
        obj is None
        or obj["id"] != policy["id"]
        or set(obj["fields"]) != set(policy["watch"] + policy["ignore"])
    ):
        return None
    return _hash(
        [FORMAT, policy["id"], [[k, obj["fields"][k]] for k in policy["watch"]]]
    )


class Records:
    def _record_object(self, source, version):
        row = self.one(
            "SELECT blob,bytes FROM versions WHERE doc=? AND id=? AND kind='published'",
            (source, version),
        )
        if row and row["bytes"] <= MAX_RECORD:
            try:
                with self.store.verified(row["blob"], row["bytes"]) as chunks:
                    return _parse(b"".join(chunks))
            except Rejected:
                return None

    def _record_anchor(
        self, rule, actor, version, projection, *, decision=None, obj=None
    ):
        """Also pin independent field decisions, issuer and both authority epochs."""
        policy = json.loads(rule["record"])
        plan = self._plan(rule["doc"])
        # A prepared consent cannot be resubmitted with a newer 'expected'
        # after a withdrawal, even on the same document revision.
        previous = self.one(
            """SELECT coalesce(max(id),0) FROM attestations
               WHERE doc=? AND slot=? AND (? IS NULL OR id<?)""",
            (rule["doc"], rule["slot"], decision, decision),
        )[0]
        events = []
        for name in policy["watch"]:
            event = self._latest_field(version, name, metadata_only=obj is None)
            if not event:
                if name == rule["topic"]:
                    return None
            elif not event["confirmed"] or (
                obj and event["text"] != obj["fields"][name]
            ):
                return None
            events.append(event["id"] if event else None)
        return {
            "record": _hash(
                [
                    rule["source"],
                    rule["entity"],
                    rule["epoch"],
                    rule["team"],
                    rule["topic"],
                    plan["doc"],
                    plan["entity"],
                    plan["epoch"],
                    plan["recipients"],
                    plan["purpose"],
                    rule["slot"],
                    rule["record"],
                    previous,
                    actor,
                    version,
                    events,
                    projection,
                ]
            )
        }

    def _record_offer(self, rule, actor, field):
        if not field or not field["confirmed"]:
            return None, None
        obj = self._record_object(rule["source"], rule["head"])
        projection = _projection(obj, json.loads(rule["record"]))
        if not projection:
            return None, None
        return self._record_anchor(
            rule, actor, rule["head"], projection, obj=obj
        ), projection

    def _record_receipt(self, decision, version, change, projection, outcome):
        self.db.execute(
            """INSERT INTO record_checks(decision,version,change_id,projection,outcome)
               VALUES(?,?,?,?,?)""",
            (decision, version, change, projection, outcome),
        )

    def _record_live(self, rule, decision, *, verify=False):
        if decision["onward"] or rule["managed"] or rule["connector"] or rule["erp"]:
            return False
        version, head = decision["version"], rule["head"]
        # Follow every actual publication back to the human decision. A missing
        # link, restore or later reversion of a watched value cannot bridge a gap.
        # CROSS JOIN keeps the current link on the outside of SQLite's loop.
        # Scanning the whole decision at each hop makes the trace quadratic.
        proof = self.one(
            """WITH RECURSIVE trace(version,stamp,projection,outcome) AS (
                 SELECT :head,NULL,NULL,NULL
                 UNION ALL
                 SELECT v.parent,c.change_id,c.projection,c.outcome FROM trace t
                 JOIN versions v ON v.id=t.version AND v.doc=:doc AND v.kind='published'
                 CROSS JOIN record_checks c ON c.decision=:decision AND c.version=t.version
                 JOIN changes x ON x.id=c.change_id
                 WHERE (t.stamp IS NULL OR (c.change_id<t.stamp AND c.projection=t.projection))
                   AND ((c.outcome='issued' AND v.id=:base AND c.change_id=:decision
                         AND x.kind='release.allow' AND x.target=:target)
                     OR (c.outcome='unchanged' AND x.kind='publish' AND x.target=:doc)))
               SELECT projection FROM trace WHERE outcome='issued'""",
            dict(
                head=head,
                doc=rule["source"],
                decision=decision["id"],
                base=version,
                target=rule["doc"],
            ),
        )
        if not proof:
            return False
        policy = json.loads(rule["record"])
        if head != version and any(
            self._latest_field(head, topic, metadata_only=True)
            for topic in policy["watch"]
        ):
            return False
        anchor = self._record_anchor(
            rule, decision["issuer"], version, proof[0], decision=decision["id"]
        )
        if not anchor or encode(anchor) != decision["anchor"]:
            return False
        event = self._latest_field(version, rule["topic"], metadata_only=True)
        if event["id"] != decision["field_event"]:
            return False
        return not verify or proof[0] == _projection(
            self._record_object(rule["source"], head), policy
        )

    def _record_outcome(self, rule, d, obj, *, restore=False):
        """Use exactly the same projection for an advance check and a publication."""
        projection = _projection(obj, json.loads(rule["record"]))
        if not projection:
            return ("restored" if restore else "unverified"), None
        base = self.one(
            "SELECT projection FROM record_checks WHERE decision=? AND version=?",
            (d["id"], d["version"]),
        )
        if not base or not base[0]:
            fail(409, "Missing original projection")
        return ("unchanged" if projection == base[0] else "changed"), projection

    def _check_record_publication(self, source, version, change, verified, restore):
        """Called once under the publication transaction, while head is still the parent."""
        targets = self.db.execute(
            "SELECT DISTINCT doc FROM release_slots WHERE source=? AND record IS NOT NULL",
            (source,),
        ).fetchall()
        if not targets:
            return
        obj = None if restore else _parse(verified)
        for (doc,) in targets:
            for rule in self._slots(doc):
                if rule["source"] != source or not rule["record"]:
                    continue
                d = self._latest_decision(doc, rule["slot"])
                if (
                    not d
                    or not d["anchor"]
                    or not self._released(rule, d, None, verify=True)
                ):
                    continue
                outcome, projection = self._record_outcome(
                    rule, d, obj, restore=restore
                )
                self._record_receipt(d["id"], version, change, projection, outcome)

    def _explain_record_change(self, rule, decision, check):
        """Disclose watched names only, with independent history permission."""
        result = dict(check)
        if check["outcome"] not in ("changed", "unchanged"):
            return result
        policy = json.loads(rule["record"])
        versions = (check["previous"], check["version"])
        objects = [self._record_object(rule["source"], v) for v in versions]
        for version, obj in zip(versions, objects):
            projection = _projection(obj, policy)
            if not projection or not self.one(
                "SELECT 1 FROM record_checks WHERE decision=? AND version=? AND projection=?",
                (decision, version, projection),
            ):
                return result
        old, new = (obj["fields"] for obj in objects)
        result["fields_changed"] = [k for k in policy["watch"] if old[k] != new[k]]
        return result

    def inspect_basis(self, actor, doc, slot, *, login=None, delivery=None):
        """On-demand explanation for a current steward. Never sent to recipients."""
        with self.cv:
            ident(slot)
            rule = next((r for r in self._slots(ident(doc)) if r["slot"] == slot), None)
            if not rule or not self._steward(actor, rule):
                fail()
            plan = self._plan(doc)
            d = self._latest_decision(doc, slot)
            field = self._latest_field(rule["head"], rule["topic"], metadata_only=True)
            result = dict(
                doc=doc,
                purpose=plan["purpose"],
                recipients=plan["recipients"],
                entity=plan["entity"],
                slot=slot,
                source=rule["source"],
                topic=rule["topic"],
                version=rule["head"],
                event=field["id"] if field and field["confirmed"] else None,
                expected=d["id"] if d else 0,
                anchor=None,
                state="waiting",
                reason="undecided",
                **permission(plan, slot),
            )
            if delivery is not None:
                scope = office_delivery.offer(self, plan, slot, delivery)
                result["shared_offer"] = office_delivery.preview(
                    scope,
                    rule,
                    actor,
                    result["version"],
                    result["event"],
                    result["expected"],
                )
            if rule["record"]:
                result["policy"] = json.loads(rule["record"])
                result["anchor"], _ = self._record_offer(rule, actor, field)
            if not d:
                return result
            if d["expires"] is None:
                return dict(result, reason="withdrawn")
            if d["expires"] <= self.now():
                return dict(result, reason="expired")
            if rule["epoch"] != d["epoch"] or not self._steward(d["issuer"], rule):
                return dict(result, reason="authority_changed")
            ceiling = self._upstream(rule, verify=True)
            live = (
                ceiling is not None
                and d["expires"] <= ceiling
                and self._released(rule, d, field, verify=True)
            )
            scoped = rule["record"] and d["anchor"]
            if scoped:
                check = self.one(
                    """SELECT c.outcome,v.id AS version,v.parent AS previous,x.at
                       FROM record_checks c JOIN versions v ON v.id=c.version
                       JOIN changes x ON x.id=c.change_id
                       WHERE c.decision=? AND c.outcome<>'issued' ORDER BY c.change_id DESC LIMIT 1""",
                    (d["id"],),
                )
                if check and self.allowed(actor, rule["source"], "history"):
                    result["last_check"] = self._explain_record_change(
                        rule, d["id"], check
                    )
                if not live and check and check["outcome"] != "unchanged":
                    return dict(result, reason=check["outcome"])
            if not live:
                if not scoped and rule["head"] != d["version"]:
                    return dict(result, reason="new_version")
                return dict(result, reason="evidence_unavailable")
            result.update(expires=d["expires"], state="current", reason="exact_version")
            if delivery is not None:
                result["shared_approved"] = office_delivery.approved(
                    self, scope, rule, d
                )
            elif "shared_offer" in result:
                result["shared_approved"] = d["shared"] == encode(
                    result["shared_offer"]
                )
            if scoped and rule["head"] != d["version"]:
                result.update(state="retained", reason="unchanged")
            elif rule["erp"]:
                receipt = self.erp.retained_check(rule, d, actor, login)
                if receipt:
                    result.update(
                        state="retained",
                        reason="dependencies_unchanged",
                        last_check=receipt,
                    )
            return result
