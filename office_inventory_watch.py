"""A single delivery-review bit from one witnessed, employee-bound preview.

The ordinary ERP gate can never release on a preview. This separate advisory
requires a source-approved route plus two distinct upstream people. Decisions
belong to an exact grant and field event and have no life after the grant.
"""

import json

from central import Rejected, encode, ident
from office_files import fail, sha


def _pin(parts):
    return sha(encode(parts).encode())


def validate(a, source, slot, project):
    if (
        not source
        or source["project"] != project
        or source["reusable"]
        or source["template"]
    ):
        fail(409, "Expected a dedicated inventory plan in this project")
    rule = next((r for r in a._slots(source["doc"]) if r["slot"] == slot), None)
    if (
        not rule
        or not rule["erp"]
        or rule["managed"]
        or rule["upstream"]
        or rule["connector"]
        or rule["topic"] != "stock.required"
        or not rule["entity"]
        or rule["entity"] != source["entity"]
        or set(json.loads(rule["erp"])) != {"view", "unit", "resource"}
        or json.loads(rule["erp"])["view"] != "inventory.available"
    ):
        fail(409, "Expected a direct same-entity inventory preview")
    return rule


def _policy(a, doc, slot, target, dispatch):
    source, plan = a._plan(ident(doc)), a._plan(ident(target))
    if not plan or not source or plan["entity"] != source["entity"]:
        fail()
    rule = validate(a, source, ident(slot), plan["project"])
    key = ident(dispatch)
    spec = next((s for s in json.loads(plan["checks"] or "[]") if s["id"] == key), None)
    matches = [
        link
        for link in (spec or {}).get("watch", {}).get("inputs", ())
        if link["doc"] == doc and link.get("supply", link.get("inventory")) == slot
    ]
    if len(matches) != 1:
        fail()
    policy = dict(
        use="supply_delivery_v1" if "supply" in matches[0] else "inventory_delivery_v1",
        doc=doc,
        slot=slot,
        source=rule["source"],
        company=rule["entity"],
        resource=json.loads(rule["erp"])["resource"],
        target=target,
        dispatch=key,
        purpose=plan["purpose"],
        recipients=plan["recipients"],
        audience=spec["watch"]["team"],
        disclosure="review_delivery_only",
        binding=_pin(
            [
                rule["epoch"],
                rule["head"],
                rule["team"],
                rule["erp"],
                source["epoch"],
                source["head"],
                source["purpose"],
                source["recipients"],
                plan["epoch"],
                plan["head"],
                plan["project"],
                spec,
            ]
        ),
    )
    return policy, rule, spec


def route(a, doc, slot, target, dispatch):
    """Resolved by the trusted host for the issuer's pre-approved allowlist."""
    return _pin(_policy(a, doc, slot, target, dispatch)[0])


def mode(a, doc, slot, target, dispatch):
    policy = _policy(a, doc, slot, target, dispatch)[0]
    return _pin(policy), policy["use"] == "supply_delivery_v1"


def _assignment(a, doc, slot, target, dispatch):
    policy, rule, spec = _policy(a, doc, slot, target, dispatch)
    scope, desk, grant = a.erp.delivery_assignment(doc, slot, _pin(policy))
    field = a._latest_field(rule["head"], rule["topic"], metadata_only=True)
    if (
        not field
        or not field["confirmed"]
        or field["author"] == desk.principal
        or (grant.preview and grant.preview.event != field["id"])
    ):
        fail()
    people = {"need": field["author"], "supply": desk.principal}
    until = grant.access.expires
    revisions = []
    for actor in people.values():
        staff = a.staff.state(actor)
        if not staff or not staff["active"]:
            fail()
        revisions.append(staff["revision"])
        until = min(until, a.need(actor, rule["source"], "read", "publish"))
    # Changing a date decision requires fresh consent. Neither the date values
    # nor their approval state or expiration times travel upstream.
    dates = [a._latest_decision(target, spec[key]) for key in ("need", "supply")]
    pin = _pin(
        [
            policy,
            scope,
            grant.binding,
            grant.access.catalog,
            people,
            revisions,
            field["id"],
            [d["id"] if d else 0 for d in dates],
            until,
        ]
    )
    return (
        dict(policy, event=field["id"], version=rule["head"], expires=until),
        pin,
        people,
        scope,
        desk,
    )


def _decision(a, pin, side, actor):
    key = _pin([pin, side])
    previous = a.one(
        """SELECT id,kind FROM changes WHERE target=? AND actor=?
           AND kind IN ('inventory_notice.allow','inventory_notice.withdraw')
           ORDER BY id DESC LIMIT 1""",
        (key, actor),
    )
    return (
        key,
        previous["id"] if previous else 0,
        bool(previous and previous["kind"] == "inventory_notice.allow"),
    )


def _offer(a, actor, login, doc, slot, target, dispatch):
    # Reject unrelated desks before accessing a preview, a date decision or
    # any other person's grant. Unknown and inaccessible assignments look alike.
    rule = next((r for r in a._slots(ident(doc)) if r["slot"] == ident(slot)), None)
    if not rule or not rule["erp"] or rule["topic"] != "stock.required":
        fail()
    a.need(actor, rule["source"], "read", "publish")
    field = a._latest_field(rule["head"], rule["topic"], metadata_only=True)
    if not field or (field["author"] != actor and not a._steward(actor, rule)):
        fail()
    offer, pin, people, scope, desk = _assignment(a, doc, slot, target, dispatch)
    side = next((k for k, person in people.items() if person == actor), None)
    if not side or (side == "supply" and login != desk.login):
        fail()
    # A purpose can be accepted before the read. Once a receipt exists the
    # longer workspace lease must not authorize decisions on an expired fact.
    # Keep the source validity and preview timing out of the other desk's view.
    if a.erp._grants[scope].inventory_receipt is not None:
        _, _, fact = a.erp._live(scope)
        a._valid_until(fact.valid_until)
    key, previous, active = _decision(a, pin, side, actor)
    # No other person's consent, ERP value, ticket or receipt on this surface.
    return dict(offer, side=side, active=active, pin=_pin([key, previous, actor])), key


def inspect(a, actor, login, doc, slot, target, dispatch):
    with a.cv:
        return _offer(a, actor, login, doc, slot, target, dispatch)[0]


def decide(a, actor, login, doc, slot, target, dispatch, active, pin, nonce):
    if type(active) is not bool or type(pin) is not str:
        fail(400, "Expected an explicit decision and a current preview")
    with a.tx():
        current, key = _offer(a, actor, login, doc, slot, target, dispatch)

        def save():
            if pin != current["pin"] or active == current["active"]:
                fail(409, "Inspect this inventory notice again")
            a._valid_until(current["expires"])
            kind = "inventory_notice.allow" if active else "inventory_notice.withdraw"
            change = a.event(kind, key, actor)
            # Keep audit linkage without storing the employee login or stock amounts.
            record = dict(current, active=active, change=change, decision=key)
            a.db.execute(
                "INSERT INTO tool_audit(actor,task,op,sources,at) VALUES(?,NULL,?,?,?)",
                (actor, kind, encode(record), a.now()),
            )
            return dict(decision=change)

        return a.remember(
            actor,
            "delivery.decide",
            nonce,
            [doc, slot, target, dispatch, active, pin],
            save,
        )


def conflict(a, doc, slot, target, dispatch, *, dates=None):
    """Resolve metadata under the reader lock. Missing authority is never stock."""
    try:
        _, pin, people, scope, _ = _assignment(a, doc, slot, target, dispatch)
        if not all(_decision(a, pin, k, p)[2] for k, p in people.items()):
            return False
        _, grant, fact = a.erp._live(scope)
        if (
            not grant.preview
            or not grant.inventory_receipt
            or grant.stock
            or fact.status != "ok"
            or type(fact.revision) is not int
        ):
            return False
        result = a.erp._comparison(scope, grant, fact)
        if dates is not None:
            if (
                not grant.joint
                or not grant.estimate
                or result["anchor"] is not None
                or result["comparison"] not in ("compatible", "conflict")
            ):
                return False
            return grant.estimate.compare(*dates).review
        return (
            not grant.joint
            and result["comparison"] == "conflict"
            and result["anchor"] is None
        )
    except Rejected:
        return False
