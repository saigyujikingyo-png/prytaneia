"""Private control receipts, real service shutdown and SQLite recovery. Synthetic only."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_authority import Office, Offline
from office_files import sha
from office_identity import Issuer, Workspaces
from office_revocation import private_channel, receive
from qa_backend import require
from qa_coordination import Client
from qa_enterprise import Tenant, enroll
from qa_provider import certificate

ROOT = Path(__file__).resolve().parent


@contextmanager
def child(root, client, *, cut=None, disconnect=False):
    """Only an inherited anonymous socket can send a notice to the child."""
    owner, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with owner, endpoint:
        owner.settimeout(8)
        fd = endpoint.fileno()
        args = (
            [str(Path(__file__).resolve()), "--cut", str(root), str(fd), cut]
            if cut
            else [
                str(ROOT / "office_web.py"),
                "serve",
                "--data",
                str(root / "store"),
                "--port",
                "0",
                "--enterprise",
                str(root / "issuer.json"),
                "--model",
                "off",
                "--revocation-fd",
                str(fd),
            ]
        )
        with subprocess.Popen(
            [sys.executable, "-SB", "-Werror", *args],
            pass_fds=(fd,),
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            endpoint.close()
            try:
                if not cut:
                    require(
                        select.select([proc.stdout], [], [], 8)[0], "service not ready"
                    )
                    line = proc.stdout.readline().decode()
                    if not line.startswith("Prytaneia API "):
                        raise RuntimeError("Synthetic startup failed")
                    client.port = urlsplit(line.split()[-1]).port
                yield owner
                if not cut and not disconnect:
                    proc.terminate()
                out, err = proc.communicate(timeout=10)
                if disconnect:
                    require(
                        proc.returncode == 1
                        and b"Revocation channel interrupted" in err,
                        "lost owner was accepted",
                    )
                else:
                    require(
                        proc.returncode == (71 if cut else 0) and not err, "child exit"
                    )
                require(not out, "unexpected output")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


def notice(tenant, token):
    return encode(dict(issuer=tenant.owner, jti=tenant.tokens[token]["jti"])).encode()


def send(channel, raw):
    require(channel.send(raw) == len(raw), "short control input")
    result = json.loads(channel.recv(512))
    require(
        result == dict(processed=True, notice_sha256=sha(raw)), "unbound revocation"
    )


def execute(root):
    initial = Office(root / "store", Offline(), workers=0)
    try:
        _, source, _, _ = enroll(initial)
    except BaseException:
        initial.stop()
        raise
    with Tenant().serve(certificate(root / "tls"), time.time, source) as tenant:
        try:
            client = Client(
                {
                    name: tenant.credential(initial, name)
                    for name in ("qa", "lead", "planner")
                }
            )
        finally:
            initial.stop()
        cfg = root / "issuer.json"
        cfg.touch(mode=0o600, exist_ok=False)
        cfg.write_text(encode(tenant.config()))
        logins = client.tokens
        retire = notice(tenant, logins["qa"])
        with child(root, client) as owner:
            session = client.call("qa", "workspace.open")
            client.call("qa", "workspace.jobs", 404)
            client.call("qa", "workspace.revoke", 404)
            client.call("lead", "workspace.open")

            def interrupt(result):
                send(owner, notice(tenant, logins["planner"]))
                return result

            tenant.hooks["/oauth2/introspect"] = interrupt
            client.call("planner", "workspace.open", 401)
            tenant.hooks.clear()
        checks = []
        for cut in ("before_commit", "after_commit"):
            with child(root, client, cut=cut) as owner:
                require(owner.send(retire) == len(retire), "short notice")
                require(owner.recv(512) == b"", "uncommitted acknowledgement")
            a = Office(root / "store", Offline(), workers=0)
            try:
                closes = a.one(
                    "SELECT count(*) FROM changes WHERE kind='workspace-close'"
                )[0]
                require(
                    closes == 1 + int(cut == "after_commit"),
                    "unexpected number of revocations",
                )
                require(
                    a.one("PRAGMA quick_check")[0] == "ok", "database not recovered"
                )
            finally:
                a.stop()
            with child(root, client) as owner:
                client.call("lead", "workspace.open")
                client.call("planner", "workspace.open", 401)
                client.call("qa", "me", 401)
                if cut == "before_commit":
                    # In this isolated experiment we first inspected the durable outcome.
                    require(
                        client.call("qa", "workspace.open") == session,
                        "another admission",
                    )
                else:
                    client.call("qa", "workspace.open", 401)
                    send(owner, retire)
                    send(owner, retire)
                    client.call("qa", "workspace.open", 401)
                client.call("lead", "me")
            checks.append(dict(cut=cut, ack=False, retired=cut == "after_commit"))
        with child(root, client, disconnect=True) as owner:
            client.call("lead", "workspace.open")
            owner.shutdown(socket.SHUT_RDWR)
        final = Office(root / "store", Offline(), workers=0)
        try:
            rows = dict(
                final.db.execute(
                    "SELECT kind,count(*) FROM changes WHERE kind IN "
                    "('workspace-open','workspace-close') GROUP BY kind"
                )
            )
            require(
                rows == {"workspace-open": 2, "workspace-close": 2},
                "duplicate or missing change",
            )
            require(
                not any(
                    s in "\n".join(final.db.iterdump())
                    for s in [*logins.values(), tenant.secret]
                ),
                "persistent secret",
            )
        finally:
            final.stop()
        require(not tenant.calls, "unexpected business reads")
        return dict(
            changes=rows,
            cuts=checks,
            revoke_during_introspection="denied",
            owner_link_lost="service stopped",
            employee_http=len(client.calls),
            clean_service_stops=3,
            business_reads=len(tenant.calls),
        )


def interrupt_child(root, fd, cut):
    a = Office(root / "store", Offline(), workers=0)
    try:
        spaces = Workspaces(a, Issuer.load(root / "issuer.json"))

        def fault(point):
            if point == cut:
                os._exit(71)

        a.fault = fault
        with private_channel(fd) as channel:
            receive(channel, spaces)
    finally:
        a.stop()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--cut"]:
        interrupt_child(Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--out", type=Path, required=True)
        args = parser.parse_args()
        with tempfile.TemporaryDirectory() as temp:
            result = execute(Path(temp))
        with args.out.open("x") as f:
            f.write(encode(result) + "\n")
