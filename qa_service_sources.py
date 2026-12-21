"""Isolated HTTPS peers for the synthetic service exercise. No shared state.

The private parent configures each child over stdio. Only loopback endpoints
are permitted. Office, the issuer, the drive, the ERP and the independent
inventory reader each run in their own interpreter.
"""

from base64 import b64encode
from collections import Counter
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_files import sha
from office_https import Transport, origin
from office_storage import MAX_FILE
from qa_backend import require
from qa_enterprise import Tenant
from qa_pipeline_inputs import CSV, entry, listing, preview
from qa_provider import Providers, Response, _server, certificate
from qa_workweek_recovery import blocks

STREAM = "example.workplace"
PATH = "/prytaneia/withdrawals"
PROOF = "/prytaneia/inventory-proof"
REDEEM = "/fixture/claim"


def answer(value):
    return Response(
        encode(value).encode(), headers={"Content-Type": "application/json"}
    )


def _basic(client, secret):
    return "Basic " + b64encode((client + ":" + secret).encode()).decode()


def _form(raw):
    pairs = parse_qsl(raw.decode(), strict_parsing=True)
    require(len(pairs) == len(dict(pairs)), "duplicate form argument")
    return dict(pairs)


class Notices:
    """Authority-side encoding, independent of the production parser."""

    def __init__(self, issuer):
        self.binding = sha(
            encode(
                [
                    "prytaneia.revocations.v1",
                    issuer,
                    "urn:test:office",
                    "test-server",
                    "test-client",
                    STREAM,
                ]
            ).encode()
        )
        self.hashes = [self.binding]
        self.log = []

    def append(self, notice):
        number = len(self.log) + 1
        self.hashes.append(sha(encode([self.hashes[-1], number, notice]).encode()))
        self.log.append(dict(sequence=number, notice=notice))
        return number

    def page(self, fields):
        require(
            set(fields) == {"stream", "checkpoint"} and fields["stream"] == STREAM,
            "wrong journal",
        )
        r = json.loads(fields["checkpoint"])
        pos = r["after"]
        stop = r["until"] or len(self.log)
        require(
            set(r) == {"after", "previous", "binding", "challenge", "until", "limit"}
            and 0 <= pos <= stop <= len(self.log)
            and r["limit"] == 16
            and r["binding"] == self.binding
            and r["previous"] == self.hashes[pos],
            "wrong journal position",
        )
        cut = min(pos + 16, stop)
        return dict(
            **r,
            head=stop,
            head_sha256=self.hashes[stop],
            entries=self.log[pos:cut],
            page_sha256=self.hashes[cut],
        )


class Broker(Tenant):
    def __init__(self):
        super().__init__()
        self.redeemed = {}
        self.confirmed = set()
        self._until = {}
        self.offline = False
        self.received = []
        self.grant_handles = []
        self.counts = Counter()
        self.lock = threading.Lock()

    def configure(self, data):
        self.tokens = data["tokens"]
        self.clients = data["clients"]
        self.secret = data["secret"]
        self.document = data["document"]
        self.api, self.erp = data["drive"], data["inventory"]
        self.approved_user = "sso-qa"
        self.log = Notices(self.owner)

    def _active(self, action):
        return self._until[action["attempt"]] > time.time() and not any(
            e["notice"] in (action["withdraw"], {"jti": action["jti"]})
            for e in self.log.log
        )

    def claim(self, headers, raw):
        # Each resource uses a different receiving credential. No employee
        # bearer or password is present on this verification channel.
        peer = next(
            (
                name
                for name, secret in self.clients.items()
                if headers["Authorization"] == _basic(name, secret)
            ),
            None,
        )
        data = json.loads(raw)
        if peer == "witness":
            require(
                set(data)
                == {
                    "session",
                    "attempt",
                    "request_sha256",
                    "arguments_sha256",
                    "resource",
                },
                "answer or stock version reached the broker",
            )
            used = self.redeemed.get(data["attempt"])
            good = (
                used
                and used["provider"] == "inventory"
                and self._active(used)
                and data["attempt"] not in self.confirmed
                and data["resource"] == self.erp
                and all(v == used[k] for k, v in data.items() if k != "resource")
            )
            if not good:
                return Response(b"", 403)
            self.confirmed.add(data["attempt"])
            self.counts["witness_claim"] += 1
            return answer({"authorized": True})
        require(
            peer in ("wedrive", "inventory")
            and set(data) == {"token", "path", "arguments_sha256"},
            "unexpected resource claim",
        )
        grant = self.permits.pop(data["token"], None)
        if not grant:
            return Response(b"", 403)
        route, context = grant
        if (
            context["provider"] != peer
            or data["path"] != route
            or context["arguments_sha256"] != data["arguments_sha256"]
            or not self._active(context)
        ):
            return Response(b"", 403)
        require(context["attempt"] not in self.redeemed, "reused lease")
        self.redeemed[context["attempt"]] = context
        self.counts[peer + "_claim"] += 1
        return answer({"authorized": True})

    def respond(self, method, path, headers, raw):
        with self.lock:
            require(method == "POST" and not headers.get("Cookie"), "bad method")
            if path == REDEEM:
                return self.claim(headers, raw)
            require(
                headers["Authorization"] == _basic("test-server", self.secret)
                and headers.get("Content-Type") == "application/x-www-form-urlencoded",
                "unapproved issuer client",
            )
            fields = _form(raw)
            self.counts[path] += 1
            if path == PATH:
                if self.offline:
                    return Response(b"", 503)
                page = self.log.page(fields)
                self.received.append([page[k] for k in ("after", "until", "head")])
                return answer(page)
            if path == "/oauth2/introspect":
                # Deliberately stale: a recorded withdrawal does NOT turn this
                # answer negative. Office has to honor the independent stream.
                return self._owner(method, path, headers, raw)
            require(path == "/oauth2/token", "legacy evidence fallback")
            ctx = json.loads(fields["prytaneia_read"])
            withdraw = ctx.pop("withdraw")
            require(
                set(withdraw)
                == (
                    {"inventory_scope"}
                    if ctx["provider"] == "inventory"
                    else {"drive_feed"}
                ),
                "missing withdrawal correlation",
            )
            fields["prytaneia_read"] = encode(ctx)
            reply = self._owner(method, path, headers, urlencode(fields).encode())
            if reply.status == 200:
                action = self.stamps[ctx["attempt"]]
                action.update(
                    withdraw=withdraw, jti=self.tokens[fields["subject_token"]]["jti"]
                )
                self._until[ctx["attempt"]] = min(time.time() + 30, action["until"])
                if not self._active(action):
                    return Response(b"", 403)
                self.grant_handles.append(withdraw)
            return reply

    def handle(self, cmd):
        with self.lock:
            if "append" in cmd:
                for notice in cmd["append"]:
                    self.log.append(notice)
                return len(self.log.log)
            if "offline" in cmd:
                self.offline = cmd["offline"]
            return dict(
                counts=dict(self.counts),
                checkpoints=self.received,
                handles=self.grant_handles,
                issued=len(self.exchanges),
                pending=len(self.permits),
                redeemed=len(self.redeemed),
                unverified_inventory=sum(
                    v["provider"] == "inventory" and k not in self.confirmed
                    for k, v in self.redeemed.items()
                ),
            )


class Source:
    def __init__(self, name):
        self.name = name
        self.counters = Counter()
        self.stock = ("9", 7)
        self.offline = False
        self.parked = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.cookies = set()
        self.large = False

    def configure(self, data):
        self.owner = data["owner"]
        require(origin(self.owner)[0] == "127.0.0.1", "not local")
        self.transport = Transport(ca_file=data["ca"], timeout=3)
        self.secret = data["credential"]
        if self.name == "witness":
            self.api = data["api"]
            self.witness = data["witness"]

    def claim(self, obj):
        raw = self.transport.post(
            self.owner,
            REDEEM,
            encode(obj),
            lambda: None,
            headers={"Authorization": _basic(self.name, self.secret)},
        )
        require(json.loads(raw) == {"authorized": True}, "resource claim denied")

    def download(self, method, path, headers, raw):
        require(
            method == "GET" and not raw and not headers.get("Authorization"),
            "wrong download",
        )
        ticket = (path, headers["Cookie"])
        if ticket not in self.cookies:
            return Response(b"", 403)
        self.cookies.remove(ticket)
        self.counters["download"] += 1
        if self.large:
            return Response(b"", stream=(MAX_FILE, blocks(MAX_FILE)))
        return Response(CSV)

    def confirm(self, path, headers, raw):
        require(
            path == PROOF
            and headers["Authorization"] == _basic("test-verifier", self.witness),
            "wrong verifier credential",
        )
        form = _form(raw)
        require(
            set(form)
            == {
                "arguments_sha256",
                "attempt",
                "challenge",
                "request_sha256",
                "resource",
                "session",
            }
            and form["resource"] == self.api
            and form["arguments_sha256"] == sha(encode(Providers().body).encode()),
            "wrong approved inventory question",
        )
        if self.offline:
            return Response(b"", 503)
        self.claim({k: v for k, v in form.items() if k != "challenge"})
        # Independently seeded book, no API answer, version or digest in input.
        value, rev = self.stock
        self.counters["confirmed"] += 1
        if not self.release.is_set():
            self.parked.set()
            require(self.release.wait(6), "witness was not released")
        return answer(
            dict(
                **form,
                response_sha256=sha(encode(preview(value)).encode()),
                revision=rev,
                valid_until=int(time.time()) + 12,
            )
        )

    def respond(self, method, path, headers, raw):
        require(method == "POST" and not headers.get("Cookie"), "wrong resource call")
        if self.name == "witness":
            return self.confirm(path, headers, raw)
        route = urlsplit(path)
        body = json.loads(raw)
        if self.name == "inventory":
            require(
                not route.query
                and route.path == "/api/inventory/availability/preview"
                and body == Providers().body,
                "wrong inventory query",
            )
            token = headers["Authorization"].removeprefix("Bearer ")
        else:
            require(
                not headers.get("Authorization") and body["userid"] == "member1",
                "wrong directory request",
            )
            token = route.query.removeprefix("access_token=")
        require(token.startswith("test.read."), "credential crossed audience")
        self.claim({"token": token, "path": route.path, "arguments_sha256": sha(raw)})
        if self.name == "inventory":
            self.counters["preview"] += 1
            value, rev = self.stock
            return Response(
                encode(preview(value)).encode(),
                headers={"X-Prytaneia-Inventory-Revision": str(rev)},
            )
        if route.path == "/cgi-bin/wedrive/file_list":
            require(
                body
                == dict(
                    userid="member1",
                    spaceid="room",
                    fatherid="folder",
                    sort_type=1,
                    start=0,
                    limit=100,
                ),
                "incorrect directory read",
            )
            self.counters["list"] += 1
            args = dict(file_size=MAX_FILE, file_name="large.bin") if self.large else {}
            return Response(listing(entry(**args)))
        require(
            route.path == "/cgi-bin/wedrive/file_download"
            and body == {"userid": "member1", "fileid": "doc1"},
            "unexpected drive request",
        )
        self.counters["file"] += 1
        url, cookie = "/download/" + secrets.token_hex(12), secrets.token_hex(12)
        self.cookies.add((url, "ticket=" + cookie))
        return answer(
            dict(
                errcode=0,
                download_url=self.files + url,
                cookie_name="ticket",
                cookie_value=cookie,
            )
        )

    def handle(self, cmd):
        if "large" in cmd:
            self.large = cmd["large"]
        if "stock" in cmd:
            self.stock = tuple(cmd["stock"])
        if "pause" in cmd:
            self.parked.clear()
            self.release.clear()
        if "wait" in cmd:
            return self.parked.wait(4)
        if "continue" in cmd:
            self.release.set()
        if "offline" in cmd:
            self.offline = cmd["offline"]
        return dict(self.counters)


def _line(value):
    print(encode(value), flush=True)


def serve(name, location):
    with ExitStack() as stack:
        ca, tls = certificate(location)
        peer = Broker() if name == "owner" else Source(name)
        api = stack.enter_context(_server(tls, peer.respond, backlog=24))
        ready = dict(ca=str(ca), api=api, pid=os.getpid())
        if name == "wedrive":
            peer.files = stack.enter_context(_server(tls, peer.download, backlog=24))
            ready.update(files=peer.files)
        if name == "owner":
            peer.owner = api
        _line(ready)
        peer.configure(json.loads(sys.stdin.readline()))
        _line({"configured": True})
        for line in sys.stdin:
            cmd = json.loads(line)
            if cmd == {"stop": True}:
                break
            _line(peer.handle(cmd))


class Child:
    def __init__(self, *args):
        self.proc = subprocess.Popen(
            [sys.executable, "-ISB", "-Werror", *map(str, args)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.done = False

    def read(self):
        require(select.select([self.proc.stdout], [], [], 12)[0], "no child reply")
        return self.proc.stdout.readline()

    def call(self, **cmd):
        self.proc.stdin.write((encode(cmd) + "\n").encode())
        return json.loads(self.read())

    def finish(self, code=0):
        out, err = self.proc.communicate(timeout=12)
        self.done = True
        if self.proc.returncode != code or out or err:
            raise AssertionError(
                "synthetic child status "
                + str(self.proc.returncode)
                + " "
                + str(err[-1200:])
            )

    def __enter__(self):
        return self

    def __exit__(self, typ, *_):
        if not self.done:
            if typ:
                if self.proc.poll() is None:
                    self.proc.kill()
                self.proc.communicate(timeout=12)
            else:
                self.finish()


@contextmanager
def sources(root, app, source, team):
    """Only the controller sees the test configuration, never real tokens."""
    with ExitStack() as stack:
        children, endpoints = {}, {}
        for name in ("owner", "wedrive", "inventory", "witness"):
            child = children[name] = stack.enter_context(
                Child(Path(__file__).resolve(), name, root / name)
            )
            endpoints[name] = json.loads(child.read())
            require(endpoints[name]["pid"] == child.proc.pid, "PID mismatch")
        owner, drive, erp, oracle = endpoints.values()
        tenant = Tenant()
        tenant.owner, tenant.ca = owner["api"], owner["ca"]
        logins = {p: tenant.credential(app, p) for p in team}
        sessions = {
            p: {"jti": tenant.tokens[token]["jti"]} for p, token in logins.items()
        }
        access = {name: secrets.token_hex(24) for name in tuple(children)[1:]}
        reader = secrets.token_hex(32)
        opts = dict(
            tokens=tenant.tokens,
            clients=access,
            document=source,
            drive=drive["api"],
            inventory=erp["api"],
            secret=tenant.secret,
        )
        cfg = {"owner": opts}
        for name, credential in access.items():
            cfg[name] = dict(owner=owner["api"], ca=owner["ca"], credential=credential)
        cfg["witness"].update(witness=reader, api=erp["api"])
        for name, node in children.items():
            require(node.call(**cfg[name]) == {"configured": True}, "child setup")
        controls = tenant.config() | dict(revocation_stream=STREAM)
        proof = dict(
            issuer=oracle["api"],
            resource=erp["api"],
            ca_file=oracle["ca"],
            client_id="test-verifier",
            client_secret=reader,
        )
        for name, data in (("issuer", controls), ("verifier", proof)):
            path = root / (name + ".json")
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(encode(data))
        combined = root / "business.pem"
        combined.write_bytes(b"".join(Path(x["ca"]).read_bytes() for x in (drive, erp)))
        routes = dict(
            drive_api=drive["api"],
            downloads=[drive["files"]],
            inventory_api=erp["api"],
            ca_file=str(combined),
        )
        yield children, routes, logins, sessions


if __name__ == "__main__":
    serve(sys.argv[1], Path(sys.argv[2]))
