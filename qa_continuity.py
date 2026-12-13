"""Model-off HTTP exercise of a two-stage handover across three service lifetimes."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

from office_authority import Office, Offline
from qa_backend import ENTRY, require, server
from qa_coordination import Client


def provision(root, data):
    a = Office(data, engine=Offline(), workers=0)
    try:
        tokens = a.seed(
            ["quality", "planner", "lead", "editor", "visitor"],
            dict(
                factory=["quality"],
                planning=["planner"],
                commercial=["lead", "editor", "visitor"],
            ),
            [
                ("inspect", "factory", ["quality"]),
                ("plan", "planning", ["planner"]),
                ("desk", "commercial", ["lead", "editor"]),
                ("sign", "commercial", ["lead"]),
            ],
        )
        source = a.create("quality", "factory", "Private inspection", "root")["doc"]
        schedule = a.create("planner", "planning", "Internal capacity", "middle")["doc"]
        quote = a.create("lead", "commercial", "Quotation", "final")["doc"]
        for right in ("edit", "read", "discover"):
            a.rule("lead", quote, "p:editor", right, True, None, "add-" + right)
    finally:
        a.stop()
    plans = [
        dict(
            doc=schedule,
            purpose="capacity",
            reviewers="plan",
            recipients="plan",
            inputs=[
                dict(source=source, slot="qa", topic="certificate", team="inspect")
            ],
            entities=dict(factory="maker", planning="maker"),
            nonce="production",
        ),
        dict(
            doc=quote,
            purpose="quotation",
            reviewers="sign",
            recipients="desk",
            inputs=[
                dict(
                    source=schedule,
                    slot="date",
                    topic="dispatch",
                    team="plan",
                    upstream=True,
                )
            ],
            entities=dict(commercial="agency", planning="maker"),
            nonce="quote",
        ),
    ]
    for spec in plans:
        plan = root / (spec["nonce"] + ".json")
        plan.write_text(json.dumps(spec))
        run = subprocess.run(
            [*ENTRY, "configure-release", "--data", str(data), "--plan", str(plan)],
            timeout=15,
            capture_output=True,
            check=True,
        )
        require(
            json.loads(run.stdout) == dict(doc=spec["doc"], inputs=1), "plan binding"
        )
    return Client(tokens), source, schedule, quote


def exercise(root):
    data = root / "data"
    sink = data / "fixture-sink"
    c, src, middle, out = provision(root, data)
    call = c.call
    exits = []

    def issue_window(source_event, expected, date, parent=None, prior=0):
        scope = call(
            "quality", "basis.scope", doc=middle, slot="qa", target=out, output="date"
        )
        permit = call(
            "quality",
            "basis.decide",
            doc=middle,
            slot="qa",
            source=src,
            version=source_version,
            event=source_event,
            active=True,
            expected=expected,
            expires=time.time() + 3600,
            onward=scope,
        )
        basis = call("planner", "basis.get", doc=middle)["basis"]
        v = call(
            "planner",
            "draft",
            doc=middle,
            body=base64.b64encode(b"internal capacity").decode(),
            source="synthetic",
            parent=parent,
        )["draft"]
        call("planner", "review", doc=middle, draft=v, basis=basis)
        h = call("planner", "publish", doc=middle, v=v, expected=parent)["version"]
        e = call(
            "planner",
            "field.set",
            doc=middle,
            topic="dispatch",
            version=h,
            value=date,
            expected=0,
        )
        relay = call(
            "planner",
            "basis.decide",
            doc=out,
            slot="date",
            source=middle,
            version=h,
            event=e["event"],
            expected=prior,
            active=True,
            expires=time.time() + 1200,
        )
        view = call("lead", "basis.get", doc=out)
        for hidden in (
            src,
            middle,
            "certificate",
            "confidential",
            "internal capacity",
            "quality",
        ):
            require(hidden not in json.dumps(view), "disclosure exceeded scope")
        require(view["inputs"][0]["value"] == date, "wrong window")
        return permit["decision"], h, relay["decision"]

    with server(data, exits, fixture_sink=True) as c.port:
        require(call("lead", "health")["backend"] == "off", "expected offline mode")
        source_version = c.issue("quality", src, "confidential QC")
        field = dict(doc=src, topic="certificate", version=source_version)
        event = call(
            "quality", "field.set", **field, value="confidential v1", expected=0
        )["event"]
        permit, h, relay = issue_window(event, 0, "2032-05-10")
        old, blocked, _ = c.prepare(out, "quotation")
        evening = call("lead", "briefing")
        ack = dict(nonce="evening", revision=evening["revision"])
        call("lead", "briefing.mark", **ack)
        since = call("lead", "briefing")
        require(
            not since["items"] and since["previous"]["recent"], "personal checkpoint"
        )
        outside = call("visitor", "briefing")
        call("lead", "read", 404, doc=src)
        call("lead", "read", 404, doc=middle)

    with server(data, exits, fixture_sink=True) as c.port:
        require(call("lead", "briefing") == since, "restart changed pending work")
        listener = Client(c.tokens)
        listener.port = c.port
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(
                listener.call, "lead", "briefing", since=since["revision"], wait_ms=2500
            )
            event = call(
                "quality", "field.set", **field, value="confidential v2", expected=event
            )["event"]
            changed = waiting.result(4)
        c.calls.extend(listener.calls)
        require(
            [(x["doc"], x["action"], x["affected"]) for x in changed["items"]]
            == [(out, "recheck", ["date"])],
            "incorrect change notification",
        )
        require(
            call("lead", "briefing.mark", **ack) == dict(marked=ack["revision"]),
            "ack replay",
        )
        call("lead", "briefing.mark", 409, nonce="late", revision=since["revision"])
        require(
            call("lead", "basis.get", doc=out)["basis"] is None, "stale derived field"
        )
        call("lead", "deliver", 409, **blocked)
        require(not list(sink.iterdir()), "stale send")
        permit, h, relay = issue_window(event, permit, "2032-05-13", h, relay)
        _, revised, selected = c.prepare(out, "quotation", head=old)
        require(selected == {"date": "2032-05-13"}, "old date returned")
        receipt = call("lead", "deliver", **revised)
        packet = (sink / revised["i"]).read_bytes()
        require(
            receipt["receipt"] == hashlib.sha256(packet).hexdigest(),
            "independent receipt",
        )
        require(
            json.loads(packet)["approved"] == revised["digest"], "wrong publication"
        )
        checkpoint = call("lead", "briefing")
        call("lead", "briefing.mark", revision=checkpoint["revision"], nonce="second")
        call(
            "quality",
            "basis.decide",
            doc=middle,
            slot="qa",
            source=src,
            active=False,
            version=None,
            event=None,
            expected=permit,
            expires=None,
        )
    with server(data, exits, fixture_sink=True) as c.port:
        morning = call("lead", "briefing")
        require(
            [(x["action"], x["affected"]) for x in morning["items"]]
            == [("correct_delivery", ["date"])],
            "missing correction",
        )
        require(
            call("visitor", "briefing") == outside,
            "unrelated employee observed activity",
        )
        call("lead", "deliver", 409, **revised)
        require(len(list(sink.iterdir())) == 1, "replayed receipt")
        require((sink / revised["i"]).read_bytes() == packet, "receipt changed")
    return dict(
        scope="synthetic loopback HTTP only",
        model="off",
        service_exits=exits,
        response_count=len(c.calls),
        observable_by_unrelated_user=False,
        stale_packets=0,
        accepted_fixture_packets=1,
        external_transactions=0,
        returned_actions=[changed["items"][0]["action"], morning["items"][0]["action"]],
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", required=True, type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = exercise(Path(tmp))
    with args.out.open("x") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(json.dumps(result))
