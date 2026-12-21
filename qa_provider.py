"""Two ephemeral TLS endpoints with synthetic private records, bound to loopback."""

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import subprocess
import threading
from urllib.parse import urlsplit

from central import encode
from office_connectors import Evidence, Inventory, Lease, WeDrive
from office_files import sha
from qa_pipeline_inputs import CSV, entry, listing, preview


@dataclass
class Response:
    body: bytes
    status: int = 200
    headers: dict = field(default_factory=dict)
    chunked: bool = False
    truncate: int = 0
    stream: tuple | None = None


def certificate(root):
    root = Path(root)
    root.mkdir(mode=0o700)
    crt, key = root / "cert.pem", root / "ephemeral.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-out",
            str(crt),
            "-keyout",
            str(key),
        ],
        timeout=15,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    key.unlink()
    return crt, ctx


@contextmanager
def _server(tls, respond, *, backlog=ThreadingHTTPServer.request_queue_size):
    errors = []

    class Listener(ThreadingHTTPServer):
        request_queue_size = backlog

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            try:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                reply = respond(self.command, self.path, self.headers, raw)
                self.send_response(reply.status)
                if reply.chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header(
                        "Content-Length",
                        str(reply.stream[0] if reply.stream else len(reply.body)),
                    )
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Connection", "close")
                self.end_headers()
                if reply.stream:
                    for part in reply.stream[1]:
                        self.wfile.write(part)
                    return
                body = reply.body[: len(reply.body) - reply.truncate]
                if reply.chunked:
                    for i in range(0, len(body), 8192):
                        part = body[i : i + 8192]
                        self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                    if not reply.truncate:
                        self.wfile.write(b"0\r\n\r\n")
                else:
                    self.wfile.write(body)
            except OSError:
                # A negative case can close the client at the headers.
                return
            except Exception as exc:
                errors.append(type(exc).__name__)
                self.close_connection = True

        do_POST = do_GET

    with Listener(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = False
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            yield "https://127.0.0.1:" + str(server.server_port)
        finally:
            server.shutdown()
            worker.join(5)
    if errors:
        raise AssertionError(errors)


class Providers:
    """A test double for a local grant owner and two read services."""

    def __init__(self):
        self.data = CSV
        self.available = "9"
        self.revision = 1
        self.live = True
        self.issues = []
        self.calls = []
        self.receipts = {}
        self.user = "member1"
        self.grants = {}
        self.body = dict(
            company_code="factory",
            sku_code="P-01",
            warehouse_code="C2",
            required_quantity="42",
            unit="kg",
        )
        self.payload = {}
        self.overrides = {}

    def issue(self, request):
        self.issues.append(request)
        if (
            request.subject != self.user
            or request.company != "factory"
            or request.audience != self.api
        ):
            return None
        token = request.provider + "-test-only." + str(len(self.issues))
        self.grants[token] = request
        return Lease(request.fingerprint, token, request.until, lambda: self.live)

    def witness(self, request, digest):
        return self.receipts.get((request.fingerprint, digest))

    def reset_calls(self):
        self.calls.clear()
        self.issues.clear()

    def _respond(self, kind):
        self.calls.append(kind)
        if kind in self.overrides:
            return self.overrides[kind]()
        if kind == "catalog":
            return Response(listing(entry(self.data)))
        if kind == "download":
            return Response(encode(self.payload).encode())
        if kind == "bytes":
            return Response(self.data)
        return Response(encode(preview(self.available)).encode())

    def _file(self, method, path, headers, raw):
        if (
            method != "GET"
            or raw
            or path != "/download/abc?once=synthetic"
            or "Authorization" in headers
            or headers.get("Cookie") != "downloadTicket=synthetic-only"
        ):
            return Response(b"", 403)
        return self._respond("bytes")

    def _api(self, method, url, headers, raw):
        if (
            method != "POST"
            or "Cookie" in headers
            or headers.get("Content-Type") != "application/json"
        ):
            return Response(b"", 403)
        b = json.loads(raw)
        path = urlsplit(url)
        if path.path == "/api/inventory/availability/preview":
            bearer = headers.get("Authorization", "")
            r = self.grants.get(bearer.removeprefix("Bearer "))
            if (
                path.query
                or not bearer.startswith("Bearer ")
                or not r
                or r.provider != "inventory"
                or b != self.body
                or b != json.loads(r.arguments)
            ):
                return Response(b"", 403)
            response = self._respond("inventory")
            digest = sha(response.body)
            self.receipts[r.fingerprint, digest] = Evidence(
                r.fingerprint, digest, self.revision, r.until
            )
            return response
        if "Authorization" in headers or not path.query.startswith("access_token="):
            return Response(b"", 403)
        r = self.grants.get(path.query.removeprefix("access_token="))
        if (
            not r
            or r.provider != "wedrive"
            or r.subject != b["userid"]
            or b != json.loads(r.arguments)
        ):
            return Response(b"", 403)
        if path.path == "/cgi-bin/wedrive/file_list" and b == dict(
            userid=self.user,
            spaceid="room",
            fatherid="folder",
            sort_type=1,
            start=b.get("start"),
            limit=100,
        ):
            return self._respond("catalog")
        if path.path == "/cgi-bin/wedrive/file_download" and b == dict(
            userid=self.user, fileid="doc1"
        ):
            return self._respond("download")
        return Response(b"", 403)

    @contextmanager
    def serve(self, fixture):
        self.ca, tls = fixture
        with ExitStack() as services:
            self.files = services.enter_context(_server(tls, self._file))
            self.api = services.enter_context(_server(tls, self._api))
            self.payload = dict(
                errcode=0,
                download_url=self.files + "/download/abc?once=synthetic",
                cookie_name="downloadTicket",
                cookie_value="synthetic-only",
            )
            self.drive = WeDrive(
                self.issue, downloads=[self.files], api=self.api, ca_file=self.ca
            )
            self.inventory = Inventory(
                self.issue, self.witness, api=self.api, ca_file=self.ca
            )
            yield self
