"""Local ERP simulation. One current workspace per employee and short individual grants.

The operator supplies synthetic snapshots under Office's single writer lock.
The snapshots and rights are ephemeral and never populate the legacy connector.
"""

from dataclasses import dataclass, field, replace
from decimal import Decimal, localcontext
import office_inventory_watch as inventory_watch
from office_supply import Estimate
import json
import re
from central import Rejected, encode, ident, integer
from office_erp import (
    Access,
    Sample,
    FAILURES,
    WITHHELD,
    VIEWS,
    _validate_value,
    fixture_reply,
    read_body,
    request,
)
from office_files import fail, finite, key, sha
from office_availability import Item
from office_stock_groups import CheckedLine

MAX_DELEGATION = 300


@dataclass(frozen=True)
class Workspace:
    principal: str
    company: str
    login: str
    until: float
    policy: str
    catalog: str | None
    inventory: tuple[tuple[Access, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Grant:
    workspace: str
    access: Access
    target: str | None
    slot: str | None
    binding: str | None
    share_conflict: bool
    onward: str | None
    notice: str | None = None
    minimum_revision: int | None = None
    preview: object | None = None
    inventory_receipt: int | None = None
    stock: CheckedLine | None = None
    delivery: str | None = None
    joint: bool = False
    estimate: Estimate | None = None

    @property
    def channel(self):
        a = self.access
        return (a.organization, a.resource, a.view)


@dataclass(frozen=True)
class Continuity:
    decision: int
    audit: int
    receipt: str


@dataclass(frozen=True)
class Fact:
    sequence: int
    revision: str | int | None
    data: str
    valid_until: float
    status: str
    proof: str | None = None
    generation: str = field(default_factory=key, compare=False)
    continuity: Continuity | None = field(default=None, compare=False)

    def same_inputs_as_predecessor(self, prior):
        return (
            self.status == prior.status == "ok"
            and type(self.revision) is int
            and type(prior.revision) is int
            and self.revision == prior.revision + 1
            and self.sequence == prior.sequence + 1
            and self.proof is not None
            and self.proof == prior.proof
            and self.data == prior.data
            and self.valid_until == prior.valid_until
        )


@dataclass(frozen=True)
class Checked:
    scope: str
    grant: Grant
    fact: Fact
    body: dict


class DelegatedERP:
    _reply = staticmethod(fixture_reply)

    def __init__(self, app):
        self.app = app
        self._workspaces = {}
        self._used = set()
        self._grants = {}
        self._facts = {}
        self._comparisons = {}
        self._gaps = {}
        self.serial = 0

    def _changed(self):
        self.serial += 1
        self.app.cv.notify_all()

    def stamp(self, now):
        if not self.serial:
            return None
        return (
            self.serial,
            sum(g.access.expires <= now for g in self._grants.values()),
            sum(f.valid_until <= now for f in self._facts.values()),
        )

    def boundary(self, now):
        return min(
            (
                at
                for at in (
                    *(g.access.expires for g in self._grants.values()),
                    *(f.valid_until for f in self._facts.values()),
                )
                if at > now
            ),
            default=None,
        )

    def workspace(self, token, company, *, policy_revision, catalog):
        """Provision the trusted host from a real synthetic Office login. No HTTP route."""
        ident(company)
        ident(policy_revision)
        if not isinstance(catalog, str) or not re.fullmatch("[0-9a-f]{64}", catalog):
            fail(400, "Invalid catalog")
        return self._enter(token, company, policy_revision, catalog)

    def stock_workspace(self, token, company, *, policy_revision, orders):
        """One steward, several exact source/target pairs. No wildcard catalog."""
        a = self.app
        ident(company)
        ident(policy_revision)
        if type(orders) not in (tuple, list) or not 2 <= len(orders) <= 16:
            fail(400, "Expected 2 to 16 assigned orders")
        with a.cv:
            actor = a.identity(token)
            inventory = []
            for row in orders:
                if type(row) not in (tuple, list) or len(row) != 4:
                    fail(400, "Expected source, target, slot and approved item")
                doc, target, slot, item = row
                if type(item) is not Item or item.company != company:
                    fail(400, "Invalid inventory catalog")
                version, epoch = self._document(ident(doc), company)
                until = a.need(actor, doc, "read", "publish")
                plan = a._plan(ident(target))
                if not plan:
                    fail()
                entry = Access(
                    actor,
                    company,
                    plan["purpose"],
                    item.resource,
                    "inventory.available",
                    doc,
                    version,
                    epoch,
                    policy_revision,
                    item.catalog,
                    until,
                )
                binding = self._validate_target(entry, target, ident(slot), None)
                if any(
                    e.document == doc or e.catalog == entry.catalog or b == binding
                    for e, b in inventory
                ):
                    fail(409, "Duplicate inventory assignment")
                inventory.append((entry, binding))
            return self._enter(token, company, policy_revision, None, tuple(inventory))

    def _enter(self, token, company, policy_revision, catalog, inventory=()):
        a = self.app
        with a.cv:
            actor = a.identity(token)
            login = sha(token.encode())
            if login in self._used:
                fail(
                    409,
                    "Rotate the synthetic login before opening a different workspace",
                )
            until = a.one("SELECT expires FROM auth WHERE token=?", (login,))[0]
            for name, desk in list(self._workspaces.items()):
                if desk.principal == actor:
                    self.close(name)
            handle = key()
            self._workspaces[handle] = Workspace(
                actor, company, login, until, policy_revision, catalog, inventory
            )
            self._used.add(login)
            self._changed()
            return handle

    def _desk(self, name):
        w = self._workspaces.get(name)
        if not w or not self.app.one(
            "SELECT 1 FROM auth WHERE person=? AND token=? AND expires=? AND expires>?",
            (w.principal, w.login, w.until, self.app.now()),
        ):
            fail()
        return w

    def close(self, workspace):
        with self.app.cv:
            if self._workspaces.pop(ident(workspace), None):
                for scope, grant in list(self._grants.items()):
                    if grant.workspace == workspace:
                        self._discard(scope)
                self._changed()

    def _discard(self, scope):
        self._comparisons.pop(scope, None)
        self._facts.pop(scope, None)
        self._gaps.pop(scope, None)
        return self._grants.pop(scope, None)

    def revoke(self, scope):
        with self.app.cv:
            if self._discard(ident(scope)):
                self._changed()

    def _document(self, doc, company):
        row = self.app.one(
            """SELECT d.head,d.epoch FROM docs d
                JOIN project_entities pe ON pe.project=d.project WHERE d.id=? AND pe.entity=?""",
            (doc, company),
        )
        if not row or not row["head"]:
            fail()
        return tuple(row)

    def delegate(
        self,
        workspace,
        *,
        document,
        purpose,
        view,
        resource,
        expires,
        target=None,
        slot=None,
        share_conflict=False,
        onward=None,
        delivery=None,
    ):
        for v in (workspace, document, purpose, view, resource):
            ident(v)
        if view not in VIEWS or type(share_conflict) is not bool:
            fail(400, "Unknown projection or invalid sharing choice")
        a = self.app
        with a.cv:
            w = self._desk(workspace)
            version, epoch = self._document(document, w.company)
            until = a.need(w.principal, document, "read")
            now = a.now()
            if not now < finite(expires) <= min(now + MAX_DELEGATION, w.until, until):
                fail(409, "Delegation exceeds the authorized interval")
            catalog = w.catalog
            if w.inventory:
                if target is None or onward is not None:
                    fail(409, "Use an assigned inventory target")
                assignment = next(
                    (pair for pair in w.inventory if pair[0].document == document), None
                )
                if assignment is None:
                    fail(409, "Unassigned inventory document")
                original, route = assignment
                catalog = original.catalog
            access = Access(
                w.principal,
                w.company,
                purpose,
                resource,
                view,
                document,
                version,
                epoch,
                w.policy,
                catalog,
                expires,
            )
            binding = None
            route_pin = None
            joint = False
            if delivery is not None:
                if (
                    not target
                    or not share_conflict
                    or onward is not None
                    or w.inventory
                    or view != "inventory.available"
                    or type(delivery) is not dict
                    or set(delivery) != {"target", "dispatch"}
                ):
                    fail(400, "Use one dedicated inventory delivery assignment")
                route_pin, joint = inventory_watch.mode(a, target, slot, **delivery)
            if target is None:
                if slot is not None or share_conflict or onward is not None:
                    fail(400, "Sharing requires an exact target")
            else:
                binding = self._validate_target(
                    access, ident(target), ident(slot), onward
                )
                if w.inventory and (
                    binding != route
                    or expires > original.expires
                    or replace(access, expires=original.expires) != original
                ):
                    fail(409, "Inventory assignment changed")
                # Replacement is explicit. No older authority can be recovered by revoking a newer one.
                for k, g in list(self._grants.items()):
                    if (g.target, g.slot) == (target, slot):
                        self._discard(k)
            scope = key()
            self._grants[scope] = Grant(
                workspace,
                access,
                target,
                slot,
                binding,
                share_conflict,
                encode(onward) if onward is not None else None,
                delivery=route_pin,
                joint=joint,
            )
            # A new grant has neither a cursor nor a reusable earlier observation.
            self._changed()
            return scope

    def invalidate(self, company, resource, view):
        """A trusted resource-wide change, without any employee's data.

        Fence the old approvals in one turn, before fetching individual
        snapshots. Only the host sees the notice used to correlate refreshes.
        A private read or a single employee's denial never calls this.
        """
        channel = (ident(company), ident(resource), ident(view))
        if view not in VIEWS:
            fail(400, "Invalid channel")
        with self.app.cv:
            notice = key()
            matched = False
            for scope, grant in self._grants.items():
                if grant.channel != channel:
                    continue
                matched = True
                self._fence(scope, notice)
            if matched:
                self._changed()
            return notice

    def _fence(self, scope, notice):
        prior = self._facts.get(scope)
        self._gaps[scope] = max(
            self._gaps.get(scope, 0), prior.sequence + 1 if prior else 1
        )
        self._comparisons.pop(scope, None)
        self._grants[scope] = replace(self._grants[scope], notice=notice)

    def _advance_revision(self, scope, revision):
        # Freshness belongs to the grant, not to a potentially missing value.
        # A higher sequence cannot make an earlier business revision current.
        grant = self._grants[scope]
        previous = self._facts.get(scope)
        floor = max(grant.minimum_revision or 0, revision)
        if previous and type(previous.revision) is int:
            floor = max(floor, previous.revision)
        if grant.minimum_revision != floor:
            self._grants[scope] = replace(grant, minimum_revision=floor)

    def _eligible(self, scope):
        """Capture only an already effective, direct release before the fence."""
        a = self.app
        prior = self._facts.get(scope)
        g = self._grants[scope]
        if not prior or not prior.proof or g.onward or scope in self._gaps:
            return None
        rule = self._rule(g)
        decision = a._latest_decision(g.target, g.slot)
        event = a._latest_field(rule["head"], rule["topic"], metadata_only=True)
        if a._released(rule, decision, event) and not decision["onward"]:
            return prior, decision
        return None

    def _batch_identity(self, matched, revision, snapshots):
        """All current projections must repeat. post still checks every value."""
        for row in snapshots.values():
            if type(row) is not dict or set(row) - {"dependencies"} != {
                "sequence",
                "data",
                "valid_until",
            }:
                fail(400, "Expected positive scoped snapshots")
        active = matched - self._gaps.keys()
        notices = {self._grants[s].notice for s in matched}
        if not active or not active <= snapshots.keys() or len(notices) != 1:
            return False, None
        for scope in active:
            fact = self._facts.get(scope)
            if (
                not fact
                or fact.revision != revision
                or fact.sequence != snapshots[scope]["sequence"]
            ):
                return False, None
        return True, notices.pop()

    def apply_change(self, company, resource, view, revision, *, snapshots):
        """Apply one trusted, already available batch of positive per-grant snapshots.

        No I/O to the source while holding the lock. For delayed answers use
        invalidate immediately and the ordinary strict snapshot path. A missing
        scope stays fenced. Withdrawals always go through revoke or negative post.
        """
        a = self.app
        channel = (ident(company), ident(resource), ident(view))
        with a.cv:
            matched = {s for s, g in self._grants.items() if g.channel == channel}
            try:
                integer(revision, 1)
                if type(snapshots) is not dict or snapshots.keys() - matched:
                    fail(409, "Unknown grant for this source change")
                retry, notice = self._batch_identity(matched, revision, snapshots)
                candidates = {} if retry else {s: self._eligible(s) for s in snapshots}
                if not retry:
                    notice = self.invalidate(*channel)
                    for scope in matched:
                        self._advance_revision(scope, revision)
                keep = {}
                for s, row in snapshots.items():
                    try:
                        self.post(
                            *channel,
                            scope=s,
                            revision=revision,
                            snapshot=True,
                            notice=notice,
                            **row,
                        )
                    except Rejected:
                        # One missing or invalid private projection cannot turn
                        # into another person's decision or forced recheck.
                        self._fence(s, notice)
                        self._changed()
                        continue
                    if not candidates.get(s):
                        continue
                    prior, decision = candidates[s]
                    current = self._facts[s]
                    if current.same_inputs_as_predecessor(prior):
                        keep[s] = (prior, current, decision)
                if keep:
                    self._record_continuity(keep)
                return dict(
                    notice=notice, unavailable=sorted(matched & self._gaps.keys())
                )
            except Exception:
                # A malformed batch or failed audit cannot keep an old approval.
                self.invalidate(*channel)
                raise

    def _record_continuity(self, keep):
        a = self.app
        serial = self.serial
        retained = {}
        with a.tx():
            for scope, (prior, current, decision) in keep.items():
                _, g, fact = self._live(scope)
                result = self._comparison(scope, g, fact)
                if (
                    fact is not current
                    or not result["anchor"]
                    or result["event"] != decision["field_event"]
                ):
                    fail(409, "Release no longer matches")
                a.need(decision["issuer"], g.access.document, "read", "publish")
                a._valid_until(decision["expires"])
                receipt = encode(
                    dict(
                        decision=decision["id"],
                        expires=decision["expires"],
                        binding=g.binding,
                        dependencies=current.proof,
                        from_sequence=prior.sequence,
                        sequence=current.sequence,
                        from_revision=prior.revision,
                        revision=current.revision,
                        anchor=result["anchor"]["erp"],
                        previous=(
                            prior.continuity.audit
                            if prior.continuity
                            and prior.continuity.decision == decision["id"]
                            else None
                        ),
                    )
                )
                audit = a.db.execute(
                    """INSERT INTO tool_audit(actor,task,op,sources,at)
                       VALUES('@hestia',NULL,'erp.revalidate',?,?)""",
                    (receipt, a.now()),
                ).lastrowid
                retained[scope] = replace(
                    current, continuity=Continuity(decision["id"], audit, receipt)
                )
        # The audit has committed. A callback can still have revoked a grant.
        if self.serial != serial:
            fail(409, "Source changed during revalidation")
        self._facts.update(retained)

    def _block(self, scope, sequence):
        self._gaps[scope] = max(self._gaps.get(scope, 0), sequence)
        self._comparisons.pop(scope, None)
        self._changed()
        fail(409, "Require a complete source snapshot")

    def _proof(self, scope, grant, dependencies):
        """Bind the complete per-use change counters without keeping their values."""
        names = None
        if grant.target:
            rule = self._rule(grant)
            names = json.loads(rule["erp"]).get("dependencies")
        if names is None and dependencies is None:
            return None
        if (
            not names
            or type(dependencies) is not dict
            or set(dependencies) != set(names)
        ):
            raise ValueError("Incomplete dependency counters")
        checked = {name: integer(dependencies[name]) for name in names}
        return sha(encode([scope, grant.binding, checked]).encode())

    def post(
        self,
        company,
        resource,
        view,
        sequence,
        *,
        scope,
        revision,
        data,
        valid_until,
        status="ok",
        snapshot=False,
        notice=None,
        dependencies=None,
        preview=None,
    ):
        """Apply a trusted projected event. A gap cannot be filled by a later delta."""
        channel = (ident(company), ident(resource), ident(view))
        if view not in VIEWS or type(snapshot) is not bool:
            fail(400, "Invalid channel")
        integer(sequence, 1)
        with self.app.cv:
            desk, grant = self._authorized(ident(scope))
            if channel != grant.channel:
                fail(409, "Wrong source projection")
            if status in ("denied", "absent"):
                # The cursor orders business observations only. A delayed
                # withdrawal is terminal even after a newer snapshot, and
                # can never affect a freshly granted scope.
                self.revoke(scope)
                if data is not None or revision is not None:
                    fail(409, "Invalid negative source event")
                return
            if desk.inventory and (preview is None or grant.inventory_receipt is None):
                fail(
                    409,
                    "The assigned catalog requires an independent inventory preview",
                )
            if grant.delivery and (preview is None or grant.inventory_receipt is None):
                fail(409, "Delivery needs a witnessed inventory preview")
            prior = self._facts.get(scope)
            if grant.preview is not preview or (
                preview is not None and prior is not None
            ):
                fail(409, "A stock preview needs its own single-use binding")
            if prior and sequence < prior.sequence:
                fail(409, "Earlier source event")
            if grant.notice != notice:
                fail(409, "Refresh against the latest change notice")
            floor = self._gaps.get(scope)
            if (floor and (not snapshot or sequence < floor)) or (
                not snapshot and sequence > (prior.sequence if prior else 0) + 1
            ):
                self._block(scope, sequence)
            try:
                if valid_until is None or finite(valid_until) <= self.app.now():
                    raise ValueError
                if status == "ok":
                    if grant.minimum_revision is not None and (
                        type(revision) is not int or revision < grant.minimum_revision
                    ):
                        raise ValueError("Earlier business revision")
                    if type(revision) is int:
                        integer(revision)
                    else:
                        ident(revision)
                    if not isinstance(data, dict) or set(data) != set(VIEWS[view]):
                        raise ValueError
                    for k, v in data.items():
                        _validate_value(k, v)
                elif (
                    status not in WITHHELD + FAILURES
                    or data is not None
                    or revision is not None
                ):
                    raise ValueError
                proof = (
                    self._proof(scope, grant, dependencies) if status == "ok" else None
                )
                fact = Fact(
                    sequence, revision, encode(data), valid_until, status, proof
                )
            except (ValueError, TypeError, Rejected, OverflowError, RecursionError):
                self._block(scope, sequence)
            if prior:
                if sequence == prior.sequence:
                    if prior != fact:
                        self._block(scope, sequence)
                    if not floor:
                        return
                if (
                    revision is not None
                    and prior.revision == revision
                    and (prior.data != fact.data or prior.proof != fact.proof)
                ):
                    self._block(scope, sequence)
                if not floor and replace(prior, sequence=sequence) == fact:
                    # A heartbeat with identical evidence advances the cursor
                    # without silently invalidating an otherwise valid approval.
                    self._facts[scope] = replace(prior, sequence=sequence)
                    return
            if type(revision) is int and (
                fact.proof or grant.minimum_revision is not None
            ):
                self._advance_revision(scope, revision)
            self._facts[scope] = fact
            self._gaps.pop(scope, None)
            if grant.target is not None:
                self._refresh(scope)
            self._changed()

    def _authorized(self, scope):
        g = self._grants.get(scope)
        if not g or self.app.now() >= g.access.expires:
            fail()
        a = g.access
        w = self._desk(g.workspace)
        self.app.need(a.principal, a.document, "read")
        if self._document(a.document, a.organization) != (a.version, a.epoch):
            fail(409, "Refresh the signed source")
        if g.target is not None and g.binding != self._validate_target(
            a, g.target, g.slot, json.loads(g.onward) if g.onward else None
        ):
            fail(409, "Target scope changed")
        if g.preview is not None:
            g.preview.verify(self.app, g)
            if g.inventory_receipt is not None and not self.app.one(
                "SELECT 1 FROM inventory_heads WHERE receipt=?", (g.inventory_receipt,)
            ):
                fail(409, "A newer inventory check superseded this preview")
        return w, g

    def _live(self, scope):
        w, g = self._authorized(scope)
        fact = self._facts.get(scope)
        if scope in self._gaps or not fact or self.app.now() >= fact.valid_until:
            fail(409, "Source not current")
        return w, g, fact

    def _personal(self, actor, scope, login):
        g = self._grants.get(scope)
        if (
            not g
            or g.access.principal != actor
            or self._desk(g.workspace).login != login
        ):
            fail()
        _, _, fact = self._live(scope)
        return g, fact

    def guard(self, actor, login, checked):
        g, fact = self._personal(actor, checked.scope, login)
        if g is not checked.grant or fact.generation != checked.fact.generation:
            fail(409, "Refresh the source observation")

    def read(self, actor, scope, login):
        with self.app.cv:
            if not self.serial:
                fail(503, "No delegated test source")
            g, fact = self._personal(actor, ident(scope), login)
            sample = Sample(g.access, fact.revision, fact.data, fact.status)
            q = request(scope, sample)
            q.update(
                workspace=g.workspace,
                sequence=fact.sequence,
                valid_until=fact.valid_until,
                generation=fact.generation,
            )
            if fact.proof:
                q["dependencies_sha256"] = fact.proof
        try:
            raw = self._reply(json.loads(encode(q)), sample)
            body = read_body(raw, q, sample)
        except (OSError, Rejected) as exc:
            # A failed recheck must also fence earlier approvals. An old reply
            # cannot withdraw a replacement grant or a later good observation.
            with self.app.cv:
                if (
                    self._grants.get(scope) is g
                    and self._facts.get(scope)
                    and self._facts[scope].generation == fact.generation
                ):
                    self.revoke(scope)
            if isinstance(exc, OSError):
                fail(503, "Read unavailable")
            raise
        with self.app.cv:
            checked = Checked(scope, g, fact, body)
            self.guard(actor, login, checked)
            # A steward needs a usable ceiling rather than probing for the
            # source's shorter lifetime by repeated failed release decisions.
            checked.body["valid_until"] = min(g.access.expires, fact.valid_until)
            if g.target is not None:
                checked.body["valid_until"] = min(
                    checked.body["valid_until"],
                    self.app.need(actor, g.access.document, "read", "publish"),
                )
                self._refresh(scope)
                checked.body.update(self._comparison(scope, g, fact))
                if g.preview is not None:
                    checked.body["preview_only"] = True
                    if g.joint and g.estimate and fact.status == "ok":
                        checked.body["supply_review"] = g.estimate.desk()
                    if (
                        g.delivery
                        and g.inventory_receipt
                        and checked.body["comparison"] == "conflict"
                    ):
                        # Only the original employee's protected erp.check projection.
                        # Never put quantities into a warning, consent, or handover.
                        field = self.app._latest_field(
                            g.access.version, "stock.required"
                        )
                        supplied = json.loads(fact.data)
                        with localcontext() as ctx:
                            ctx.prec = 28
                            gap = Decimal(field["text"]) - Decimal(supplied["quantity"])
                        checked.body["shortfall"] = format(gap, "f")
                        checked.body["required"] = field["text"]
                if fact.proof:
                    checked.body["dependencies"] = json.loads(self._rule(g)["erp"])[
                        "dependencies"
                    ]
            return checked

    def _validate_target(self, access, target, slot, onward):
        a = self.app
        plan = a._plan(target)
        rule = next((r for r in a._slots(target) if r["slot"] == slot), None)
        if (
            not rule
            or not rule["erp"]
            or not plan
            or rule["source"] != access.document
            or rule["entity"] != access.organization
            or plan["purpose"] != access.purpose
            or not a._steward(access.principal, rule)
        ):
            fail()
        spec = json.loads(rule["erp"])
        if (spec["view"], spec["resource"]) != (access.view, access.resource):
            fail()
        child = None
        if onward is not None:
            if not isinstance(onward, dict) or set(onward) != {
                "doc",
                "slot",
                "topic",
                "entity",
                "recipients",
                "purpose",
            }:
                fail(400, "Invalid onward scope")
            if onward != a._derivative_scope(
                target, ident(onward["doc"]), ident(onward["slot"])
            ):
                fail(409, "Onward use not approved")
            child = a._plan(onward["doc"])["epoch"]
        return sha(
            encode(
                [
                    target,
                    slot,
                    plan["epoch"],
                    plan["entity"],
                    plan["recipients"],
                    rule["erp"],
                    rule["topic"],
                    rule["team"],
                    onward,
                    child,
                ]
            ).encode()
        )

    def field_changed(self, document, topic):
        """Called under the writer lock only after a successful human edit."""
        for scope, grant in self._grants.items():
            if grant.target and grant.access.document == document:
                self._refresh(scope, topic)

    def _rule(self, g):
        return next(r for r in self.app._slots(g.target) if r["slot"] == g.slot)

    def _refresh(self, scope, topic=None):
        # Compare at the source. Readers of the handover can validate the
        # projection from metadata alone and cannot trigger an expansion.
        try:
            _, g, fact = self._live(scope)
        except Rejected:
            self._comparisons.pop(scope, None)
            return
        rule = self._rule(g)
        if topic is not None and topic != rule["topic"]:
            return
        current = self.app._latest_field(g.access.version, rule["topic"])
        if current and current["confirmed"] and fact.status == "ok":
            state = compare_claim(
                current["text"], json.loads(rule["erp"]), json.loads(fact.data)
            )
            self._comparisons[scope] = (fact.generation, current["id"], state)
        else:
            self._comparisons.pop(scope, None)

    def _comparison(self, scope, g, fact):
        rule = self._rule(g)
        current = self.app._latest_field(
            g.access.version, rule["topic"], metadata_only=True
        )
        cached = self._comparisons.get(scope)
        state = "unverified"
        anchor = None
        if (
            current
            and current["confirmed"]
            and cached
            and cached[:2] == (fact.generation, current["id"])
        ):
            state = cached[2]
            # Inventory preflight alone carries no authority to release an order.
            if state == "compatible" and g.preview is None:
                anchor = {
                    "erp": sha(
                        encode(
                            [
                                scope,
                                g.binding,
                                fact.generation,
                                fact.revision,
                                current["id"],
                            ]
                        ).encode()
                    )
                }
        return dict(
            target=g.target,
            slot=g.slot,
            event=current["id"] if current and current["confirmed"] else None,
            comparison=state,
            anchor=anchor,
        )

    def delivery_assignment(self, doc, slot, pin):
        for scope, grant in self._grants.items():
            if (grant.target, grant.slot, grant.delivery) == (doc, slot, pin):
                desk, grant = self._authorized(scope)
                if (
                    grant.share_conflict
                    and not grant.onward
                    and scope not in self._gaps
                ):
                    return scope, desk, grant
        fail()

    def _bound(self, rule):
        for scope, g in self._grants.items():
            if (g.target, g.slot) == (rule["doc"], rule["slot"]):
                w, _, fact = self._live(scope)
                return w, g, fact, self._comparison(scope, g, fact)
        fail()

    def issue_check(self, rule, actor, login, expires, anchor, onward):
        try:
            w, g, fact, result = self._bound(rule)
        except Rejected:
            fail(409, "Check the current delegated source")
        if w.principal != actor or w.login != login:
            fail()
        if (
            not anchor
            or anchor != result["anchor"]
            or expires > min(g.access.expires, fact.valid_until)
            or (onward is not None and encode(onward) != g.onward)
        ):
            fail(409, "Use a current matching check for this release")

    def supports(self, rule, decision):
        try:
            w, g, fact, result = self._bound(rule)
        except Rejected:
            return False
        return (
            w.principal == decision["issuer"]
            and result["anchor"] is not None
            and (
                decision["anchor"] == encode(result["anchor"])
                or (
                    fact.continuity is not None
                    and fact.continuity.decision == decision["id"]
                    and self.app.one(
                        """SELECT 1 FROM tool_audit WHERE id=? AND actor='@hestia'
                           AND task IS NULL AND op='erp.revalidate' AND sources=?""",
                        (fact.continuity.audit, fact.continuity.receipt),
                    )
                    is not None
                )
            )
            and decision["expires"] <= min(g.access.expires, fact.valid_until)
            and (not decision["onward"] or decision["onward"] == g.onward)
        )

    def retained_check(self, rule, decision, actor, login):
        """After supports(), share only revision numbers with the bound issuer."""
        w, _, fact, _ = self._bound(rule)
        if w.principal != actor or w.login != login:
            fail()
        proof = fact.continuity
        if proof and proof.decision == decision["id"]:
            row = json.loads(proof.receipt)
            return {
                k: row[k]
                for k in ("from_revision", "revision", "from_sequence", "sequence")
            }
        return None

    def signal(self, rule, actor=None):
        """Source sees its own result. Recipient sees only an authorized conflict."""
        try:
            w, g, _, result = self._bound(rule)
        except Rejected:
            return None
        if actor is not None:
            return result["comparison"] if w.principal == actor else None
        if g.share_conflict and result["comparison"] == "conflict":
            return "conflict"
        return None


def gate_spec(topic, spec):
    if not isinstance(spec, dict):
        fail(400, "Require an ERP comparison rule")
    expected = {"view", "resource"}
    if topic == "stock.required" and spec.get("view") == "inventory.available":
        expected.add("unit")
    elif topic != "ship.promised" or spec.get("view") != "shipping.earliest":
        fail(400, "No approved comparison for this field")
    if set(spec) - {"dependencies"} != expected:
        fail(400, "Invalid comparison fields")
    rule = {k: ident(spec[k]) for k in expected}
    if "dependencies" in spec:
        names = spec["dependencies"]
        if type(names) is not list or not 1 <= len(names) <= 8:
            fail(400, "Expected 1 to 8 dependencies")
        unique = {ident(name) for name in names}
        if len(unique) != len(names) or rule["view"] not in unique:
            fail(400, "Require the primary view and unique dependencies")
        rule["dependencies"] = sorted(unique)
    return encode(rule)


def compare_claim(text, spec, data):
    try:
        if spec["view"] == "shipping.earliest":
            _validate_value("date", text)
            compatible = text >= data["date"]
        else:
            _validate_value("quantity", text)
            if (
                data["review_required"]
                or data["unit"] != spec["unit"]
                or Decimal(text) == 0
            ):
                return "unverified"
            compatible = Decimal(text) <= Decimal(data["quantity"])
        return "compatible" if compatible else "conflict"
    except ValueError:
        return "unverified"
