"""One synthetic order. Compare per-revision and per-use checks over all eight changes."""

import argparse
from itertools import combinations
import json
from pathlib import Path
import tempfile

from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from qa_backend import require
from qa_commitments import DELAYED, JOBS, ORIGINAL, RULE, provision, staged_order
from qa_coordination import loopback

DATE = RULE["view"]
INITIAL = {DATE: ORIGINAL, "packaging": "cartons", "destination": "North"}
UPDATED = {DATE: DELAYED, "packaging": "crates", "destination": "South"}
USES = {
    "sales": [DATE],
    "warehouse": [DATE, "packaging"],
    "freight": [DATE, "destination"],
}


def counters(order, role):
    # A single source mutation, independent counters, per-purpose projections.
    return {name: 1 + int(order[name] != INITIAL[name]) for name in USES[role]}


def compare(app, client, parent, targets, qa, sink, per_use, changed):
    # Independently vary the content of the *actual outgoing materials*.
    source = dict(INITIAL)

    def render(role, day):
        if role == "freight":
            return f"Book transport for {day} to {source['destination']}"
        if role == "warehouse":
            return f"Prepare {source['packaging']} for {day}"
        return f"Dispatch on {day}"

    initial = {r: render(r, ORIGINAL) for r in JOBS}
    staged = staged_order(
        app,
        client,
        parent,
        targets,
        qa,
        sink,
        True,
        counters={r: counters(source, r) for r in JOBS} if per_use else None,
        render=render,
    )
    who = (*JOBS, "planner", "lead", "quality")

    def views():
        return {p: client.call(p, "briefing") for p in who}

    before = views()
    # Always change an internal note, outside all three decisions.
    source.update({k: UPDATED[k] for k in changed}, note="internal update")
    day = source[DATE]
    affected = [r for r in JOBS if initial[r] != render(r, day)]
    rows = {}
    for r, scope in staged.scopes.items():
        rows[scope] = dict(sequence=2, data={"date": day}, valid_until=staged.until)
        if per_use:
            rows[scope]["dependencies"] = counters(source, r)
    app.erp.apply_change("plant", RULE["resource"], DATE, 2, snapshots=rows)
    after = views()
    disturbed = [p for p in who if before[p] != after[p]]
    rechecks = []
    held = []
    for r in JOBS:
        actions = client.actions(r)
        require(actions in ([], ["recheck"]), "unexpected recipient action")
        if actions:
            rechecks.append(r)
        if not client.call(r, "basis.get", doc=targets[r])["basis"]:
            held.append(r)
    desired = affected if per_use else list(JOBS)
    require(rechecks == held == desired, "incorrect scope of released work")
    require(
        disturbed == desired + (["planner", "lead"] if desired else []),
        "wrong briefing",
    )
    audits = [
        json.loads(row[0])["decision"]
        for row in app.db.execute(
            "SELECT sources FROM tool_audit WHERE actor='@hestia' AND op='erp.revalidate'"
        )
    ]
    retained = [r for r in JOBS if staged.initial[r]["decision"] in audits]
    require(len(audits) == len(retained) == 3 - len(held), "incorrect audit")
    require(not list(sink.root.iterdir()), "check attempted a delivery")
    require(
        app.one("SELECT count(*) FROM attestations")[0] == 3, "check issued a release"
    )
    for r in JOBS:
        staged.deliver(r, staged.initial[r], day, blocked=r in held)
    accepted = [r for r in JOBS if sink.lookup(staged.initial[r]["approval"]["i"])]
    require(
        accepted == retained and not set(affected).intersection(accepted),
        "old material sent",
    )
    event = staged.promise(day, staged.event) if day != ORIGINAL else staged.event
    for r in held:
        replacement = staged.sign(r, event, day, staged.initial[r])
        staged.deliver(r, replacement, day)
    receipt = client.call("quality", "deliver", **staged.control)
    require(receipt["receipt"] == sink.lookup(staged.control["i"]), "unrelated output")
    require(
        len(list(sink.root.iterdir())) == 4
        and not any(client.actions(r) for r in JOBS),
        "unsettled",
    )
    return dict(
        material_changed=affected,
        recheck=rechecks,
        auto_verified=retained,
        changed_briefings=disturbed,
        original_delivered=accepted,
        replacement_versions=len(held),
        current_deliveries=3,
    )


def run_case(per_use, changed):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        app = Office(root / "work", engine=Offline(), workers=0)
        try:
            client, parent, docs, qa = provision(
                app, True, dependencies=USES if per_use else None
            )
            sink = LocalFixtureSink(root / "sink")
            with loopback(app, client, sink):
                return compare(app, client, parent, docs, qa, sink, per_use, changed)
        finally:
            app.stop()


def run():
    rows = [
        dict(
            changed=["note", *fields],
            strict=run_case(False, fields),
            per_use=run_case(True, fields),
        )
        for count in range(4)
        for fields in combinations(INITIAL, count)
    ]

    def totals(arm):
        cases = [r[arm] for r in rows]
        return dict(
            current_outputs=sum(r["current_deliveries"] for r in cases),
            rechecks=sum(len(r["recheck"]) for r in cases),
            unnecessary_rechecks=sum(
                len(set(r["recheck"]) - set(r["material_changed"])) for r in cases
            ),
            obsolete_delivered=sum(
                len(set(r["original_delivered"]) & set(r["material_changed"]))
                for r in cases
            ),
            retained=sum(len(r["auto_verified"]) for r in cases),
        )

    return dict(
        synthetic=True,
        model=False,
        external_delivery=False,
        subsets=len(rows),
        worlds=len(rows) * 2,
        strict=totals("strict"),
        per_use=totals("per_use"),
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
