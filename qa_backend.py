"""Test the actual Linux API entry point on new synthetic data with inference off."""

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import uuid

SOURCE = Path(__file__).resolve().parent
ENTRY = [sys.executable, "-SB", str(SOURCE / "office_web.py")]


def require(condition, step):
    if not condition:
        raise RuntimeError(step)


@contextmanager
def server(
    data, exits, *, fixture_sink=False, fixture_port=None, profile=None, codex_bin=None
):
    args = [*ENTRY, "serve", "--data", str(data), "--port", "0"]
    if fixture_port is None:
        require(profile is None, "A profile requires a synthetic loopback port")
        args.extend(["--model", "off"])
    else:
        require(
            type(fixture_port) is int and 1 <= fixture_port <= 65535,
            "invalid fixture port",
        )
        args.extend(
            [
                "--model",
                profile if profile is not None else "http",
                "--base-url",
                f"http://127.0.0.1:{fixture_port}/v1",
                "--http-synthetic-only",
            ]
        )
        if profile is None:
            args.extend(["--served-model", "fixture"])
    if codex_bin is not None:
        require(profile is not None, "Codex requires a local profile")
        args.extend(["--harness", "codex", "--codex-bin", str(codex_bin)])
    if fixture_sink:
        args.append("--enable-local-effect-fixture")
    with subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                require(ready.select(15), "service startup timed out")
            message = child.stdout.readline().strip()
            m = re.fullmatch(r"Prytaneia API http://127\.0\.0\.1:(\d+)/api/", message)
            require(m, "unexpected API listener")
            yield int(m[1])
        finally:
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
            try:
                exits.append(child.wait(timeout=10))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise
    require(exits[-1] == 0, "unclean service exit")


def exercise(root):
    data = root / "data"
    path = root / "demo.json"
    subprocess.run(
        [*ENTRY, "init-demo", "--data", str(data), "--tokens", str(path)],
        check=True,
        timeout=15,
        stdout=subprocess.DEVNULL,
    )
    tokens = json.loads(path.read_text())
    path.unlink()
    counts = Counter()
    exits = []
    checks = []

    def call(actor, op, status=200, **params):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(
                "POST",
                "/api/" + op,
                json.dumps(params),
                {
                    "Authorization": "Bearer " + tokens[actor],
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            require(
                response.status == status,
                f"{op} returned {response.status}, expected {status}",
            )
            require(
                response.headers.get_content_type() == "application/json",
                op + " response type",
            )
            result = json.loads(response.read())
            counts[str(response.status)] += 1
            return result
        finally:
            conn.close()

    def write(actor, op, status=200, **params):
        return call(actor, op, status, nonce=uuid.uuid4().hex, **params)

    health = {"backend": "off", "compute": {"status": "disabled"}}
    with server(data, exits) as port:
        for person in ("alice", "ben", "jo"):
            require(call(person, "me")["principal"] == person, "identity mismatch")
        require(call("alice", "health") == health, "model mode")
        doc = write("alice", "create", project="atlas", title="Synthetic shipment")[
            "doc"
        ]
        draft = write(
            "alice",
            "draft",
            doc=doc,
            body=base64.b64encode(b"fixture").decode(),
            parent=None,
            source="test.txt",
        )["draft"]
        write("alice", "review", doc=doc, draft=draft)
        version = write("alice", "publish", doc=doc, v=draft, expected=None)["version"]
        key = dict(doc=doc, topic="delivery")
        call("ben", "field.get", 404, **key)
        grant = dict(doc=doc, whom="p:ben", action="read", expires=None)
        write("alice", "grant", active=True, **grant)
        view = call("ben", "field.get", **key)
        require(
            view["title"] is None and not view["can_publish"], "read-only projection"
        )
        task = write(
            "ben", "field.follow", **key, confirmer="alice", ttl=3600, budget=8
        )["task"]
        require(
            call("ben", "task", task=task)["state"] == "waiting", "follow must wait"
        )
        require(
            not call("alice", "field.get", **key, include_follows=True)["active"],
            "private follow",
        )
        checks.append(
            "publish and follow without discover or publish rights for the reader"
        )
        params = dict(**key, version=version)
        write("ben", "field.set", 404, **params, expected=0, value="unauthorized")
        first = write("alice", "field.set", **params, expected=0, value="Monday")[
            "event"
        ]
        call("jo", "field.get", 404, **key)
        checks.append("deny read-only publisher and unrelated project")

    with server(data, exits) as port:
        require(call("ben", "health") == health, "restart model mode")
        (row,) = call("ben", "inbox", task=task)
        require(
            row["text"] == "Monday" and row["evidence"] == [version, first],
            "restart receipt evidence",
        )
        checks.append("unread confirmation survives process restart")
        write("alice", "field.set", 409, **params, expected=0, value="stale")
        new = write("alice", "field.set", **params, expected=first, value="Wednesday")[
            "event"
        ]
        old, correction = call("ben", "inbox", task=task)
        require(
            old["text"] is None
            and not old["evidence"]
            and correction["replaces"] == row["id"],
            "substitution",
        )
        require(
            correction["text"] == "Wednesday"
            and correction["evidence"] == [version, new],
            "correction evidence",
        )
        require(not call("jo", "inbox", task=task), "private mail")
        checks.append("reject stale updates and supersede the previous confirmation")
        write("alice", "field.set", **params, expected=new, value=None)
        (notice,) = call("ben", "inbox", task=task, after=correction["id"])
        require(
            notice["kind"] == "withdrawn"
            and notice["replaces"] == correction["id"]
            and notice["text"] is None,
            "withdrawal",
        )
        observed = call("ben", "field.get", **key)
        require(
            observed["state"] == "withdrawn" and "value" not in observed,
            "withdrawn field",
        )
        write(
            "alice", "field.set", **params, expected=observed["event"], value="Friday"
        )
        require(
            call("ben", "inbox.page")["entries"][0]["text"] == "Friday", "renewed field"
        )
        write("alice", "grant", active=False, **grant)
        call("ben", "field.get", 404, **key)
        page = call("ben", "inbox.page")
        require(
            page["entries"]
            and all(
                row["text"] is None and not row["evidence"] and "field" not in row
                for row in page["entries"]
            ),
            "revoked inbox",
        )
        checks.append("withdrawal, new confirmation and grant revocation")
    return dict(
        result="PASS",
        transport="loopback",
        backend="off",
        exits=exits,
        http=dict(counts),
        checks=checks,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    out = parser.parse_args().out.resolve()
    if out.is_relative_to(SOURCE) or out.exists():
        parser.error("Choose a new file outside the source tree")
    with tempfile.TemporaryDirectory() as tmp:
        result = exercise(Path(tmp))
    with out.open("x", encoding="utf-8") as dest:
        json.dump(result, dest, indent=2, sort_keys=True)
        dest.write("\n")


if __name__ == "__main__":
    main()
