"""One changed date and three approved documents, with or without live dependencies.

These are deterministic submission orders. No human speed, AI adoption, or
frequency in a workplace can be inferred from the enumerated schedules.
"""

import argparse
import base64
import hashlib
from itertools import combinations
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace

from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from qa_backend import require
from qa_coordination import Client, loopback

JOBS = ("sales", "warehouse", "freight")
ARMS = ("manual", "linked")
ORIGINAL = "2032-04-10"
DELAYED = "2032-04-16"
RULE = dict(resource="order-8", view="shipping.earliest")


def provision(app, tracked, *, dependencies=None):
    tokens = app.seed(
        ["planner", "lead", "quality", *JOBS],
        dict(works=["planner"], orders=["lead", *JOBS], inspection=["quality"]),
        [
            ("plan", "works", ["planner"]),
            ("sign", "orders", ["lead"]),
            *((role, "orders", ["lead", role]) for role in JOBS),
        ],
    )
    parent = app.create("planner", "works", "Dispatch promise", "source")["doc"]
    targets = {}
    for role in JOBS:
        doc = app.create(role, "orders", role, "output")["doc"]
        targets[role] = doc
        for right in ("read", "publish", "history", "discover"):
            app.rule(role, doc, "p:lead", right, True, None, "grant-" + right)
        slot = dict(slot="date", source=parent, topic="ship.promised", team="plan")
        if tracked:
            slot["erp"] = (
                RULE
                if dependencies is None
                else dict(RULE, dependencies=dependencies[role])
            )
        app.configure_release(
            "local-operator",
            doc,
            role,
            "sign",
            role,
            [slot],
            dict(works="plant", orders="office"),
            role,
        )
    qa = app.create("quality", "inspection", "Unrelated inspection", "other")["doc"]
    return Client(tokens), parent, targets, qa


def staged_order(
    app, client, parent, targets, qa, sink, tracked, *, counters=None, render=None
):
    """Use the same authenticated preparation and receipt checks across both studies."""

    def text_for(role, day):
        return render(role, day) if render else role + " " + day

    call = client.call
    until = time.time() + 240
    source = client.issue("planner", parent, "Schedule")
    desk = app.erp.workspace(
        client.tokens["planner"], "plant", policy_revision="plan-1", catalog="9" * 64
    )
    scopes = {}
    for role in JOBS:
        restriction = (
            dict(target=targets[role], slot="date", share_conflict=True)
            if tracked
            else {}
        )
        scopes[role] = app.erp.delegate(
            desk, document=parent, purpose=role, expires=until, **RULE, **restriction
        )

    def supply(seq, rev, date, *, notice=None):
        held = []
        for role, scope in scopes.items():
            app.erp.post(
                "plant",
                RULE["resource"],
                RULE["view"],
                seq,
                scope=scope,
                revision=rev,
                data={"date": date},
                valid_until=until,
                notice=notice,
                snapshot=notice is not None,
                dependencies=counters[role] if counters else None,
            )
            if notice is not None and role == JOBS[0]:
                # The first new answer is already in. The two other purposes
                # still have no fresh answer, including in the manual arm.
                for other in JOBS[1:]:
                    call("planner", "erp.check", 409, scope=scopes[other])
                for owner, target in targets.items():
                    if call(owner, "basis.get", doc=target)["basis"] is None:
                        held.append(owner)
                require(
                    held == (list(JOBS) if tracked else []),
                    "partial refresh left stale authority",
                )
        return held

    def promise(value, expected):
        return call(
            "planner",
            "field.set",
            doc=parent,
            topic="ship.promised",
            version=source,
            value=value,
            expected=expected,
        )["event"]

    def prepare(who, doc, v, body):
        req = call(
            who,
            "propose",
            doc=doc,
            v=v,
            dest="fixture:inbox",
            purpose=who,
            body=body,
            expiry=until,
        )
        approval = dict(i=req["proposal"], digest=req["digest"])
        call(who, "approve", **approval)
        return approval

    def sign(role, event, day, prior=None):
        # Both teams inspect the same earliest date, receive a separate human
        # release and require the same independent review.
        obs = call("planner", "erp.check", scope=scopes[role])
        require(obs["data"] == {"date": day}, "manual source check")
        doc = targets[role]
        release = call(
            "planner",
            "basis.decide",
            doc=doc,
            slot="date",
            source=parent,
            version=source,
            event=event,
            expected=prior["decision"] if prior else 0,
            active=True,
            expires=obs["valid_until"] - 10,
            anchor=obs.get("anchor"),
        )
        view = call(role, "basis.get", doc=doc)
        require(
            view["inputs"][0]["value"] == day and view["basis"], "wrong approved date"
        )
        text = text_for(role, day)
        v = client.issue(
            role,
            doc,
            text,
            basis=view["basis"],
            parent=prior["version"] if prior else None,
        )
        return dict(
            version=v,
            decision=release["decision"],
            approval=prepare(role, doc, v, text),
        )

    def deliver(role, order, day, *, blocked=False):
        reply = call(role, "deliver", 409 if blocked else 200, **order["approval"])
        i = order["approval"]["i"]
        if blocked:
            require(not (sink.root / i).exists(), "stale output reached local inbox")
            return
        raw = (sink.root / i).read_bytes()
        require(
            hashlib.sha256(raw).hexdigest() == reply["receipt"], "independent receipt"
        )
        packet = json.loads(raw)
        text = text_for(role, day)
        require(
            packet["actor"] == role
            and packet["doc"] == targets[role]
            and packet["version"] == order["version"]
            and packet["body"] == text
            and base64.b64decode(packet["attachment"], validate=True) == text.encode(),
            "local bytes did not match the promise",
        )

    supply(1, 1, ORIGINAL)
    event = promise(ORIGINAL, 0)
    initial = {role: sign(role, event, ORIGINAL) for role in JOBS}
    independent = client.issue("quality", qa, "Appearance inspected")
    control = prepare("quality", qa, independent, "Appearance inspected")
    return SimpleNamespace(
        scopes=scopes,
        until=until,
        event=event,
        initial=initial,
        control=control,
        promise=promise,
        supply=supply,
        sign=sign,
        deliver=deliver,
    )


def schedule(app, client, parent, targets, qa, sink, tracked, kind, during, before):
    call = client.call
    order = staged_order(app, client, parent, targets, qa, sink, tracked)
    initial, event = order.initial, order.event
    deliver, control = order.deliver, order.control
    for role in before:
        deliver(role, initial[role], ORIGINAL)

    # Both fixtures acquire the new observation before downstream calls.
    # One uses the last approved manual copy until the scheduled human check.
    date = DELAYED if kind == "delay" else ORIGINAL
    revision = 1 if kind == "heartbeat" else 2
    notice = (
        app.erp.invalidate("plant", RULE["resource"], RULE["view"])
        if revision != 1
        else None
    )
    held = order.supply(2, revision, date, notice=notice)
    receipt = call("quality", "deliver", **control)
    require(
        sink.lookup(control["i"]) == receipt["receipt"], "unrelated work interrupted"
    )
    blocked = tracked and revision != 1
    for role in during:
        deliver(role, initial[role], ORIGINAL, blocked=blocked)

    prior_to_check = {role: client.actions(role) for role in JOBS}
    submitted = [role for role in during if sink.lookup(initial[role]["approval"]["i"])]
    # Same explicit intervention in both arms. This is the only change in the
    # human claim. A fresh version with the same date costs a recheck only.
    for role in JOBS:
        obs = call("planner", "erp.check", scope=order.scopes[role])
        require(
            obs["data"] == {"date": date} and obs["revision"] == revision,
            "checkpoint input",
        )
    if date != ORIGINAL:
        event = order.promise(date, event)
    renew = date != ORIGINAL or blocked
    corrections = []
    for role in JOBS:
        old = initial[role]
        if renew:
            actions = client.actions(role)
            if actions == ["correct_delivery"]:
                corrections.append(role)
            else:
                require(
                    actions == ["recheck"], "updated claim did not fence old version"
                )
            current = order.sign(role, event, date, old)
            deliver(role, current, date)
        elif role not in submitted and role not in before:
            deliver(role, old, date)
        require(not client.actions(role), "work not settled")
    require(
        set(corrections)
        == (set(submitted) | set(before) if date != ORIGINAL else set()),
        "wrong set of recipients for correction",
    )
    require(
        len(list(sink.root.iterdir())) == 1 + len(JOBS) + len(corrections),
        "extra packet",
    )
    return dict(
        stale_at_submission=submitted if date != ORIGINAL else [],
        blocked_before_checkpoint=[role for role in during if role not in submitted],
        unavailable_approvals_after_first_refresh=held,
        open_before_checkpoint=prior_to_check,
        owners_with_correction=corrections,
        replacement_versions=len(JOBS) if renew else 0,
        current_outputs=len(JOBS),
        independent_outputs=1,
        requests=len(client.calls),
    )


def run_case(tracked, kind, during, before):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        app = Office(base / "data", engine=Offline(), workers=0)
        try:
            client, source, docs, qa = provision(app, tracked)
            sink = LocalFixtureSink(base / "sink")
            with loopback(app, client, sink):
                return schedule(
                    app, client, source, docs, qa, sink, tracked, kind, during, before
                )
        finally:
            app.stop()


def run():
    # All subsets, fixed order within a subset. These are not a probability
    # sample. There is no simulated staff member, wall clock delay, or model.
    schedules = [
        ("delay", group, ()) for size in range(4) for group in combinations(JOBS, size)
    ]
    schedules += [
        ("heartbeat", JOBS, ()),
        ("revision", JOBS, ()),
        ("delay", JOBS[1:], JOBS[:1]),
    ]
    rows = []
    for kind, during, before in schedules:
        arms = {}
        for name in ARMS:
            tracked = name == "linked"
            result = run_case(tracked, kind, during, before)
            expected_old = list(during) if kind == "delay" and not tracked else []
            require(
                result["stale_at_submission"] == expected_old,
                "unexpected obsolete submission",
            )
            require(
                result["replacement_versions"]
                == (3 if kind == "delay" or (kind == "revision" and tracked) else 0),
                "unexpected version count",
            )
            expected_blocked = list(during) if tracked and kind != "heartbeat" else []
            require(
                result["blocked_before_checkpoint"] == expected_blocked,
                "incorrect early hold",
            )
            arms[name] = result
        rows.append(
            dict(
                change=kind,
                submitted_before_change=before,
                attempted_before_check=during,
                **arms,
            )
        )

    def total(key, field):
        return sum(len(row[key][field]) for row in rows[:8])

    require(
        (total("manual", "stale_at_submission"), total("linked", "stale_at_submission"))
        == (12, 0),
        "incomplete subset coverage",
    )
    return dict(
        synthetic=True,
        model=False,
        external_delivery=False,
        schedules=len(rows),
        worlds=2 * len(rows),
        controlled_date_changes=dict(
            subsets=8,
            attempts=12,
            stale_submissions={key: total(key, "stale_at_submission") for key in ARMS},
            corrections={key: total(key, "owners_with_correction") for key in ARMS},
            replacement_versions={
                key: sum(row[key]["replacement_versions"] for row in rows[:8])
                for key in ARMS
            },
        ),
        resolved_outputs=sum(row[k]["current_outputs"] for row in rows for k in ARMS),
        unrelated_outputs=sum(
            row[k]["independent_outputs"] for row in rows for k in ARMS
        ),
        rows=rows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run()
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True, indent=2)
        stream.write("\n")
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, sort_keys=True))
