"""Human commitments survive a short-lived stock check, never its grants or values."""

import json

from central import encode
from office_files import fail
from office_stock_groups import assessments, _hash


def inventory(members):
    # Existing follow-ups always have a nonempty comparison identifier.
    return members[0][1] is None


def _access(app, actor, members):
    """Rights to a personal list of targets. No source or inventory reads."""
    team = members[0][4][0]
    if not app._in_team(actor, team):
        return None
    epochs = [app._route_epoch(actor, team)]
    for doc, _, epoch, _, (route, _) in members:
        plan = app._plan(doc)
        if (
            route != team
            or not app._can_coordinate(actor, plan)
            or plan["epoch"] != epoch
        ):
            return None
        epochs.append(app._route_epoch(actor, plan["recipients"]))
    return _hash(["stock.volunteer.v1", actor, members, epochs])


def _active(app, row, members):
    if not row or row["closed"]:
        return False
    if row["members"] != encode(members):
        fail(409, "Inconsistent stock review")
    scope, _ = json.loads(row["consent"])
    return bool(scope and scope == _access(app, row["owner"], members))


def _jobs(members):
    return [dict(doc=doc, slot=slot) for doc, _, _, slot, _ in members]


def _status(app, row, live):
    if live and not live.short:
        return "verified"
    if not live:
        return "unverified"
    if row["check_at"] <= app.now():
        return "due"
    if row["revision"] != row["opened"]:
        return "offered"
    _, observed = json.loads(row["consent"])
    return "handling" if observed == live.observation else "changed"


def _summary(actor, row, state):
    return dict(
        state=state,
        mine=row["owner"] == actor,
        check_at=row["check_at"],
        can_help=False,
        revision=_hash([actor, row["id"], row["revision"], state]),
    )


def progress(app, actor, live, row):
    if _active(app, row, live.members):
        return _summary(actor, row, _status(app, row, live))


def preview(app, actor, ref, live, row):
    members = live.members
    access = _access(app, actor, members)
    if not access or not live.short:
        fail()
    current = progress(app, actor, live, row)
    state = current["state"] if current else "open"
    consent = encode([access, live.observation])
    prior = [row["id"], row["revision"]] if row else None
    view = dict(
        kind="stock_review",
        ref=ref,
        pin=_hash(["stock.take.v1", ref, live.proof, consent, state, prior]),
        state=state,
        audience="current_stock_coordinators",
        handler_on_take=actor,
        jobs=_jobs(members),
    )
    if current:
        view.update(mine=current["mine"], check_at=current["check_at"])
        if state != "due":
            view["handler"] = row["owner"]
        if current["mine"]:
            view["case"] = row["id"]
    return view, members, live, row, consent


def guard_take(app, actor, live, check_at):
    # The commitment can span a night. Only the taking transaction needs the
    # fresh stock proof. The employee must be able to review every target.
    ceiling = min(app._coordinator_deadline(actor, row[0]) for row in live.members)
    if not app.now() < check_at < ceiling:
        fail(409, "Review within your coordinating permissions")
    app._valid_until(min(check_at, live.until))


def readings(app, actor):
    """A completed reading can only correspond to one exact set of live slots."""
    return {
        encode(live.members): live
        for _, _, live in assessments(app, actor)
        if live is not None
    }


def recheck(app, actor, live):
    # Also catch a file replaced during the transaction without a ledger write.
    if live and readings(app, actor).get(encode(live.members)) != live:
        fail(409, "Refresh the inventory review")


def outcome(app, actor, row, members, readings_for_actor):
    scope, _ = json.loads(row["consent"])
    if not scope or scope != _access(app, actor, members):
        fail()
    result = dict(kind="stock_review", case=row["id"], check_at=row["check_at"])
    if row["closed"]:
        state = row["closed"]
        if state == "released" and app.one(
            """SELECT 1 FROM changes WHERE id=? AND kind='followup.finish'
               AND actor=? AND target=?""",
            (row["revision"], actor, row["id"]),
        ):
            state = "reviewed"
        return dict(result, state=state)
    live = readings_for_actor().get(row["members"])
    state = _status(app, row, live)
    result.update(state=state, jobs=_jobs(members))
    if state == "verified":
        result["proof"] = _hash(
            ["stock.finish.v1", row["id"], row["revision"], live.proof]
        )
    else:
        due = row["check_at"] <= app.now()
        offered = row["opened"] != row["revision"]
        result.update(due=due, offered=offered)
        if not due and not offered:
            result["handoff_pin"] = _hash(
                [
                    "stock.handoff.v1",
                    row["id"],
                    row["revision"],
                    scope,
                    live.proof if live else None,
                ]
            )
    return result


def items(app, actor):
    """Live shortages or private reminders. Never reconstruct numbers after loss."""
    matches = {}
    for task, detail, live in assessments(app, actor):
        if live is not None:
            matches[encode(live.members)] = live
        if task is not None:
            yield task, detail, live
    rows = app.db.execute(
        """SELECT * FROM followups WHERE owner=? AND closed IS NULL
           ORDER BY opened DESC""",
        (actor,),
    )
    for row in rows:
        members = app._case_members(row)
        if not inventory(members) or not _active(app, row, members):
            continue
        live = matches.get(row["members"])
        if live and live.short:
            continue  # The existing conflict already carries this person's case.
        state = _status(app, row, live)
        due = row["check_at"] <= app.now()
        task = dict(
            action="review_inventory",
            inventory=state,
            orders=len(members),
            _due=due,
            _group=_hash(["stock.reminder.v1", row["id"]]),
            _expires=min(row["check_at"], live.until) if live else row["check_at"],
            _current=[row["revision"], due, live.proof if live else None],
        )
        detail = dict(kind="stock_review", operation="followup.get", case=row["id"])
        yield task, detail, None


def change(app, actor, case, value, nonce, *, finish):
    """Offer a handover or acknowledge a fresh, sufficient set. No assignment."""
    op = "followup.finish" if finish else "followup.handoff"
    selected = None
    with app.tx(check_source=lambda: recheck(app, actor, selected)):

        def update():
            nonlocal selected
            row = app._my_case(actor, case)
            members = app._case_members(row)
            if row["closed"] or not inventory(members):
                fail(409, "Expected an active inventory review")
            current = readings(app, actor)
            selected = current.get(row["members"])
            result = outcome(app, actor, row, members, lambda: current)
            if result.get("proof" if finish else "handoff_pin") != value:
                fail(409, "Refresh the inventory review")
            if selected:
                app._valid_until(selected.until)
            if not finish:
                app._valid_until(row["check_at"])
            event = app.event(op, case, actor)
            app.db.execute(
                "UPDATE followups SET revision=?,closed=? WHERE id=?",
                (event, "released" if finish else None, case),
            )
            return {"reviewed" if finish else "offered": case}

        return app.remember(actor, op, nonce, [case, value], update)
