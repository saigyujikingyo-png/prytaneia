"""One TLS connection. Only the holder may send; no retries or arbitrary payloads."""

import asyncio
import json
import secrets
import time


SUBSCRIBE = "aibot_subscribe"
PING = "ping"
REPLY = "aibot_respond_msg"
CALLBACK = "aibot_msg_callback"
EVENT = "aibot_event_callback"
LIMIT = 128 * 1024


class ProtocolFailure(Exception):
    """Propagate no message, exception text, reason or server-chosen fields."""


class Rejected(ProtocolFailure):
    def __init__(self, status):
        self.status = (
            status if type(status) is int and 1 <= abs(status) <= 10**9 else None
        )


class Replaced(ProtocolFailure):
    pass


def unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ProtocolFailure()
        out[key] = value
    return out


def invalid(_):
    raise ProtocolFailure()


def decode(data):
    if type(data) not in (bytes, str) or not 1 <= len(data) <= LIMIT:
        raise ProtocolFailure()
    try:
        if type(data) is bytes:
            data = data.decode("utf-8")
        value = json.loads(data, object_pairs_hook=unique, parse_constant=invalid)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolFailure() from None
    if type(value) is not dict:
        raise ProtocolFailure()
    return value


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def ticket(op):
    return f"{op}_{time.time_ns() // 1_000_000}_{secrets.token_hex(14)}"


def request_id(frame):
    headers = frame.get("headers")
    if type(headers) is dict:
        rid = headers.get("req_id")
        if (
            type(rid) is str
            and 1 <= len(rid) <= 256
            and rid.isascii()
            and all(32 < ord(c) < 127 for c in rid)
        ):
            return rid
    raise ProtocolFailure()


def ack(frame, expected):
    if (
        "cmd" in frame
        or request_id(frame) != expected
        or type(frame.get("errcode")) is not int
    ):
        raise ProtocolFailure()
    if frame["errcode"] != 0:
        raise Rejected(frame["errcode"])


def takeover(frame):
    if frame.get("cmd") == EVENT:
        evt = frame.get("body")
        if type(evt) is dict and type(evt.get("event")) is dict:
            return evt["event"].get("eventtype") == "disconnected_event"
    return False


async def control(ws, op, auth=None, *, inbound=None):
    if op not in (SUBSCRIBE, PING) or (op == SUBSCRIBE) != (auth is not None):
        raise ProtocolFailure()
    rid = ticket(op)
    packet = {"cmd": op, "headers": {"req_id": rid}}
    if auth is not None:
        packet["body"] = auth
    async with asyncio.timeout(9):
        await ws.send(encode(packet))
        for _ in range(64):
            frame = decode(await ws.recv())
            if takeover(frame):
                raise Replaced()
            if frame.get("cmd") in (EVENT, CALLBACK):
                if op == PING and inbound is not None:
                    inbound(frame)
                continue
            ack(frame, rid)
            return
        raise ProtocolFailure()
