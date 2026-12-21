"""Revocation-only input from a local supervisor. No listener or filesystem socket."""

from contextlib import contextmanager
import os
import socket
import struct

from central import Rejected, encode, ident
from office_files import sha
from office_wedrive import read_json


@contextmanager
def private_channel(fd):
    """Own one end of a Linux SOCK_SEQPACKET socket pair until service drain."""
    if type(fd) is not int or fd < 3:
        raise ValueError("Expected a private supervisor descriptor")
    with socket.socket(fileno=fd) as channel:
        channel.set_inheritable(False)
        if (
            channel.family != socket.AF_UNIX
            or channel.type != socket.SOCK_SEQPACKET
            or channel.getsockname()
            or channel.getpeername()
            or struct.unpack(
                "3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )[1]
            != os.geteuid()
        ):
            raise ValueError("Expected a same-user anonymous Unix socket pair")
        channel.settimeout(1)
        yield channel


def receive(channel, workspaces):
    """A reply binds the exact notice bytes. A broken channel stops service."""
    raw = channel.recv(4097)
    if not raw or len(raw) > 4096:
        raise ConnectionError("Revocation channel interrupted")
    try:
        notice = read_json(raw, 4096)
        if set(notice) == {"issuer", "jti"}:
            workspaces.revoke(notice["issuer"], notice["jti"])
        elif set(notice) == {"drive_feed"}:
            workspaces.app.drive.withdraw(ident(notice["drive_feed"]))
        elif set(notice) == {"inventory_scope"}:
            workspaces.app.erp.revoke(ident(notice["inventory_scope"]))
        else:
            raise ValueError
    except (ValueError, Rejected):
        raise ConnectionError("Invalid revocation notice") from None
    reply = encode({"processed": True, "notice_sha256": sha(raw)}).encode()
    if channel.send(reply) != len(reply):
        raise ConnectionError("Revocation receipt incomplete")
