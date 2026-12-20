"""Exercise pinned WeCom SDK methods against a memory transport. No account or network."""

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

REVISION = "6bcb59a9a636c566f4c6ea5268b228e3def1611a"
FILES = {
    "client.py": "2c5a77ec13589b39cdc98d3698a5f40a806fcc04c41d2d4da7ece4ba7d9869b6",
    "types.py": "98e1a3204ee2990011b873596976c618912ad1ce0ed670185809ac1bd075c8f9",
    "utils.py": "02e1456e0f5d6ae554e6eae3e72341595841ebc9a80957944e0aaf9c3f794168",
    "ws.py": "3099cc83976e58c1ef28d5e625e80ae4f36622118f09948f0005b81cd4e02baf",
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def isolated_client(folder, root):
    """Only copy the four reviewed source files. Skip the upstream package initializer."""
    package = root / "aibot"
    package.mkdir()
    (package / "__init__.py").touch()
    for name, digest in FILES.items():
        path = folder / name
        require(path.is_file() and not path.is_symlink(), name)
        with path.open("rb") as source:
            raw = source.read(65537)
        require(
            hashlib.sha256(raw).hexdigest() == digest, "SDK source mismatch: " + name
        )
        (package / name).write_bytes(raw)

    # No auth, file download, decryption, event emitter, message handler or wire.
    # Keep send_message, request numbering, queue, timer and ACK processing intact.
    inert = {
        "pyee.asyncio": SimpleNamespace(AsyncIOEventEmitter=object),
        "aibot.api": SimpleNamespace(WeComApiClient=None),
        "aibot.crypto_utils": SimpleNamespace(decrypt_file=None),
        "aibot.logger": SimpleNamespace(DefaultLogger=None),
        "aibot.message_handler": SimpleNamespace(MessageHandler=None),
        "websockets": SimpleNamespace(),
        "websockets.client": SimpleNamespace(WebSocketClientProtocol=object),
    }
    with (
        patch.dict(sys.modules, inert),
        patch.object(sys, "path", [str(root), *sys.path]),
    ):
        from aibot.client import WSClient, WsConnectionManager, WsCmd

        return WSClient, WsConnectionManager, WsCmd.SEND_MSG


async def exercise(client, manager, command):
    frames = []
    accepted = []
    body = {"msgtype": "markdown", "markdown": {"content": "核对合成单据"}}

    async def attempt(*, drop=False, prior=None):
        transport = manager(Mock())
        if drop:
            transport._reply_ack_timeout = 0.025
        ready = asyncio.Event()

        async def receive(encoded):
            frames.append(json.loads(encoded))
            ready.set()

        transport._ws = SimpleNamespace(open=True, send=receive)
        actor = SimpleNamespace(_ws_manager=transport)
        pending = asyncio.create_task(client.send_message(actor, "fixture-chat", body))
        await asyncio.wait_for(ready.wait(), 2)
        frame = frames[-1]
        require(frame["cmd"] == command, "wrong command")
        require(frame["body"] == {"chatid": "fixture-chat", **body}, "different body")
        reply = {"headers": dict(frame["headers"]), "errcode": 0}
        if drop:
            try:
                await pending
            except TimeoutError:
                require(not transport._pending_acks, "outstanding timeout")
                return reply
            raise RuntimeError("missing ACK reported as success")
        if prior:
            transport._handle_frame(prior)
            await asyncio.sleep(0)
            require(
                not pending.done()
                and reply["headers"]["req_id"] in transport._pending_acks,
                "old response settled a new request",
            )
        transport._handle_frame(reply)
        require(await pending == reply, "wrong acknowledgement")
        accepted.append(reply)
        return reply

    await attempt()
    lost = await attempt(drop=True)
    require(len(frames) == 2, "unexpected send on timeout")
    retry = await attempt(prior=lost)
    ids = {frame["headers"]["req_id"] for frame in frames}
    require(len(frames) == len(ids) == 3 and len(accepted) == 2, "frame count")
    require(lost["headers"] != retry["headers"], "request IDs unexpectedly reused")
    return {
        "sdk_revision": REVISION,
        "scope": "in-memory transport, fresh manager on manual retry, synthetic ACKs",
        "positive_control": {"frames": 1, "acks": 1},
        "lost_ack": {
            "frames_before_manual_retry": 1,
            "frames_after_manual_retry": 2,
            "same_body": frames[1]["body"] == frames[2]["body"],
            "distinct_request_ids": 2,
            "old_ack_completed_new_request": False,
            "current_ack_completed_new_request": True,
        },
        "actual_wecom_delivery": "NOT_RUN",
    }


def main():
    if not (sys.flags.isolated and sys.flags.no_site and len(sys.argv) == 2):
        raise SystemExit("Usage: python3 -ISB qa_wecom_receipts.py /path/to/sdk/aibot")

    def offline(event, args):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.bind"):
            raise RuntimeError("Network access outside the rehearsal")

    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory() as directory:
        client = isolated_client(Path(sys.argv[1]), Path(directory))
        print(json.dumps(asyncio.run(exercise(*client)), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
