"""Standard-library workbench. Bearer sessions are provisioned by the local operator."""

import argparse
import base64
import binascii
import collections
import io
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from central import Rejected, encode
from office_authority import Office, Offline
from office_files import fail
from office_security import local_origin
from office_storage import MAX_FILE, backup, restore, release_restore
from office_tools import LocalFixtureSink

STATIC = Path(__file__).with_name("workbench")
MAX_BODY = 3 << 20
# Mandatory and optional request fields are explicit. The actor never comes from a request.
ROUTES = {
    "me": ("", ""),
    "list": ("project", "query"),
    "search": ("project query", ""),
    "create": ("project title nonce", ""),
    "draft": ("doc body parent source nonce", ""),
    "review": ("doc draft nonce", ""),
    "publish": ("doc v expected nonce", ""),
    "restore": ("doc v expected nonce", ""),
    "read": ("doc", "v"),
    "download": ("doc", "v"),
    "history": ("doc", ""),
    "diff": ("doc left right", ""),
    "grant": ("doc whom action active expires nonce", ""),
    "access": ("doc action nonce", ""),
    "requests": ("doc", ""),
    "decide": ("doc request approve nonce", ""),
    "watch": ("doc question selector pinned topics ttl budget nonce", ""),
    "cancel": ("task nonce", ""),
    "task": ("task", ""),
    "tasks": ("", ""),
    "inbox": ("", "after task"),
    "inbox.page": ("", "before"),
    "fact": ("doc topic text expected nonce", ""),
    "field.get": ("doc topic", "include_follows"),
    "field.set": ("doc topic version value expected nonce", ""),
    "field.follow": ("doc topic confirmer ttl budget nonce", ""),
    "space.put": ("title body ttl nonce", "task"),
    "space.list": ("", ""),
    "space.get": ("item", ""),
    "space.clear": ("item nonce", ""),
    "space.draft": ("item doc parent nonce", ""),
    "tools": ("doc", ""),
    "batch": ("task intent expires calls", ""),
    "sync": ("source cursor", ""),
    "sync.status": ("source", ""),
    "propose": ("doc v dest purpose body expiry nonce", ""),
    "preview": ("i", ""),
    "approve": ("i digest nonce", ""),
    "deliver": ("i digest", ""),
    "reconcile": ("i", ""),
    "health": ("", ""),
}
READS = {
    "me",
    "field.get",
    "list",
    "search",
    "read",
    "download",
    "history",
    "diff",
    "requests",
    "task",
    "tasks",
    "inbox",
    "inbox.page",
    "space.list",
    "space.get",
    "tools",
    "batch",
    "sync.status",
    "preview",
    "health",
}


def content_search(a, actor, project, query):
    if not isinstance(query, str) or len(query) > 160 or not query.strip():
        fail(400, "Invalid search")
    found = []
    for r in a.listing(actor, project):
        with a.cv:
            if not r["head"] or not a.allowed(actor, r["id"], "read"):
                continue
        b = a.read(actor, r["id"], r["head"])
        try:
            text = b[:65536].decode()
        except UnicodeError:
            text = ""
        if query.casefold() in (r["title"] + "\n" + text).casefold():
            found.append(r)
    return found


def b64(s):
    if not isinstance(s, str) or len(s) > 4 * ((MAX_FILE + 2) // 3):
        fail(413, "File too large")
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        fail(400, "Invalid content encoding")


def dispatch(a, actor, op, p, sink):
    if op not in ROUTES or not isinstance(p, dict):
        fail(404, "Unknown command")
    req, opt = (set(x.split()) for x in ROUTES[op])
    if not req <= set(p) <= req | opt:
        fail(400, "Missing or unrecognized fields")
    if op == "me":
        with a.cv:
            return {
                "principal": actor,
                "projects": [
                    r[0]
                    for r in a.db.execute(
                        "SELECT project FROM members WHERE person=? ORDER BY project",
                        (actor,),
                    )
                ],
            }
    if op == "health":
        return {
            "backend": a.engine.name,
            "compute": {
                "status": a.engine.health()["status"]
                if hasattr(a.engine, "health")
                else "disabled"
                if a.engine.name == "off"
                else "ready"
            },
        }
    if op == "draft":
        return a.draft(
            actor,
            p["doc"],
            io.BytesIO(b64(p["body"])),
            p["parent"],
            p["source"],
            p["nonce"],
        )
    if op == "space.put":
        return a.workspace_put(actor, **dict(p, body=b64(p["body"])))
    if op == "space.draft":
        return a.workspace_draft(actor, **p)
    if op == "restore":
        return a.publish(actor, **p, restore=True)
    if op in ("read", "download"):
        body = a.read(actor, **p, download=op == "download")
        if op == "download":
            return body
        try:
            return {"text": body.decode("utf-8")}
        except UnicodeError:
            fail(415, "Binary object; use authorized download")
    if op == "space.get":
        return {"base64": base64.b64encode(a.workspace_get(actor, **p)).decode()}
    if op == "tasks":
        with a.cv:
            return [
                a.report(actor, x[0])
                for x in a.db.execute(
                    "SELECT tasks.id FROM tasks JOIN work ON work.task=tasks.id WHERE owner=? ORDER BY tasks.id DESC LIMIT 100",
                    (actor,),
                )
            ]
    if op == "search":
        return content_search(a, actor, **p)
    if op in ("deliver", "reconcile"):
        return (a.deliver if op == "deliver" else a.reconcile_effect)(
            actor, **p, sink=sink
        )
    fn = {
        "list": a.listing,
        "create": a.create,
        "review": a.review,
        "publish": a.publish,
        "history": a.history,
        "diff": a.diff,
        "grant": a.rule,
        "access": a.request_access,
        "requests": a.requests,
        "decide": a.decide,
        "watch": a.watch,
        "cancel": a.cancel,
        "task": a.report,
        "inbox": a.messages,
        "inbox.page": a.inbox_page,
        "fact": a.fact,
        "field.get": a.get_field,
        "field.set": a.set_field,
        "field.follow": a.follow_field,
        "space.list": a.workspace,
        "space.clear": a.workspace_clear,
        "tools": a.discover_tools,
        "batch": a.tool_batch,
        "sync": a.sync,
        "sync.status": a.sync_status,
        "propose": a.propose,
        "preview": a.preview,
        "approve": a.approve,
    }[op]
    return fn(actor, **p)


def stamp(a):
    # Cheap fail-closed response fence, conservative when an unrelated record changes.
    with a.cv:
        now = a.now()
        return (
            a.checkpoint(),
            a.one("SELECT count(*) FROM grants WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM workspaces WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM proposals WHERE expires<=?", (now,))[0],
            a.one("SELECT count(*) FROM work WHERE deadline<=?", (now,))[0],
        )


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, app, sink=None, gateway=None):
        self.gateway = gateway
        self.before_chunk = (
            None  # Optional local test barrier, never client-controlled.
        )
        self.app, self.sink = app, sink
        self.net_slots = threading.BoundedSemaphore(24)
        self.rate = collections.OrderedDict()
        self.rate_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, address):
        if not self.net_slots.acquire(False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.net_slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.net_slots.release()

    def principal(self, token):
        return (
            self.gateway.verify(token, self.app)
            if self.gateway
            else self.app.identity(token)
        )

    def throttle(self, actor):
        with self.rate_lock:
            now = time.monotonic()
            bucket = self.rate.setdefault(actor, collections.deque())
            while bucket and bucket[0] + 60 <= now:
                bucket.popleft()
            if len(bucket) >= 240:
                fail(429, "Please defer and retry")
            bucket.append(now)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(7)

    def log_message(self, *args):
        pass

    def send_body(self, status, body, mime="application/json", guard=None):
        if guard:
            guard()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        if mime == "application/octet-stream":
            self.send_header(
                "Content-Disposition", 'attachment; filename="office-document.bin"'
            )
        self.end_headers()
        for i in range(0, len(body), 16384):
            if guard and self.server.before_chunk:
                self.server.before_chunk(i)
            try:
                if guard:
                    guard()
            except Rejected:
                self.close_connection = True
                return
            self.wfile.write(body[i : i + 16384])

    def serve(self):
        try:
            local_origin(self)
            if self.command == "GET":
                files = {
                    "/": ("index.html", "text/html; charset=utf-8"),
                    "/app.js": ("app.js", "text/javascript"),
                    "/fields.js": ("fields.js", "text/javascript"),
                    "/app.css": ("app.css", "text/css"),
                }
                if self.path not in files:
                    fail(404)
                p, m = files[self.path]
                return self.send_body(200, (STATIC / p).read_bytes(), m)
            if (
                self.command != "POST"
                or not self.path.startswith("/api/")
                or "?" in self.path
            ):
                fail(404)
            op = self.path[5:]
            if self.headers.get_content_type() != "application/json":
                fail(415, "JSON required")
            auth = self.headers.get_all("Authorization") or []
            if len(auth) != 1 or not auth[0].startswith("Bearer "):
                fail(401, "Authentication required")
            a = self.server.app
            token = auth[0][7:]
            if self.headers.get_all("X-Actor") or self.headers.get_all(
                "X-Office-Principal"
            ):
                fail(403, "Identity override rejected")
            actor = self.server.principal(token)
            self.server.throttle(actor)
            if (
                self.headers.get_all("Transfer-Encoding")
                or len(self.headers.get_all("Content-Length") or []) != 1
            ):
                fail(400, "Length required")
            n = int(self.headers["Content-Length"])
            if not 0 < n <= MAX_BODY:
                fail(413, "Request size exceeded")
            raw = self.rfile.read(n)
            if len(raw) != n:
                fail(400, "Incomplete request")

            def unique(pairs):
                d = dict(pairs)
                if len(d) != len(pairs):
                    fail(400, "Duplicate JSON field")
                return d

            data = json.loads(raw, object_pairs_hook=unique)

            def session_check(committing=False):
                nonlocal current
                if self.server.principal(token) != actor:
                    fail(401, "Session changed")
                if op == "batch" and isinstance(data, dict) and "expires" in data:
                    if (
                        isinstance(data["expires"], (int, float))
                        and a.now() >= data["expires"]
                    ):
                        fail(409, "Task scope expired")
                if committing and op not in READS:
                    # Capture our own revision while the SQLite writer still
                    # holds the lock. Never adopt a later caller's permission state.
                    current = stamp(a)

            current = stamp(a)
            session_check()
            binding = a._session_check.set(session_check)
            try:
                result = dispatch(a, actor, op, data, self.server.sink)
            finally:
                a._session_check.reset(binding)

            def guard():
                with a.cv:
                    session_check()
                    if stamp(a) != current:
                        fail(409, "Authority changed; refresh")

            if isinstance(result, bytes):
                return self.send_body(200, result, "application/octet-stream", guard)
            return self.send_body(200, encode(result).encode(), guard=guard)
        except Rejected as e:
            self.send_body(e.status, encode({"error": str(e)}).encode())
        except (
            ValueError,
            TypeError,
            KeyError,
            UnicodeError,
            OverflowError,
            RecursionError,
        ):
            self.send_body(400, b'{"error":"Invalid request"}')
        except (BrokenPipeError, ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            self.send_body(503, b'{"error":"Service unavailable"}')

    do_GET = serve
    do_POST = serve


def demo_seed(a):
    people = ["alice", "ben", "cara", "dan", "eli", "faye", "gia", "hui", "ian", "jo"]
    return a.seed(
        people,
        {"atlas": people[:6], "birch": people[4:]},
        [("buyers", "atlas", people[1:4]), ("editors", "birch", people[6:9])],
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("init-demo", "serve", "backup", "gc", "inventory", "import", "rotate"):
        r = sub.add_parser(name)
        r.add_argument("--data", required=True, type=Path)
        if name == "init-demo":
            r.add_argument("--tokens", required=True, type=Path)
        if name == "rotate":
            r.add_argument("--actor", required=True)
            r.add_argument("--tokens", required=True, type=Path)
        if name == "serve":
            r.add_argument("--port", type=int, default=8788)
            r.add_argument(
                "--model",
                choices=("reference", "off", "native", "http"),
                default="reference",
            )
            r.add_argument("--gateway-key", type=Path)
            r.add_argument("--weights", type=Path)
            r.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
            r.add_argument("--served-model")
            r.add_argument("--context", type=int, default=2048)
            r.add_argument("--output-budget", type=int, default=192)
            r.add_argument(
                "--http-synthetic-only",
                action="store_true",
                help="Acknowledges operator-only synthetic endpoint and data",
            )
            r.add_argument("--enable-local-effect-fixture", action="store_true")
        if name == "backup":
            r.add_argument("--out", required=True, type=Path)
        if name in ("import", "inventory"):
            for arg in ("approved-root", "name"):
                r.add_argument("--" + arg, required=True)
        if name == "import":
            for arg in ("actor", "nonce", "manifest"):
                r.add_argument("--" + arg, required=True)
    for name in ("restore", "unfence"):
        r = sub.add_parser(name)
        r.add_argument("--snapshot", required=True, type=Path)
        r.add_argument("--data", required=True, type=Path)
        r.add_argument("--pin", required=True)
    args = p.parse_args()
    if args.cmd == "restore":
        return print(restore(args.snapshot, args.data, args.pin))
    if args.cmd == "unfence":
        return release_restore(args.data, args.snapshot, args.pin)
    engine = None
    if getattr(args, "model", None) == "off":
        engine = Offline()
    if getattr(args, "model", None) == "native":
        from office_compute import ProcessEngine
        from office_resident import SupervisedResident

        if not args.weights:
            p.error("Native requires a verified staged weight directory")
        engine = SupervisedResident(
            lambda: ProcessEngine(
                "native",
                str(args.weights),
                dict(context=args.context, output_budget=args.output_budget),
                startup=150,
            )
        )
    if getattr(args, "model", None) == "http":
        from inference import LocalChat

        if not args.served_model or not args.http_synthetic_only:
            p.error(
                "HTTP requires an operator-approved synthetic-only fixture and explicit served model ID"
            )
        engine = LocalChat(args.base_url, args.served_model)
    a = Office(args.data, engine, workers=2 if args.cmd == "serve" else 0)
    try:
        if args.cmd == "init-demo":
            with os.fdopen(
                os.open(
                    args.tokens,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                ),
                "w",
            ) as f:
                json.dump(demo_seed(a), f)
            print("Created ten synthetic identities in a private operator file.")
        elif args.cmd == "rotate":
            with os.fdopen(
                os.open(
                    args.tokens,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                ),
                "w",
            ) as f:
                json.dump({args.actor: a.rotate_token(args.actor)}, f)
        elif args.cmd == "serve":
            sink = (
                LocalFixtureSink(args.data / "fixture-sink")
                if args.enable_local_effect_fixture
                else None
            )
            gateway = None
            if args.gateway_key:
                from office_security import Gateway
                from office_storage import regular

                with regular(args.gateway_key) as f:
                    if os.fstat(f.fileno()).st_mode & 0o077:
                        raise ValueError("Private gateway key file required")
                    secret = f.read(129)
                    if len(secret) > 128:
                        raise ValueError("Invalid gateway key")
                    gateway = Gateway(secret)
            with Server(args.port, a, sink, gateway) as server:
                print(
                    "Office workbench http://127.0.0.1:" + str(server.server_port),
                    flush=True,
                )
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
        elif args.cmd == "backup":
            print(backup(a, args.out))
        elif args.cmd == "gc":
            print(
                encode(
                    {
                        "orphans": a.collect_orphans(),
                        "expired_workspace": a.clean_workspace(),
                    }
                )
            )
        elif args.cmd == "inventory":
            print(encode(a.inventory(args.approved_root, args.name)))
        elif args.cmd == "import":
            from office_storage import regular

            with regular(args.manifest) as f:
                manifest = json.loads(f.read(8192))
            print(
                encode(
                    a.import_fixture(
                        args.actor, args.approved_root, args.name, args.nonce, manifest
                    )
                )
            )
    finally:
        a.stop()
        if hasattr(engine, "close"):
            engine.close()


if __name__ == "__main__":
    main()
