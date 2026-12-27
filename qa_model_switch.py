"""Cold profile changes through the actual office service and fake local inference."""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Thread
import time

from central import encode
from office_authority import Office, Offline
from office_models import GLIMMER, QWEN38
from qa_backend import require, server
from qa_coordination import Client
from qa_shared_work import STAFF


@contextmanager
def fixture(selected, expected, *, advertise=None):
    """One local model listing and one SSE answer per authorized prompt."""
    listings, prompts = [], []

    class Echo(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        listed = False

        def log_message(self, *_):
            pass

        def reply(self, body, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            listings.append(self.path)
            self.listed = self.path == "/v1/models"
            value = (advertise or selected).served
            self.reply(encode({"data": [{"id": value}]}).encode(), "application/json")

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload = json.loads(msg["messages"][1]["content"])
            who = payload["desk"]
            prompts.append(who)
            if not (
                self.listed
                and self.path == "/v1/chat/completions"
                and who in expected
                and msg["model"] == selected.served
                and msg["stream"] is True
                and msg["chat_template_kwargs"]
                == (
                    {"reasoning_effort": "low", "current_date": ""}
                    if selected is GLIMMER
                    else {"enable_thinking": False}
                )
                and not payload["team_facts"]
                and payload["question"] == "confirm " + who
                and [f["text"] for f in payload["private_facts"]]
                == ["doc " + who, "eta " + who + " " + str(expected[who])]
            ):
                self.send_error(400)
                return
            self.listed = False
            choice = dict(
                index=0,
                delta=dict(content=selected.key + " " + who),
                finish_reason="stop",
            )
            value = dict(id="response-" + who, model=selected.served, choices=[choice])
            self.reply(
                ("data: " + encode(value) + "\n\ndata: [DONE]\n\n").encode(),
                "text/event-stream",
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Echo) as http:
        worker = Thread(target=http.serve_forever, args=(0.02,))
        worker.start()
        try:
            yield http.server_port
        finally:
            http.shutdown()
            worker.join()
    require(
        Counter(prompts) == Counter(expected.keys()),
        "wrong desk or duplicate inference",
    )
    require(
        listings == ["/v1/models"] * (1 if advertise else len(expected)),
        "missing or repeated preflight",
    )


def exercise(path):
    require(not path.exists(), "fresh synthetic data only")
    setup = Office(path, Offline(), workers=0)
    try:
        client = Client(setup.seed(STAFF, {"orders": STAFF}, []))
    finally:
        setup.stop()
    call = client.call
    exits, docs, versions, jobs, facts = [], {}, {}, {}, {}
    moved = ("sales-a", "sales-b", "buyer", "maker", "finance", "warehouse")

    def submit(who, nonce):
        return call(
            who,
            "watch",
            doc=docs[who],
            question="confirm " + who,
            topics=["eta"],
            selector="latest",
            pinned=None,
            ttl=600,
            budget=2,
            nonce=nonce,
        )["task"]

    def arrive(who, n=1):
        facts[who] = call(
            who,
            "fact",
            doc=docs[who],
            topic="eta",
            text=f"eta {who} {n}",
            expected=facts.get(who, 0),
            nonce=f"eta-{n}",
        )["event"]

    def wait(who, state, model=None):
        end = time.monotonic() + 5
        task = jobs[who]
        while True:
            row = call(who, "task", task=task)
            if row["state"] not in ("queued", "running"):
                break
            require(time.monotonic() < end, "worker did not settle")
            time.sleep(0.03)
        require(row["state"] == state, f"unexpected state for {who}: {row['state']}")
        if model:
            (message,) = call(who, "inbox", task=task)
            require(
                message["text"] == model.key + " " + who
                and message["evidence"] == [versions[who], facts[who]],
                "answer or evidence mismatch",
            )
            require(row["adapter"] == model.adapter, "lost model provenance")
        return row

    def preview(who):
        (plan,) = call(who, "watch.switches")
        require(plan["task"] == jobs[who], "another desk or watch was selected")
        return dict(task=jobs[who], pin=plan["pin"], nonce="switch-" + str(jobs[who]))

    def approve(who):
        args = preview(who)
        old = call(who, "task", task=jobs[who])
        result = call(who, "watch.switch", **args)
        require(result["previous"] == jobs[who], "wrong predecessor")
        require(call(who, "watch.switch", **args) == result, "duplicate successor")
        require(
            call(who, "task", task=jobs[who])["state"] == "closed", "old task is live"
        )
        jobs[who] = result["task"]
        current = call(who, "task", task=jobs[who])
        require(current["deadline"] == old["deadline"], "deadline increased")
        return args, result

    with (
        fixture(GLIMMER, {"lead": 1}) as port,
        server(path, exits, fixture_port=port, profile=GLIMMER.key) as client.port,
    ):
        for who in STAFF:
            author = "lead" if who == "observer" else who
            doc = call(author, "create", project="orders", title="Fixture")["doc"]
            docs[who] = doc
            versions[who] = client.issue(author, doc, "doc " + who)
            if author != who:
                grant = dict(doc=doc, whom="p:" + who, action="read", expires=None)
                call(author, "grant", active=True, **grant)
            jobs[who] = submit(who, "watch")
        arrive("lead")
        wait("lead", "answered", GLIMMER)

    with (
        fixture(QWEN38, dict.fromkeys(moved, 1)) as port,
        server(path, exits, fixture_port=port, profile=QWEN38.key) as client.port,
    ):
        wait("lead", "answered", GLIMMER)
        require(not call("lead", "watch.switches"), "office lead can redirect others")
        call("sales-a", "watch.switch", 404, **preview("sales-b"))
        denied = preview("observer")
        call("lead", "grant", active=False, **grant)
        call("observer", "watch.switch", 409, **denied)
        require(not call("observer", "watch.switches"), "revocation ignored")
        stale = preview("sales-a")
        arrive("sales-a")
        wait("sales-a", "blocked")
        call("sales-a", "watch.switch", 409, **stale)
        for who in moved:
            args, result = approve(who)
            if who == "sales-a":
                original = args, result
            else:
                arrive(who)
            wait(who, "answered", QWEN38)
        for who in ("alternate", "export"):
            wait(who, "waiting")

    with server(path, exits) as client.port:
        arrive("sales-a", 2)
        arrive("export")
        for who in ("sales-a", "export"):
            wait(who, "blocked")
            require(not call(who, "watch.switches"), "backend disabled")
        wait("finance", "answered", QWEN38)
        field = dict(doc=docs["buyer"], topic="ready")
        task = call(
            "buyer",
            "field.follow",
            **field,
            confirmer=None,
            ttl=60,
            budget=1,
            nonce="follow",
        )["task"]
        call(
            "buyer",
            "field.set",
            **field,
            version=versions["buyer"],
            value="ready",
            expected=0,
            nonce="confirm",
        )
        (notice,) = call("buyer", "inbox", task=task)
        require(notice["text"] == "ready", "field delivery required inference")

    with (
        fixture(GLIMMER, {}, advertise=QWEN38) as port,
        server(path, exits, fixture_port=port, profile=GLIMMER.key) as client.port,
    ):
        jobs["buyer"] = submit("buyer", "mismatch")
        wait("buyer", "review")
        require(not call("buyer", "inbox", task=jobs["buyer"]), "wrong model answered")

    with (
        fixture(GLIMMER, {"sales-a": 2, "export": 1, "alternate": 1}) as port,
        server(path, exits, fixture_port=port, profile=GLIMMER.key) as client.port,
    ):
        args, result = original
        require(
            call("sales-a", "watch.switch", **args) == result,
            "restart lost the switch receipt",
        )
        wait("lead", "answered", GLIMMER)
        wait("buyer", "review")
        for who in ("sales-a", "export"):
            approve(who)
            current = wait(who, "answered", GLIMMER)
            if who == "sales-a":
                require(current["budget"] == 1, "new profile reset the attempt limit")
        arrive("alternate")
        wait("alternate", "answered", GLIMMER)
        wait("observer", "blocked")
        require(not call("observer", "inbox"), "revoked source delivered")

    with closing(
        sqlite3.connect((path / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)
    ) as db:
        outcomes = dict(
            db.execute("""SELECT w.adapter,count(*) FROM attempts a JOIN work w ON w.task=a.task
                 WHERE a.state='published' GROUP BY w.adapter""")
        )
        switches = db.execute(
            "SELECT count(*) FROM receipts WHERE op='watch.switch'"
        ).fetchone()[0]
        require(switches == len(moved) + 2, "wrong switch count")
        require(
            outcomes.get(GLIMMER.adapter) == 4
            and outcomes.get(QWEN38.adapter) == 6
            and sum(outcomes.values()) == 11,
            "unexpected publication",
        )
        require(
            db.execute("SELECT count(*) FROM attempts WHERE state='review'").fetchone()[
                0
            ]
            == 1,
            "missing mismatched-model hold",
        )
    return dict(
        synthetic=True,
        model_execution="NOT_RUN",
        api_process_exits=exits,
        desks=len(STAFF),
        switches=switches,
        published=outcomes,
        mismatched_listing=dict(checks=1, prompts=0),
        inference_off_field_deliveries=1,
        rejected=["other_owner", "revoked_reader", "stale_preview"],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    out = parser.parse_args().out
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        result = exercise(Path(tmp).resolve() / "store")
    (out / "result.json").write_text(encode(result) + "\n", encoding="utf-8")
    print(encode(result))


if __name__ == "__main__":
    main()
