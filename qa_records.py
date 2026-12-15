"""Compare per-version and per-field consent at the same two submission boundaries.

Synthetic records, authenticated loopback and local files only. The desired
answers come from the actual rendered documents, not the server's receipts.
"""

import argparse
import base64
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import tempfile
import time

from central import encode
from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from qa_backend import require
from qa_coordination import Client, loopback


OLD = dict(date="2032-04-10", packing="cartons", destination="North", note="internal")
NEW = dict(
    date="2032-04-16", packing="crates", destination="South", note="internal update"
)
TOPICS = {
    "sales": ("date",),
    "warehouse": ("date", "packing"),
    "freight": ("date", "destination"),
}


def render(role, facts):
    text = f"Dispatch on {facts['date']}"
    if role == "warehouse":
        text += f" in {facts['packing']}"
    elif role == "freight":
        text += f" to {facts['destination']}"
    return text


def provision(a, uses=TOPICS):
    owners = ["lead", *uses]
    client = Client(
        a.seed(
            ["planner", *owners],
            {"source": ["planner"], "target": owners},
            [
                ("issue", "source", ["planner"]),
                ("review", "target", ["lead"]),
                *((r, "target", ["lead", r]) for r in uses),
            ],
        )
    )
    source = a.create("planner", "source", "Internal order", "order")["doc"]
    targets = {}
    for role, topics in uses.items():
        doc = targets[role] = a.create(role, "target", role, "target")["doc"]
        for right in ("read", "publish", "history", "discover"):
            a.rule(role, doc, "p:lead", right, True, None, right)
        slots = [
            dict(
                source=source,
                slot=k,
                topic=k,
                team="issue",
                record=dict(id="SO-7", watch=[k], ignore=sorted(set(OLD) - {k})),
            )
            for k in topics
        ]
        a.configure_release(
            "local-operator",
            doc,
            role,
            "review",
            role,
            slots,
            dict(source="plant", target="office"),
            role,
        )
    return client, source, targets


def compare(a, client, source, targets, sink, changed, sent, scoped):
    call = client.call
    until = time.time() + 300
    decisions = {}
    versions = {}

    def release(fields, parent=None):
        current = client.issue(
            "planner",
            source,
            encode(dict(id="SO-7", format="prytaneia.record.v1", fields=fields)),
            parent=parent,
        )
        return current

    def authorize(current, fields, slots):
        events = {
            name: call(
                "planner",
                "field.set",
                doc=source,
                version=current,
                topic=name,
                value=fields[name],
                expected=0,
            )["event"]
            for name in sorted({k for _, k in slots})
        }
        for role, name in slots:
            args = dict(doc=targets[role], slot=name)
            revision = call("planner", "basis.inspect", **args)
            require(
                revision["event"] == events[name] and revision["anchor"],
                "missing typed check",
            )
            approved = call(
                "planner",
                "basis.decide",
                **args,
                source=source,
                version=current,
                event=events[name],
                active=True,
                expires=until,
                expected=decisions.get((role, name), 0),
                anchor=revision["anchor"] if scoped else None,
            )
            decisions[role, name] = approved["decision"]

    def prepare(role, fields):
        doc = targets[role]
        view = call(role, "basis.get", doc=doc)
        require(
            view["basis"] and source not in encode(view),
            "unavailable or excessive view",
        )
        facts = {row["slot"]: row["value"] for row in view["inputs"]}
        require(set(facts) == set(TOPICS[role]), "wrong data scope")
        text = render(role, facts)
        require(text == render(role, fields), "wrong values")
        v = versions[role] = client.issue(
            role, doc, text, parent=versions.get(role), basis=view["basis"]
        )
        proposal = call(
            role,
            "propose",
            doc=doc,
            v=v,
            dest="fixture:inbox",
            purpose=role,
            body=text,
            expiry=until,
        )
        args = dict(i=proposal["proposal"], digest=proposal["digest"])
        call(role, "approve", **args)
        return args

    def deliver(role, args, fields, blocked=False):
        reply = call(role, "deliver", 409 if blocked else 200, **args)
        path = sink.root / args["i"]
        if blocked:
            require(not path.exists(), "stale packet escaped")
            return
        raw = path.read_bytes()
        body = json.loads(raw)
        require(
            reply["receipt"] == sha256(raw).hexdigest()
            and body["version"] == versions[role]
            and body["actor"] == role
            and body["doc"] == targets[role]
            and body["body"] == render(role, fields)
            and base64.b64decode(body["attachment"], validate=True)
            == render(role, fields).encode(),
            "wrong material delivered",
        )

    slots = [(role, k) for role in TOPICS for k in TOPICS[role]]
    initial = release(OLD)
    authorize(initial, OLD, slots)
    jobs = {r: prepare(r, OLD) for r in TOPICS}
    if sent:
        for role in TOPICS:
            deliver(role, jobs[role], OLD)
    before = {r: call(r, "briefing") for r in TOPICS}
    order = OLD | {"note": NEW["note"]} | {k: NEW[k] for k in changed}
    current = release(order, initial)
    affected = [r for r in TOPICS if render(r, OLD) != render(r, order)]
    held, quiet = [], []
    action = "correct_delivery" if sent else "recheck"
    slots_to_renew = []
    for role, topics in TOPICS.items():
        doc = targets[role]
        after = call(role, "briefing")
        if before[role] == after:
            quiet.append(role)
        view = call(role, "basis.get", doc=doc)
        items = call(role, "handover")["items"]
        if not view["basis"]:
            held.append(role)
            require(
                len(items) == 1 and items[0]["action"] == action, "wrong next action"
            )
            wanted = sorted(k for k in topics if k in changed or not scoped)
            require(items[0]["affected"] == wanted, "wrong cause")
            slots_to_renew.extend((role, k) for k in wanted)
        for k in topics:
            status = call("planner", "basis.inspect", doc=doc, slot=k)
            require(status["expected"] == decisions[role, k], "changed decision")
            require(
                status["state"]
                == ("waiting" if (role, k) in slots_to_renew else "retained"),
                "wrong check result",
            )
    require(held == (affected if scoped else list(TOPICS)), "incorrect intervention")
    require(quiet == [r for r in TOPICS if r not in held], "incorrect attention scope")
    require(
        a.one("SELECT COUNT(*) FROM attestations")[0] == len(slots),
        "machine issued a release",
    )
    require(len(list(sink.root.iterdir())) == (3 if sent else 0), "unexpected effect")
    if not sent:
        for role in TOPICS:
            deliver(role, jobs[role], order, blocked=role in held)
    authorize(current, order, slots_to_renew)
    for role in held:
        delivery = prepare(role, order)
        if sent:
            require(client.actions(role) == ["correct_delivery"], "silent correction")
        deliver(role, delivery, order)
    require(not any(client.actions(r) for r in TOPICS), "unsettled")
    count = len(list(sink.root.iterdir()))
    require(count == 3 + (len(held) if sent else 0), "reissue or missing receipt")
    return dict(
        changed=list(changed),
        affected=affected,
        action=action,
        consent="fields" if scoped else "version",
        held=held,
        quiet=quiet,
        reapproved_fields=len(slots_to_renew),
        verified_packets=count,
    )


def run():
    rows = []
    for n in range(4):
        for changed in combinations(("date", "packing", "destination"), n):
            for sent in (False, True):
                for scoped in (False, True):
                    with tempfile.TemporaryDirectory() as root:
                        app = Office(Path(root) / "office", engine=Offline(), workers=0)
                        try:
                            client, source, targets = provision(app)
                            sink = LocalFixtureSink(Path(root) / "inbox")
                            with loopback(app, client, sink):
                                rows.append(
                                    compare(
                                        app,
                                        client,
                                        source,
                                        targets,
                                        sink,
                                        changed,
                                        sent,
                                        scoped,
                                    )
                                )
                        finally:
                            app.stop()
    summaries = []
    for action in ("recheck", "correct_delivery"):
        for consent in ("version", "fields"):
            group = [
                r for r in rows if (r["action"], r["consent"]) == (action, consent)
            ]
            summaries.append(
                dict(
                    action=action,
                    consent=consent,
                    materials=3 * len(group),
                    affected=sum(len(r["affected"]) for r in group),
                    held=sum(len(r["held"]) for r in group),
                    missed=sum(len(set(r["affected"]) - set(r["held"])) for r in group),
                    unchanged_briefings=sum(len(r["quiet"]) for r in group),
                    reapproved_fields=sum(r["reapproved_fields"] for r in group),
                    verified_packets=sum(r["verified_packets"] for r in group),
                )
            )
    return dict(fixture_only=True, model="off", rows=rows, summaries=summaries)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = run()
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, sort_keys=True, indent=2)
        stream.write("\n")
    print(json.dumps(report["summaries"]))
