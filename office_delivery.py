"""One authorized bit from a prerequisite to a dispatch desk, never a new grant."""

import json

import office_inventory_watch as inventory_watch

from central import encode, ident
from office_comparisons import compare
from office_files import fail, sha

USE = "delivery_review_v1"


def _find(plan, key):
    if plan:
        return next(
            (s for s in json.loads(plan["checks"] or "[]") if s["id"] == key),
            None,
        )
    return None


def _pair(a, doc, spec):
    """Bind the exact pair. Do not walk all uses or expand unrelated values."""
    slots = {r["slot"]: r for r in a._slots(doc)}
    result = []
    for side in ("need", "supply"):
        rule = slots.get(spec[side])
        if (
            not rule
            or not rule["entity"]
            or rule["managed"]
            or rule["upstream"]
            or rule["connector"]
            or rule["erp"]
        ):
            return None
        result.append(rule)
    return result


def _eligible(plan, check):
    if not check or check["kind"] not in ("materials", "stock"):
        return False
    # One decision has one optional sharing scope. Never repurpose a pool.
    pair = {check["need"], check["supply"]}
    return not any(
        "pool" in s and pair.intersection((s["need"], s["supply"]))
        for s in json.loads(plan["checks"])
    )


def validate(a, doc, project, checks, reusable, check_team):
    """Offline registration only. Direction is materials/stock -> one dispatch check."""
    seen = set()
    for spec in checks:
        if "watch" not in spec:
            continue
        if reusable:
            fail(400, "Use a dedicated delivery target")
        watch = spec["watch"]
        check_team(doc, watch["team"])
        for link in watch["inputs"]:
            source = a._plan(link["doc"])
            if "inventory" in link or "supply" in link:
                slot = link.get("supply", link.get("inventory"))
                item = link["doc"], slot
                if item in seen:
                    fail(400, "Duplicate inventory delivery route")
                inventory_watch.validate(a, source, slot, project)
                seen.add(item)
                continue
            check = _find(source, link["check"])
            if (
                not source
                or source["project"] != project
                or source["doc"] == doc
                or not _eligible(source, check)
                or not _pair(a, source["doc"], check)
            ):
                fail(409, "Expected a registered direct prerequisite in this project")
            if (check["kind"] == "materials") != ("allow_days" in link):
                fail(400, "Specify an explicit calendar allowance only for materials")
            for key in ("need", "supply"):
                item = source["doc"], check[key]
                if item in seen:
                    fail(400, "A release can authorize only one delivery route")
                seen.add(item)


def _scope(source, check, target, dispatch, link, side):
    # All fields must be echoed under basis.decide. The policy binds a role,
    # not a target employee. A grant change on either document voids this use.
    return dict(
        use=USE,
        doc=source["doc"],
        check=check["id"],
        kind=check["kind"],
        side=side,
        slot=check[side],
        target=target["doc"],
        dispatch=dispatch["id"],
        project=target["project"],
        entity=target["entity"],
        purpose=target["purpose"],
        recipients=target["recipients"],
        team=dispatch["team"],
        audience=dispatch["watch"]["team"],
        disclosure="review_delivery_only",
        scope=sha(
            encode(
                [
                    source["epoch"],
                    target["epoch"],
                    check,
                    link,
                    dispatch["need"],
                    dispatch["supply"],
                ]
            ).encode()
        ),
        **({"allow_days": str(link["allow_days"])} if "allow_days" in link else {}),
    )


def offer(a, source, slot, selector):
    """The issuer must name a registered destination. No reverse directory."""
    if not isinstance(selector, dict) or set(selector) != {
        "target",
        "dispatch",
        "check",
    }:
        fail(400, "Name the destination, dispatch and prerequisite check")
    target = a._plan(ident(selector["target"]))
    dispatch = _find(target, ident(selector["dispatch"]))
    check = _find(source, ident(selector["check"]))
    if (
        not dispatch
        or "watch" not in dispatch
        or source["project"] != target["project"]
        or not source["entity"]
        or source["entity"] != target["entity"]
        or not _eligible(source, check)
        or slot not in (check["need"], check["supply"])
    ):
        fail()
    for link in dispatch["watch"]["inputs"]:
        if link["doc"] == source["doc"] and link["check"] == check["id"]:
            side = "need" if slot == check["need"] else "supply"
            return _scope(source, check, target, dispatch, link, side)
    fail()


def preview(scope, rule, issuer, version, event, expected):
    """A stale offer cannot be moved onto a later decision by changing expected."""
    pin = sha(
        encode(
            [scope, rule["source"], rule["epoch"], issuer, version, event, expected]
        ).encode()
    )
    return dict(scope, approval=pin)


def authorized(a, source, rule, supplied, issuer, version, event, expected):
    selector = {k: supplied.get(k) for k in ("target", "dispatch", "check")}
    scope = offer(a, source, rule["slot"], selector)
    return supplied == preview(scope, rule, issuer, version, event, expected)


def approved(a, scope, rule, decision):
    """Reconstruct the consent as issued, including its exact predecessor."""
    if not decision["shared"]:
        return False
    previous = a.one(
        "SELECT coalesce(max(id),0) FROM attestations WHERE doc=? AND slot=? AND id<?",
        (rule["doc"], rule["slot"], decision["id"]),
    )[0]
    return decision["shared"] == encode(
        preview(
            scope,
            rule,
            decision["issuer"],
            decision["version"],
            decision["field_event"],
            previous,
        )
    )


def _risk(a, target, dispatch, link, dates):
    if "supply" in link:
        return inventory_watch.conflict(
            a,
            link["doc"],
            link["supply"],
            target["doc"],
            dispatch["id"],
            dates=(dates[dispatch["supply"]], dates[dispatch["need"]]),
        )
    if "inventory" in link:
        return inventory_watch.conflict(
            a, link["doc"], link["inventory"], target["doc"], dispatch["id"]
        )
    source = a._plan(link["doc"])
    check = _find(source, link["check"])
    if (
        not _eligible(source, check)
        or source["project"] != target["project"]
        or not source["entity"]
        or source["entity"] != target["entity"]
    ):
        return False
    rules = _pair(a, source["doc"], check)
    if not rules:
        return False
    releases = []
    for side, rule in zip(("need", "supply"), rules, strict=True):
        d = a._latest_decision(source["doc"], rule["slot"])
        scope = _scope(source, check, target, dispatch, link, side)
        if not d or not approved(a, scope, rule, d):
            return False
        field = a._latest_field(rule["head"], rule["topic"], metadata_only=True)
        if not a._live_input(rule, d, field):
            return False
        releases.append((rule, d, field))

    # No plaintext or record bytes until BOTH parties have opted in and are live.
    if not all(a._live_input(*r, verify=True) for r in releases):
        return False
    values = {
        r["slot"]: a._confirmed_value(d["field_event"], d["value_digest"])
        for r, d, _ in releases
    }
    (result,) = compare([check], values)
    return result["state"] == "conflict" and (
        check["kind"] == "stock" or result["days_late"] > link["allow_days"]
    )


def alerts(a, actor, plan, checks, inputs, decisions, snapshot):
    """Only the approved OR result crosses desks. Never expose how many reasons changed."""
    for spec in checks:
        watch = spec.get("watch")
        if (
            not watch
            or not a._in_team(actor, watch["team"])
            or not a._can_coordinate(actor, plan)
        ):
            continue
        dates = {r["slot"]: r.get("value") for r in inputs}
        (local,) = compare([spec], dates)
        # Missing, invalid and already conflicting dates keep their own original actions.
        if local["state"] != "aligned":
            continue
        if not any(_risk(a, plan, spec, link, dates) for link in watch["inputs"]):
            continue
        task = dict(
            doc=plan["doc"],
            purpose=plan["purpose"],
            action="review_delivery",
            dispatch=spec["id"],
        )
        if snapshot:
            # The pointer names the local job. A change behind a still-active
            # warning must not reveal a supplier, source version or second cause.
            task["_current"] = [
                plan["epoch"],
                decisions[spec["need"]],
                decisions[spec["supply"]],
                a._route_epoch(actor, spec["team"]),
                a._route_epoch(actor, watch["team"]),
            ]
        yield task


def trace(a, actor, item):
    """After resolving a current personal reference, open only the local handoff."""
    plan = a._plan(item["doc"])
    spec = _find(plan, item["dispatch"])
    if not spec or "watch" not in spec or not a._can_coordinate(actor, plan):
        fail()
    rule = next(r for r in a._slots(item["doc"]) if r["slot"] == spec["supply"])
    return dict(
        kind="delivery_watch",
        doc=plan["doc"],
        dispatch=spec["id"],
        state="review_required",
        slot=rule["slot"],
        operation="flow.get",
        contacts=a._contacts(actor, plan, "source", rule),
    )
