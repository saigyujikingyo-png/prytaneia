"""Real Office + Codex processes, temporary stores, synthetic loopback model only."""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event, Thread
import time

from central import encode
from office_models import CODEX_VERSION, GLIMMER, PROFILES, QWEN38
from qa_backend import require, server
from qa_followup import provision
from qa_profile import CASES, exercise as approvals


@contextmanager
def fixture(profile, decide, change=None):
    """A strict SSE peer. Each decision must preflight on the same connection."""
    calls, listings, faults = [], [], []

    class Model(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        listed = False

        def log_message(self, *_):
            pass

        def reply(self, content, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            try:
                self.wfile.write(content)
            except OSError:
                pass  # A withdrawal may already have closed the stream.

        def do_GET(self):
            if self.path != "/v1/models" or self.listed:
                faults.append("unexpected preflight")
            switched = change is not None and change.is_set()
            if switched:
                change.clear()
            listings.append(not switched)
            self.listed = not switched
            alias = "different-snapshot" if switched else profile.served
            self.reply(encode({"data": [{"id": alias}]}).encode(), "application/json")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = body["messages"]
            view = json.loads(messages[1]["content"])
            if profile is GLIMMER:
                template_ok = (
                    body["chat_template_kwargs"]
                    == {"reasoning_effort": "low", "current_date": ""}
                    and body["add_generation_prompt"] is False
                    and body["continue_final_message"] is True
                    and body["skip_special_tokens"] is False
                    and messages[2:] == [{"role": "assistant", "content": ""}]
                )
            else:
                template_ok = (
                    body["chat_template_kwargs"] == {"enable_thinking": False}
                    and len(messages) == 2
                )
            if not (
                self.path == "/v1/chat/completions"
                and self.listed
                and not self.headers.get("Authorization")
                and body["model"] == profile.served
                and body["stream"] is True
                and template_ok
                and body["temperature"] == 0
                and body.get(
                    "max_completion_tokens" if profile is GLIMMER else "max_tokens"
                )
                == 384
                and body["response_format"]["type"] == "json_schema"
                and body["response_format"]["json_schema"]["strict"] is True
                and "tools" not in body
                and [m["role"] for m in messages[:2]] == ["system", "user"]
                and not ({"desk", "actor", "owner", "token", "doc"} & view.keys())
            ):
                faults.append("invalid local request")
            self.listed = False
            calls.append(view)
            try:
                answer = decide(view)
            except Exception:
                faults.append("unexpected decision")
                self.send_error(400)
                return
            event = {
                "id": "local-turn",
                "model": profile.served,
                "choices": [
                    dict(
                        index=0, delta={"content": encode(answer)}, finish_reason="stop"
                    )
                ],
            }
            tail = "\n\ndata: [DONE]\n\n"
            if view["question"] == "truncated" and not view.get("available"):
                # Even a well-formed draft is not a completed model stream.
                tail = "\n\n"
            self.reply(
                ("data: " + encode(event) + tail).encode(),
                "text/event-stream",
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as http:
        thread = Thread(target=http.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield http.server_port, calls
        finally:
            http.shutdown()
            thread.join()
    require(not faults and sum(listings) == len(calls), "unexpected fixture traffic")
    require(
        listings.count(False) == int(change is not None), "mismatched preflight count"
    )


def two_desks(root, binary, profile):
    expected = {f"item 041 | approval {n} | OK": n for _, _, n in CASES}

    def lookup(view):
        if view.get("available"):
            require(view["evidence"] == [], "premature evidence")
            return {"read": [1]}
        (row,) = view["evidence"]
        return {"answer": expected[row["text"]]}

    with fixture(profile, lookup) as (port, calls):
        result = approvals(root, port, key=profile.key, codex_bin=binary)
    require(all(x["exact"] for x in result["answers"].values()), "crossed desks")
    require(len(calls) == 4, "duplicate decision")
    return {
        "decisions": len(calls),
        "published": len(result["answers"]),
        "withdrawn_hidden": result["withdrawn_hidden"],
        "unaffected_readable": result["unaffected_readable"],
        "api_exit": result["api_exit"],
    }


def boundaries(root, binary, profile=GLIMMER):
    paused, release, change = Event(), Event(), Event()

    def decide(view):
        q = view["question"]
        if q == "untrusted":
            return {"shell": "no executable request is allowed"}
        if q == "restart-model":
            change.set()
            return {"read": [1]}
        if q == "truncated" and not view.get("available"):
            return {"answer": "do not publish"}
        if q == "withdraw":
            paused.set()
            require(release.wait(10), "withdrawal timeout")
            return {"read": [1]}
        if view.get("available"):
            return {"read": [view["available"][0]["ref"]]}
        if view.get("numbers"):
            return {"sum": [1, 2]}
        return {"answer": view["calculation"]["result"] + " kg"}

    client, _, _ = provision(root)
    exits = []
    call = client.call
    actor, source = "sales-b", "sales-a"

    def wait(task, expected):
        end = time.monotonic() + 12
        while time.monotonic() < end:
            if call(actor, "task", task=task)["state"] == expected:
                return
            time.sleep(0.05)
        raise RuntimeError("incorrect task outcome " + expected)

    def submit(question):
        return call(
            actor,
            "watch",
            doc=doc,
            question=question,
            topics=["more"] if question == "total" else [],
            selector="latest",
            pinned=None,
            ttl=240,
            budget=2,
            nonce=question,
        )["task"]

    with fixture(profile, decide, change) as (port, calls):

        def api():
            return server(
                root, exits, fixture_port=port, profile=profile.key, codex_bin=binary
            )

        with api() as client.port:
            doc = call(source, "create", project="orders", title="Synthetic lot")["doc"]
            version = client.issue(source, doc, "Released 42.15 kg")
            fact = call(
                source,
                "fact",
                doc=doc,
                topic="more",
                text="Released 0.85 kg",
                expected=0,
                nonce="more",
            )["event"]
            grant = dict(doc=doc, whom="p:" + actor, action="read", expires=None)
            call(source, "grant", active=True, **grant)
            total = submit("total")
            require(submit("total") == total, "duplicate task")
            wait(total, "answered")
            (mail,) = call(actor, "inbox", task=total)
            require(mail["evidence"] == [version, fact], "different sources")
            require(mail["text"] == "43.00 kg", "incorrect decimal sum")
            # Close this successful watch. Only unresolved attempts remain on regrant.
            call(actor, "cancel", task=total, nonce="finished-total")
            rejected = []
            for question in ("untrusted", "restart-model", "truncated"):
                task = submit(question)
                wait(task, "review")
                require(not call(actor, "inbox", task=task), "unsafe result released")
                rejected.append(task)
            withdrawn = submit("withdraw")
            try:
                require(paused.wait(10), "no first model request")
                call(source, "grant", active=False, **grant)
                wait(withdrawn, "blocked")
            finally:
                release.set()
        with api() as client.port:
            call(source, "grant", active=True, **grant)
            for task in (withdrawn, *rejected):
                wait(task, "review")
                require(
                    not any(x["text"] for x in call(actor, "inbox", task=task)),
                    "stale output after restart",
                )
        counts = Counter(v["question"] for v in calls)
        require(
            counts
            == {
                "total": 4,
                "untrusted": 1,
                "withdraw": 1,
                "restart-model": 1,
                "truncated": 2,
            },
            "unexpected retry",
        )
    with closing(
        sqlite3.connect((root / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)
    ) as db:
        rows = db.execute(
            "SELECT detail FROM attempts WHERE task=?", (total,)
        ).fetchall()
        require(len(rows) == 1, "multiple attempts")
        tools = json.loads(rows[0][0])["tools"]
        require(tools == ["hestia_read", "hestia_read", "hestia_sum"], "tool audit")
    return {
        "decisions": counts,
        "sum": mail["text"],
        "api_exit": exits,
        "tools": tools,
        "review_after_restart": len(rejected) + 1,
        "replays": 0,
    }


def exercise(binary):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        return {
            "codex": CODEX_VERSION,
            "model": "synthetic loopback fixture",
            "profiles": {
                p.key: two_desks(root / p.key, binary, p) for p in PROFILES.values()
            },
            "boundaries": boundaries(root / "boundary", binary, QWEN38),
            "glimmer_boundaries": boundaries(
                root / "glimmer-boundary", binary, GLIMMER
            ),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--codex-bin", type=Path, required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            exercise(args.codex_bin), ensure_ascii=False, indent=2, sort_keys=True
        )
    )
