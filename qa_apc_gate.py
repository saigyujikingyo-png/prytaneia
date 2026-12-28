"""Single-use host approvals for an isolated vLLM experiment. No open model route."""

import asyncio
import json
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

from office_apc import digest
from office_models import _unique


@contextmanager
def approvals(host, path):
    """Only an anonymous ticket and digest cross the owner-only local socket."""
    path = Path(path).absolute()
    if path.parent.stat().st_mode & 0o077 or path.parent.stat().st_uid != os.getuid():
        raise PermissionError("approval socket requires a private directory")

    class Handler(socketserver.StreamRequestHandler):
        timeout = 2

        def handle(self):
            try:
                raw = self.rfile.readline(128)
                ticket, key = raw.decode("ascii").strip().split(" ")
                item = host.redeem(ticket, key)
                output = [item.private, ("h" if item.protect else "n") + item.trace]
            except Exception:
                output = None
            self.wfile.write(json.dumps(output).encode() + b"\n")

    class Admissions(socketserver.ThreadingUnixStreamServer):
        request_queue_size = 128
        daemon_threads = True

    # Private, per-engine scratch directory. Only a one-way lookup tag for a
    # retired domain is retained until engine exit. Native references are
    # released on the scheduler thread before another allocation.
    def discard(private):
        (path.parent / ("discard-" + digest(["discard", private]))).touch(mode=0o600)

    host.bind_discard(discard)
    with Admissions(str(path), Handler) as server:
        os.chmod(path, 0o600)
        worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            yield
        finally:
            host.close()
            server.shutdown()
            worker.join(3)
            path.unlink(missing_ok=True)


async def authorize(path, raw):
    obj = json.loads(raw, object_pairs_hook=_unique)
    ticket = obj.pop("cache_salt")
    if type(ticket) is not str or len(ticket) != 48 or not ticket.isalnum():
        raise PermissionError("no ticket")
    key = digest(obj)
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(f"{ticket} {key}\n".encode("ascii"))
        await writer.drain()
        reply = json.loads(await reader.readline())
        if not reply:
            raise PermissionError("approval expired")
        obj["cache_salt"], obj["request_id"] = reply
        return json.dumps(obj, separators=(",", ":"), allow_nan=False).encode()
    finally:
        writer.close()
        await writer.wait_closed()


class Guard:
    """vLLM ASGI middleware. Accept only the reviewed chat path on local loopback."""

    def __init__(self, app):
        self.app = app
        self.path = os.environ["HESTIA_QA_SOCKET"]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return

        async def deny():
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-length", b"0")],
                }
            )
            await send({"type": "http.response.body", "body": b""})

        route = scope["method"], scope["path"]
        if route in {("GET", "/v1/models"), ("GET", "/health"), ("GET", "/metrics")}:
            return await self.app(scope, receive, send)
        if route != ("POST", "/v1/chat/completions") or scope["query_string"]:
            return await deny()
        raw = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            raw += message["body"]
            if len(raw) > 8 * 1024 * 1024:
                return await deny()
            if not message.get("more_body"):
                break
        try:
            new = await asyncio.wait_for(authorize(self.path, raw), 3)
        except Exception:
            return await deny()
        forwarded = False

        async def inject():
            nonlocal forwarded
            if forwarded:
                return await receive()
            forwarded = True
            return {"type": "http.request", "body": new, "more_body": False}

        # Strip routing, identity, priority, request-id and adapter override headers.
        headers = [
            (b"content-type", b"application/json"),
            (b"accept", b"text/event-stream"),
            (b"content-length", str(len(new)).encode()),
        ]
        return await self.app(dict(scope, headers=headers), inject, send)
