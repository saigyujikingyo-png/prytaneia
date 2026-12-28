"""Single-use host approvals for an isolated vLLM experiment. No open model route."""

import asyncio
import json
import os
import socketserver
import threading
import time
import socket
import re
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

    waiting = {}
    mutex = threading.Lock()

    def prune():
        for key, (when, _) in tuple(waiting.items()):
            if time.monotonic() - when >= 10:
                waiting.pop(key)

    class Handler(socketserver.StreamRequestHandler):
        timeout = 2

        def handle(self):
            try:
                raw = self.rfile.readline(224)
                parts = raw.decode("ascii").strip().split(" ")
                if parts[0] == "claim":
                    _, tag, private, count, fingerprint = parts
                    with mutex:
                        prune()
                        _, item = waiting.pop(tag)
                    item.lease.check()
                    host.ensure(item.private)
                    proof = item.lease.shared.tokens
                    if (
                        item.private != private
                        or str(proof.length) != count
                        or proof.full != fingerprint
                    ):
                        raise PermissionError("prompt changed")
                    output = [item.public, proof.public_end]
                else:
                    ticket, key = parts
                    item = host.redeem(ticket, key)
                    mode = "h" if item.protect else "n"
                    if item.public is not None:
                        mode = "s" if item.protect else "p"
                        with mutex:
                            prune()
                            if len(waiting) >= 128:
                                raise PermissionError("handoff busy")
                            waiting[mode + item.trace] = (time.monotonic(), item)
                    output = [item.private, mode + item.trace]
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
        with mutex:
            for tag, (_, item) in tuple(waiting.items()):
                if item.private == private:
                    waiting.pop(tag)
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


def claim(path, tag, private, ids):
    if not re.fullmatch("[ps][0-9a-f]{24}", tag) or not re.fullmatch(
        "[0-9a-f]{64}", private
    ):
        raise PermissionError("bad ticket")
    line = f"claim {tag} {private} {len(ids)} {digest(list(ids))}\n"
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(0.5)
        sock.connect(str(path))
        sock.sendall(line.encode("ascii"))
        with sock.makefile("rb") as r:
            reply = json.loads(r.readline(128))
    if not reply:
        raise PermissionError("no current token proof")
    public, end = reply
    if (
        not re.fullmatch("[0-9a-f]{64}", public)
        or public == private
        or type(end) is not int
        or not 0 < end < len(ids)
    ):
        raise PermissionError("bad proof")
    return public, end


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
