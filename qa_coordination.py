"""Three synthetic organizations, one model-off backend and a local file sink."""

import argparse
import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from office_authority import Office, Offline
from office_web import Server
from qa_backend import ENTRY, require, server

# Target project, target entity, purpose, and the independent source records.
# The service never dispatches on these business names.
PROFILES = {
    "trade": (
        "export",
        "seller",
        "quote",
        [
            ("quality", "plant", "maker", "scope", "Model A", None),
            ("planner", "planning", "maker", "available", "2032-04-14", "stock"),
            ("buyer", "procurement", "seller", "lead-time", "12 days", None),
        ],
    ),
    "design": (
        "delivery",
        "studio",
        "drawing",
        [
            ("surveyor", "survey", "studio", "grid", "revision 8", None),
            ("engineer", "structure", "studio", "load", "approved span", None),
        ],
    ),
    "consulting": (
        "account",
        "consultancy",
        "report",
        [
            ("researcher", "account", "consultancy", "sample", "panel 17", None),
        ],
    ),
}


@contextmanager
def loopback(app, client, sink):
    with Server(0, app, sink) as server:
        client.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(3)
            require(not thread.is_alive(), "loopback shutdown")


class Client:
    def __init__(self, tokens):
        self.tokens = tokens
        self.calls = []
        self.port = None

    def call(self, who, op, status=200, **args):
        if op in {
            "create",
            "grant",
            "draft",
            "review",
            "publish",
            "approve",
            "field.set",
            "propose",
            "basis.decide",
            "release.open",
        }:
            args.setdefault("nonce", "cmd-" + str(len(self.calls)))
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        started = time.monotonic_ns()
        try:
            conn.connect()
            connect_ns = time.monotonic_ns() - started
            conn.request(
                "POST",
                "/api/" + op,
                json.dumps(args),
                {
                    "Authorization": "Bearer " + self.tokens[who],
                    "Content-Type": "application/json",
                },
            )
            reply = conn.getresponse()
            data = json.loads(reply.read())
            self.calls.append(
                dict(
                    operation=op,
                    status=reply.status,
                    connect_ns=connect_ns,
                    ns=time.monotonic_ns() - started,
                )
            )
            require(
                reply.status == status, f"{op} expected {status}, got {reply.status}"
            )
            return data
        finally:
            conn.close()

    def issue(self, who, doc, text, *, basis=None, parent=None):
        draft = self.call(
            who,
            "draft",
            doc=doc,
            parent=parent,
            source="synthetic",
            body=base64.b64encode(text.encode()).decode(),
        )["draft"]
        review = {"doc": doc, "draft": draft}
        reviewer = who
        if basis:
            reviewer = "lead"
            branches = self.call(reviewer, "release.branches", doc=doc, head=parent)
            require(
                branches["items"]
                == [dict(draft=draft, mine=False, state="unreviewed")],
                "reviewer saw wrong branch",
            )
            self.call(reviewer, "review", 409, **review)
            review["basis"] = basis
        self.call(reviewer, "review", **review)
        return self.call(reviewer, "publish", doc=doc, v=draft, expected=parent)[
            "version"
        ]

    def attest(self, who, doc):
        def item():
            return next(
                x for x in self.call(who, "handover")["items"] if x["doc"] == doc
            )

        entry = item()
        if entry["action"] == "sync_source":
            source = entry["connector"]
            cursor = self.call(who, "sync.status", source=source)["cursor"]
            synced = self.call(who, "sync", source=source, cursor=cursor)
            entry = item()
            require(
                synced["cursor"] == entry["anchor"]["revision"], "connector revision"
            )
        require(entry["action"] == "decide", "expected source attestation")
        src = self.call(who, "field.get", doc=entry["source"], topic=entry["topic"])
        require(
            src["state"] == "confirmed" and src["event"] == entry["event"],
            "wrong field",
        )
        payload = {
            k: entry[k]
            for k in ("doc", "slot", "source", "version", "event", "expected", "anchor")
        }
        self.call(
            who, "basis.decide", active=True, expires=time.time() + 3600, **payload
        )

    def prepare(self, doc, purpose, head=None):
        view = self.call("editor", "basis.get", doc=doc)
        require(view["basis"] and view["purpose"] == purpose, "unapproved evidence")
        selected = {
            item["slot"]: (
                dict(value=item["value"], unit=item["unit"])
                if "unit" in item
                else item["value"]
            )
            for item in view["inputs"]
        }
        text = json.dumps(selected, sort_keys=True)
        basis = self.call("lead", "basis.get", doc=doc)["basis"]
        require(view["basis"] == basis, "approval mismatch")
        version = self.issue("editor", doc, text, basis=basis, parent=head)
        result = self.call(
            "lead",
            "propose",
            doc=doc,
            v=version,
            dest="fixture:inbox",
            purpose=purpose,
            body="synthetic delivery",
            expiry=time.time() + 600,
        )
        approval = dict(i=result["proposal"], digest=result["digest"])
        self.call("lead", "approve", **approval)
        return version, approval, selected

    def actions(self, who):
        return [v["action"] for v in self.call(who, "handover")["items"]]


def exercise(name, root):
    project, entity, purpose, sources = PROFILES[name]
    data = root / "data"
    sink = data / "fixture-sink"
    people = ["lead", "editor", "uninvolved"] + [row[0] for row in sources]
    projects = {project: people[:3]}
    entities = {project: entity}
    teams = [
        ("approval", project, ["lead"]),
        ("caseworkers", project, ["lead", "editor"]),
    ]
    for who, team, owner, _, _, _ in sources:
        projects.setdefault(team, []).append(who)
        entities[team] = owner
        teams.append(("origin-" + who, team, [who]))
    app = Office(data, engine=Offline(), workers=0)
    try:
        client = Client(app.seed(people, projects, teams))
        for _, team, _, _, _, connector in sources:
            if connector:
                app.fixture_source(connector, team, 1, "restricted synthetic inventory")
    finally:
        app.stop()

    call = client.call
    exits = []
    inputs = []
    rows = {}
    with server(data, exits) as client.port:
        require(call("lead", "health")["backend"] == "off", "model must stay off")
        target = call("lead", "create", project=project, title="deliverable")["doc"]
        for action in ("read", "edit"):
            call(
                "lead",
                "grant",
                doc=target,
                whom="p:editor",
                action=action,
                active=True,
                expires=None,
            )
        for who, team, _, slot, value, link in sources:
            doc = call(who, "create", project=team, title="confidential " + slot)["doc"]
            version = client.issue(who, doc, "private input " + slot)
            field = call(
                who,
                "field.set",
                doc=doc,
                topic=slot,
                version=version,
                value=value,
                expected=0,
            )
            rows[who] = dict(
                doc=doc, topic=slot, version=version, expected=field["event"]
            )
            rule = dict(slot=slot, source=doc, team="origin-" + who, topic=slot)
            if link:
                rule["connector"] = link
            inputs.append(rule)
    config = root / "plan.json"
    config.write_text(
        json.dumps(
            dict(
                doc=target,
                purpose=purpose,
                inputs=inputs,
                reviewers="approval",
                recipients="caseworkers",
                entities=entities,
                nonce="plan-01",
                reusable=True,
            )
        )
    )
    observed = subprocess.run(
        [*ENTRY, "configure-release", "--data", str(data), "--plan", str(config)],
        check=True,
        timeout=10,
        capture_output=True,
    )
    require(
        json.loads(observed.stdout) == {"doc": target, "inputs": len(inputs)},
        "operator install",
    )

    def check_packet(approval, result, expected):
        body = (sink / approval["i"]).read_bytes()
        require(
            hashlib.sha256(body).hexdigest() == result["receipt"], "receipt mismatch"
        )
        packet = json.loads(body)
        require(packet["approved"] == approval["digest"], "approval mismatch")
        attachment = json.loads(base64.b64decode(packet["attachment"], validate=True))
        require(attachment == expected, "wrong delivered fields")

    with server(data, exits, fixture_sink=True) as client.port:
        require(client.actions("editor") == ["await_inputs"], "initial handover")
        for row in inputs:
            call("editor", "read", 404, doc=row["source"])
        for who, *_ in sources:
            client.attest(who, target)
        require(client.actions("uninvolved") == [], "unrelated notification")
        require(client.actions("lead") == ["prepare"], "missing preparation item")
        v1, old, selected = client.prepare(target, purpose)
        require(selected == {s[3]: s[4] for s in sources}, "unrelated fields")
        changed = next((s for s in sources if s[5]), sources[0])
        issuer, team, _, slot, _, connector = changed
        if not connector:
            event = call(
                issuer, "field.set", value="updated commitment", **rows[issuer]
            )
            rows[issuer]["expected"] = event["event"]
    if connector:
        app = Office(data, engine=Offline(), workers=0)
        try:
            app.fixture_source(connector, team, 2, "new restricted inventory")
        finally:
            app.stop()

    with server(data, exits, fixture_sink=True) as client.port:
        require(client.actions("lead") == ["recheck"], "stale publication not flagged")
        call("lead", "deliver", 409, **old)
        stale_packets = len(list(sink.iterdir()))
        require(stale_packets == 0, "stale effect escaped")
        if connector:
            event = call(
                issuer, "field.set", value="updated commitment", **rows[issuer]
            )
            rows[issuer]["expected"] = event["event"]
        client.attest(issuer, target)
        require(client.actions("lead") == ["recheck"], "renewal revived an approval")
        v2, first, selected = client.prepare(target, purpose, v1)
        require(selected[slot] == "updated commitment", "old field reused")
        receipt = call("lead", "deliver", **first)
        require(
            receipt == call("lead", "deliver", **first), "repeat created another effect"
        )
        check_packet(first, receipt, selected)
        first_packets = len(list(sink.iterdir()))
        require(first_packets == 1, "duplicate delivery")
        call(issuer, "field.set", value="corrected commitment", **rows[issuer])
        require(
            client.actions("editor") == ["correct_delivery"], "correction not visible"
        )
    with server(data, exits, fixture_sink=True) as client.port:
        require(
            client.actions("lead") == ["correct_delivery"], "correction lost on restart"
        )
        client.attest(issuer, target)
        _, second, selected = client.prepare(target, purpose, v2)
        require(selected[slot] == "corrected commitment", "incorrect correction")
        require(
            client.actions("editor") == ["correct_delivery"], "internal-only correction"
        )
        check_packet(second, call("lead", "deliver", **second), selected)
        require(
            client.actions("lead")
            == client.actions("editor")
            == client.actions("uninvolved")
            == [],
            "stale or unrelated handover",
        )
        total_packets = len(list(sink.iterdir()))
        require(total_packets == 2, "expected two confirmed local packets")
        new_case = call("lead", "release.open", template=target, title="follow-up")[
            "doc"
        ]
        cold = call("lead", "basis.get", doc=new_case)
        require(
            cold["basis"] is None
            and cold["head"] is None
            and len(cold["inputs"]) == len(inputs)
            and all(
                x["state"] == "waiting" and "value" not in x for x in cold["inputs"]
            ),
            "template copied access or releases",
        )
        call("editor", "basis.get", 404, doc=new_case)
        for who, *_ in sources:
            client.attest(who, new_case)
        fresh = call("lead", "basis.get", doc=new_case)
        require(
            fresh["basis"]
            and fresh["basis"] != call("lead", "basis.get", doc=target)["basis"],
            "wrong case basis",
        )
    return dict(
        profile=name,
        entities=len(set(entities.values())),
        projects=len(projects),
        fields=len(inputs),
        connector=bool(connector),
        service_exits=exits,
        stale_packets=stale_packets,
        first_packets=first_packets,
        correction_packets=total_packets - first_packets,
        new_case_waiting=len(cold["inputs"]),
        new_case_released=sum(1 for x in fresh["inputs"] if x["state"] == "released"),
        requests=client.calls,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    rows = []
    for profile in PROFILES:
        with tempfile.TemporaryDirectory() as tmp:
            rows.append(exercise(profile, Path(tmp)))
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(rows, output, sort_keys=True, indent=2)
    for row in rows:
        print(
            row["profile"], len(row["requests"]), "HTTP responses", row["service_exits"]
        )


if __name__ == "__main__":
    main()
