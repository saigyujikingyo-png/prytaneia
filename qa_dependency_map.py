"""Ten synthetic participants exercising live job links on the stock Office CLI."""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
from itertools import count
import json
from pathlib import Path
import tempfile
import threading
import time

from central import encode
from office_authority import Office, Offline
from qa_backend import require, server
from qa_coordination import Client


PEOPLE = [
    "buyer",
    "warehouse",
    "quality",
    "planner",
    "sales",
    "finance",
    "export",
    "lead",
    "relief",
    "visitor",
]
PROJECTS = {
    "factory": ["quality", "warehouse", "lead"],
    "planning": ["planner", "lead"],
    "sourcing": ["buyer"],
    "commercial": ["sales", "lead", "relief", "finance", "export", "visitor"],
}
TEAMS = [
    ("inspect", "factory", ["quality", "lead"]),
    ("stores", "factory", ["warehouse"]),
    ("procure", "sourcing", ["buyer"]),
    ("planners", "planning", ["planner", "lead"]),
    ("salesdesk", "commercial", ["sales", "lead", "relief"]),
    ("approvers", "commercial", ["lead", "relief"]),
    ("shipping", "commercial", ["export"]),
    ("accounts", "commercial", ["finance"]),
]
DOCS = {
    "certificate": ("quality", "factory"),
    "availability": ("warehouse", "factory"),
    "plan": ("planner", "planning"),
    "order": ("buyer", "sourcing"),
    "quote": ("sales", "commercial"),
    "invoice": ("finance", "commercial"),
    "cartons": ("export", "commercial"),
}
# The policy is installed before the first publication. Each document
# receives only its own field; no consumer receives the purchase record.
POLICIES = {
    "quote": ("date", "dispatch"),
    "invoice": ("terms",),
    "cartons": ("pack",),
}
FIELDS = {"date": "2032-04-10", "pack": "crate", "terms": "30 days", "memo": "internal"}


def purchase(doc, topic):
    return dict(
        slot=topic,
        source=doc,
        topic=topic,
        team="procure",
        record=dict(id="po-7", watch=[topic], ignore=sorted(set(FIELDS) - {topic})),
    )


def provision(root):
    """Local operator sets up the new sandbox. All business actions use HTTP."""
    app = Office(root, Offline(), workers=0)
    try:
        tokens = app.seed(PEOPLE, PROJECTS, TEAMS)
        docs = {
            name: app.create(actor, project, name, "create-" + name)["doc"]
            for name, (actor, project) in DOCS.items()
        }
        for name, who in (
            ("certificate", "lead"),
            ("plan", "lead"),
            ("quote", "lead"),
            ("quote", "relief"),
        ):
            owner = DOCS[name][0]
            for right in ("discover", "read", "history", "publish"):
                app.rule(
                    owner,
                    docs[name],
                    "p:" + who,
                    right,
                    True,
                    None,
                    "grant-" + name + "-" + who + "-" + right,
                )

        def register(job, reviewers, recipients, inputs):
            projects = {DOCS[job][1]} | {
                proj
                for n, (_, proj) in DOCS.items()
                if any(i["source"] == docs[n] for i in inputs)
            }
            app.configure_release(
                "local-operator",
                docs[job],
                job,
                reviewers,
                recipients,
                inputs,
                {p: "trader" if p == "commercial" else "works" for p in projects},
                "register-" + job,
            )

        register(
            "plan",
            "planners",
            "planners",
            [
                dict(
                    source=docs["certificate"],
                    slot="certified",
                    topic="certificate",
                    team="inspect",
                ),
                dict(
                    source=docs["availability"],
                    slot="stock",
                    topic="count",
                    team="stores",
                ),
            ],
        )
        register(
            "quote",
            "approvers",
            "salesdesk",
            [
                dict(
                    source=docs["plan"],
                    slot="dispatch",
                    topic="dispatch",
                    team="planners",
                    upstream=True,
                ),
                purchase(docs["order"], "date"),
            ],
        )
        register("cartons", "shipping", "shipping", [purchase(docs["order"], "pack")])
        register("invoice", "accounts", "accounts", [purchase(docs["order"], "terms")])
        return Factory(tokens, docs)
    finally:
        app.stop()


def record(fields):
    return encode({"format": "prytaneia.record.v1", "id": "po-7", "fields": fields})


def persons(contacts):
    return sorted(c["person"] for c in contacts)


class Factory(Client):
    def __init__(self, tokens, docs):
        super().__init__(tokens)
        self.docs = docs
        self.label = {v: k for k, v in docs.items()}
        self.versions = {}
        self.seq = count()
        self.deadline = time.time() + 3600

    def nonce(self):
        return "step-" + str(next(self.seq))

    def draft(self, job, body):
        who = DOCS[job][0]
        return self.call(
            who,
            "draft",
            doc=self.docs[job],
            source="manual",
            parent=self.versions.get(job),
            body=base64.b64encode(body.encode()).decode(),
        )["draft"]

    def publish(self, job, v, *, who=None, pin=None):
        result = self.call(
            who or DOCS[job][0],
            "publish",
            doc=self.docs[job],
            v=v,
            expected=self.versions.get(job),
            **({"impact": pin} if pin else {}),
        )
        self.versions[job] = result["version"]

    def issue(self, job, body):
        who = DOCS[job][0]
        doc = self.docs[job]
        v = self.draft(job, body)
        approval = {}
        if job in {"plan", "cartons", "invoice"}:
            approval["basis"] = self.call(who, "basis.get", doc=doc)["basis"]
            require(approval["basis"], "release incomplete")
        self.call(who, "review", doc=doc, draft=v, **approval)
        self.publish(job, v)

    def field(self, job, topic, text):
        self.call(
            DOCS[job][0],
            "field.set",
            doc=self.docs[job],
            topic=topic,
            value=text,
            version=self.versions[job],
            expected=0,
        )

    def release(self, who, job, slot, *, scoped=True, onward=False):
        key = dict(doc=self.docs[job], slot=slot)
        item = self.call(who, "basis.inspect", **key)
        extra = {}
        if scoped and item["anchor"]:
            extra["anchor"] = item["anchor"]
        if onward:
            extra["onward"] = self.call(
                who, "basis.scope", **key, target=self.docs["quote"], output="dispatch"
            )
        self.call(
            who,
            "basis.decide",
            **key,
            active=True,
            expected=item["expected"],
            source=item["source"],
            event=item["event"],
            version=item["version"],
            expires=self.deadline - (300 if job == "quote" else 0),
            **extra,
        )

    def contact(self, who, role, job, slot=None):
        data = dict(
            doc=self.docs[job], role=role, slot=slot, expires=self.deadline - 400
        )
        offer = self.call(who, "contact.preview", **data)
        require(offer["person"] == who, "mistaken principal")
        return self.call(
            who, "contact.offer", **data, pin=offer["pin"], nonce=self.nonce()
        )["offer"]

    def start(self, *, scoped=True):
        self.issue("certificate", "inspection bytes")
        self.issue("availability", "warehouse bytes")
        self.issue("order", record(FIELDS))
        self.field("certificate", "certificate", "inspection passed")
        self.field("availability", "count", "43")
        for topic in ("date", "pack", "terms"):
            self.field("order", topic, FIELDS[topic])
        self.release("quality", "plan", "certified", onward=True)
        self.release("warehouse", "plan", "stock", onward=True)
        self.issue("plan", "capacity reservation in a private plan")
        self.field("plan", "dispatch", "2032-04-11")
        self.release("planner", "quote", "dispatch")
        for target, topics in POLICIES.items():
            self.release("buyer", target, topics[0], scoped=scoped)
        self.issue("cartons", "packing instructions")
        self.issue("invoice", "payment instructions")

    def submit_quote(self):
        doc = self.docs["quote"]
        self.contact("relief", "reviewer", "quote")
        item = self.call(
            "sales",
            "space.put",
            title="personal draft",
            ttl=600,
            body=base64.b64encode(b"submitted quote").decode(),
            nonce=self.nonce(),
        )["item"]
        v = self.call(
            "sales",
            "space.draft",
            item=item,
            doc=doc,
            parent=self.versions.get("quote"),
            nonce=self.nonce(),
        )["draft"]
        view = self.call("sales", "flow.get", doc=doc)
        candidates = persons(view["nodes"][0]["reviewers"])
        require(candidates == ["relief"], "only the volunteer is a candidate")
        reviewer = candidates[0]
        basis = self.call("sales", "basis.get", doc=doc)["basis"]
        invitation = self.call(
            "sales",
            "review.invite",
            doc=doc,
            draft=v,
            basis=basis,
            reviewer=reviewer,
            expires=self.deadline - 600,
            nonce=self.nonce(),
        )
        handoff = self.call(reviewer, "space.reviews", **invitation)
        self.call(
            reviewer,
            "review.respond",
            **invitation,
            revision=handoff["revision"],
            response="accept",
            nonce=self.nonce(),
        )
        self.call(reviewer, "space.get", 404, item=item)
        self.call(reviewer, "review", **invitation, doc=doc, draft=v, basis=basis)
        self.publish("quote", v, who=reviewer)

    def acknowledge(self, job):
        who = DOCS[job][0]
        data = self.call(
            who,
            "propose",
            doc=self.docs[job],
            v=self.versions[job],
            dest="fixture:inbox",
            purpose=job,
            body="synthetic delivery",
            expiry=time.time() + 600,
        )
        command = dict(i=data["proposal"], digest=data["digest"])
        self.call(who, "approve", **command)
        return command

    def trace(self, who, job):
        plan = self.call(who, "workday.get")
        selected = next(
            t
            for t in plan["briefing"]["items"]
            if t["doc"] == self.docs[job] and "slot" not in t
        )
        route = self.call(
            who, "workday.trace", revision=plan["revision"], ref=selected["ref"]
        )
        require(route["kind"] == "work", "wrong handoff")
        return selected["action"], route["flow"]


def simultaneous(c, expected_access):
    barrier = threading.Barrier(len(PEOPLE))

    def visit(who):
        reader = Client({who: c.tokens[who]})
        reader.port = c.port
        barrier.wait(6)
        data = reader.call(
            who, "flow.get", 200 if who in expected_access else 404, doc=c.docs["quote"]
        )
        return who, reader.calls, data

    with ThreadPoolExecutor(max_workers=10) as pool:
        records = list(pool.map(visit, PEOPLE))
    observed = {}
    for who, calls, view in records:
        c.calls.extend(calls)
        if who in expected_access:
            visible = sorted(c.label[node["doc"]] for node in view["nodes"])
            require(visible == expected_access[who], "unauthorized predecessor")
            observed[who] = visible
            for secret in (
                "inspection passed",
                "2032-04-10",
                "internal",
                "30 days",
                "capacity reservation",
                c.docs["order"],
                c.docs["availability"],
            ):
                require(secret not in encode(view), "undisclosed origin or content")
        else:
            require(view == {"error": "Resource unavailable"}, "existence disclosure")
    return observed


def receipt(c, who, command, root):
    status = c.call(who, "deliver", **command)
    packet = (root / "fixture-sink" / command["i"]).read_bytes()
    require(status["receipt"] == hashlib.sha256(packet).hexdigest(), "receipt mismatch")
    require(
        json.loads(packet)["approved"] == command["digest"], "wrong approved proposal"
    )
    return status["receipt"]


def observations(c):
    return {person: c.call(person, "briefing") for person in PEOPLE}


def changed(before, after):
    return sorted(x for x in PEOPLE if before[x] != after[x])


def update_record(c, fields, wanted):
    doc = c.docs["order"]
    v = c.draft("order", record(fields))
    c.call("buyer", "review", doc=doc, draft=v)
    before = observations(c)
    preview = c.call("buyer", "impact.preview", doc=doc, draft=v)
    predicted = {c.label[r["doc"]]: r["effect"] for r in preview["routes"]}
    require(predicted == wanted, "wrong field impact")
    c.publish("order", v, pin=preview["pin"])
    after = observations(c)
    statuses = {}
    for job in POLICIES:
        who = DOCS[job][0]
        avail = c.call(who, "basis.get", doc=c.docs[job])["basis"] is not None
        require(
            avail == (wanted[job] == "unchanged"), "release diverged from projection"
        )
        statuses[job] = "effective" if avail else "missing"
    return dict(preview=predicted, after=statuses, changed_desks=changed(before, after))


def run():
    result = dict(
        synthetic=True, model="off", external_transactions=0, employees=len(PEOPLE)
    )
    with tempfile.TemporaryDirectory() as d:
        data = Path(d) / "service"
        c = provision(data)
        exits = []
        call = c.call
        with server(data, exits, fixture_sink=True) as c.port:
            c.start()
            c.submit_quote()
            for who, role, target, slot in (
                ("quality", "source", "plan", "certified"),
                ("planner", "recipient", "plan", "certified"),
                ("planner", "source", "quote", "dispatch"),
                ("sales", "recipient", "quote", "dispatch"),
                ("buyer", "source", "quote", "date"),
                ("finance", "recipient", "invoice", "terms"),
            ):
                c.contact(who, role, target, slot)
            result["quote_visible_nodes"] = simultaneous(
                c,
                dict(
                    lead=["certificate", "plan", "quote"],
                    sales=["quote"],
                    relief=["quote"],
                ),
            )
            quote = c.acknowledge("quote")
            invoice = c.acknowledge("invoice")
            cartons = c.acknowledge("cartons")
            prior = receipt(c, "sales", quote, data)
            before = call("sales", "flow.get", doc=c.docs["quote"])
            require(
                {e["slot"]: persons(e["contacts"]) for e in before["edges"]}
                == {"dispatch": ["planner"], "date": ["buyer"]},
                "wrong volunteer",
            )
            require(
                c.docs["certificate"] not in encode(before), "unreleased inspection"
            )
            for user in ("sales", "finance", "lead"):
                view = call(user, "briefing")
                call(
                    user,
                    "briefing.mark",
                    revision=view["revision"],
                    return_at=c.deadline,
                    nonce=c.nonce(),
                )

        with server(data, exits, fixture_sink=True) as c.port:
            require(
                call("sales", "flow.get", doc=c.docs["quote"]) == before,
                "changed after restart",
            )
            fields = dict(FIELDS, memo="another print")
            healthy = {k: "unchanged" for k in POLICIES}
            result["memo"] = update_record(c, fields, healthy)
            # The source publisher sees their own work, not a consumer reminder.
            require(
                result["memo"]["changed_desks"] == ["buyer"],
                "unrelated document revision reached a desk",
            )
            fields["terms"] = "45 days"
            result["terms"] = update_record(c, fields, dict(healthy, invoice="changed"))
            require(
                result["terms"]["changed_desks"] == ["buyer", "finance"],
                "unexpected desk recheck",
            )
            call("finance", "deliver", 409, **invoice)
            require(
                not (data / "fixture-sink" / invoice["i"]).exists(),
                "stale invoice delivered",
            )
            receipt(c, "export", cartons, data)
            require(c.trace("finance", "invoice")[0] == "recheck", "no payment recheck")
            require(
                call("sales", "flow.get", doc=c.docs["quote"]) == before,
                "payment terms reached quote",
            )

            doc = c.docs["certificate"]
            v = c.draft("certificate", "revised quality certificate")
            call("quality", "review", doc=doc, draft=v)
            first = call("quality", "impact.preview", doc=doc, draft=v)
            require(
                first["summary"]["current_jobs"] == 1
                and c.docs["quote"] not in encode(first),
                "destination exposed to first steward",
            )
            span = call("lead", "impact.preview", doc=doc, draft=v)
            require(
                [r["effect"] for r in span["routes"]] == ["version_bound", "upstream"],
                "incomplete cascade",
            )
            route = {c.label[r["doc"]]: persons(r["contacts"]) for r in span["routes"]}
            require(
                route == {"plan": ["planner"], "quote": ["sales"]}, "contact misrouting"
            )
            prev = observations(c)
            c.publish("certificate", v, who="lead", pin=span["pin"])
            final = observations(c)
            action, view = c.trace("sales", "quote")
            require(
                action == "correct_delivery"
                and c.trace("planner", "plan")[0] == "recheck",
                "wrong post-publication task",
            )
            require(
                c.docs["certificate"] not in encode(view), "upstream data in sales desk"
            )
            affected = changed(prev, final)
            require(
                affected == ["lead", "planner", "quality", "relief", "sales"],
                "unrelated cascade",
            )
            result["inspection"] = dict(
                first_steward_jobs=first["summary"]["current_jobs"],
                two_role_jobs=span["summary"]["current_jobs"],
                visible_people=route,
                changed_desks=affected,
                actions=dict(sales=action, planner="recheck"),
            )
            require(
                call("sales", "basis.get", doc=c.docs["quote"])["basis"] is None,
                "stale quotation still eligible",
            )

        with server(data, exits, fixture_sink=True) as c.port:
            require(
                c.trace("sales", "quote")[0] == "correct_delivery",
                "correction missing after restart",
            )
            c.field("certificate", "certificate", "authorized again")
            c.release("quality", "plan", "certified", onward=True)
            require(
                call("sales", "basis.get", doc=c.docs["quote"])["basis"] is None,
                "inherited an old review",
            )
            c.issue("plan", "new production schedule")
            c.field("plan", "dispatch", "2032-04-13")
            c.release("planner", "quote", "dispatch")
            c.submit_quote()
            require(
                c.trace("sales", "quote")[0] == "correct_delivery",
                "publication pretended to deliver",
            )
            next_packet = c.acknowledge("quote")
            new = receipt(c, "sales", next_packet, data)
            current = call("sales", "briefing")
            require(
                not any(r["action"] == "correct_delivery" for r in current["items"]),
                "correction unresolved",
            )
            require(
                prior != new
                and hashlib.sha256(
                    (data / "fixture-sink" / quote["i"]).read_bytes()
                ).hexdigest()
                == prior,
                "old receipt replaced",
            )
            require(
                {x.name for x in (data / "fixture-sink").iterdir()}
                == {quote["i"], next_packet["i"], cartons["i"]},
                "unintended delivery",
            )
            result["local_fixture"] = dict(
                receipts=3,
                blocked_stale_invoice=1,
                original_preserved=True,
                correction_after_new_receipt=True,
            )
        require(exits == [0, 0, 0], "unclean stop")
        result["service_exits"] = exits
        result["http"] = dict(Counter(row["status"] for row in c.calls))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = run()
    with args.out.open("x") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
    print(json.dumps(result, sort_keys=True))
