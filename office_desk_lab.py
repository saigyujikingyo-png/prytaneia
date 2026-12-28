"""Opt-in synthetic Hestia desktop endpoint. Never runs under office_web serve.

Per-employee pairing files belong on private storage. Default lab has no team
verbs. Only qa_team_lab mounts an isolated synthetic Office Git authority.
"""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import ssl
import subprocess

from central import Rejected, encode
from office_authority import Office, Offline
from office_codex import CodexChat
from office_desk import Desk
from office_collection_schema import CHUNK as INTAKE_CHUNK
from office_files import fail, sha
from office_models import GLIMMER
from office_security import local_origin
from office_storage import Attachment, private_dir, regular
from office_web import Handler, Server, _unique, _Upload, _metadata
from office_storage import MAX_FILE

PORT = 18723
LAB = "hestia-lab/1"


class PrivateHandler(Handler):
    def _request(self):
        local_origin(self)
        if self.command != "POST" or not re.fullmatch(
            r"/desk/(session|submit|history|task|stop|team)", self.path
        ):
            fail(404)
        op = self.path[6:]
        binary = op == "team" and self.headers.get_all("Content-Type") == ["application/octet-stream"]
        if any(
            k in self.headers
            for k in (
                "Origin",
                "Cookie",
                "X-Actor",
                "X-Office-Principal",
                "Transfer-Encoding",
                "Content-Encoding",
                "Expect",
                "Content-Range",
            )
        ) or (not binary and (self.headers.get_all("Content-Type") != ["application/json"]
                           or "Prytaneia-Metadata" in self.headers)):
            fail(400)
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not re.fullmatch(r"Bearer [a-zA-Z0-9_-]{43}", auth[0]):
            fail(401)
        server = self.server
        a = server.app
        token = auth[0][7:]
        team, session, fence = server.team, None, None
        if team is not None:
            session = team.authenticate(token, op == "session", server.throttle)
            actor, login = session.person, session.login
        else:
            if op == "team":
                fail(404)
            actor, login = server.principal(token), sha(token.encode())
            server.throttle(actor)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch("[1-9][0-9]{0,8}", lengths[0]):
            fail(400)
        n = int(lengths[0])
        if binary:
            msg = _metadata(self.headers)
            if msg.get("op") == "intake.put":
                if n > INTAKE_CHUNK:
                    fail(413)
            elif n > MAX_FILE or (n <= 1 << 20 and msg.get("op") != "archive.put"):
                fail(413)
        else:
            if n > (1500000 if op in ("submit", "team") else 512):
                fail(413)
            raw = self.rfile.read(n)
            if len(raw) != n:
                fail(400)
            msg = json.loads(raw.decode(), object_pairs_hook=_unique)

        def current(committing=False):
            if session is not None:
                team.spaces.require(session)
            elif server.principal(token) != actor:
                fail(401)

        binding = a._session_check.set(current)
        drive = a.drive.login.set(login)
        try:
            current()
            if op == "team":
                upload = _Upload(self.rfile, n, current) if binary else None
                result, fence = team.request(session, server.desk, msg, upload=upload)
            else:
                result = server.desk.handle(actor, login, op, msg)
                if op == "session" and session is not None:
                    result["team"] = True
        finally:
            a.drive.login.reset(drive)
            a._session_check.reset(binding)

        def guard():
            with a.cv:
                current()
                if op == "team":
                    team.guard(session, fence)
                    if isinstance(result, Attachment):
                        if team.asset(session, msg) != result:
                            fail(409)
                if op == "task" and a.now() >= result["expires"]:
                    fail(410)
                if op == "history" and any(a.now() >= r["expires"] for r in result):
                    fail(410)

        if isinstance(result, Attachment):
            with a.store.verified(result.digest, result.size) as pieces:
                return self.send_parts(200, pieces, result.size, "application/octet-stream", guard)
        self.send_body(200, encode(result).encode(), guard=guard)

    def serve(self):
        self.close_connection = True
        try:
            self._request()
        except Rejected as exc:
            self.send_body(exc.status, b'{"error":"Request unavailable"}')
        except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
            self.send_body(400, b'{"error":"Invalid request"}')
        except (ConnectionError, TimeoutError, ssl.SSLError):
            self.close_connection = True
        except Exception:
            self.send_body(503, b'{"error":"Check original request"}')

    do_GET = serve
    do_POST = serve


class LabServer(Server):
    daemon_threads = False

    def __init__(self, port, app, root, *, team=None):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(root / "cert.pem", root / "key.pem")
        self.team = team
        super().__init__(port, app, workspaces=team.spaces if team else None)
        self.RequestHandlerClass = PrivateHandler
        self.desk = Desk(app)
        self.ctx = ctx

    def get_request(self):
        stream, addr = super().get_request()
        try:
            return self.ctx.wrap_socket(
                stream, server_side=True, do_handshake_on_connect=False
            ), addr
        except Exception:
            stream.close()
            raise

    def server_close(self):
        super().server_close()
        if hasattr(self, "desk"):
            self.desk.close()


def _seal(root, *, days=2):
    if days not in (2, 30):
        raise ValueError("Invalid rehearsal period")
    subprocess.run(
        [
            "/usr/bin/openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            str(days),
            "-subj",
            "/CN=Hestia Synthetic",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-addext",
            "extendedKeyUsage=serverAuth",
            "-out",
            str(root / "cert.pem"),
            "-keyout",
            str(root / "key.pem"),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=15,
        env={"PATH": "/usr/bin:/bin"},
    )
    (root / "key.pem").chmod(0o600)


def _write(path, value):
    with path.open("x", encoding="utf-8") as out:
        path.chmod(0o600)
        out.write(encode(value) + "\n")


@contextmanager
def laboratory(path, engine, port, *, resume=False):
    """The marker and pairing documents are generated only in a fresh lab."""
    path = Path(path)
    if not resume:
        path.mkdir(mode=0o700)
    elif not path.is_dir():
        raise ValueError("Missing synthetic lab")
    root = private_dir(path)
    marker = root / "desktop.synthetic"
    if resume:
        with regular(marker) as f, regular(root / "cert.pem") as cert:
            if json.loads(f.read(500)) != [LAB, port, sha(cert.read())]:
                raise ValueError("Expected same lab and port")
        if not (root / "private" / "ledger.sqlite").is_file():
            raise ValueError("Missing synthetic ledger")
    else:
        _seal(root)
    app = Office(root / "private", engine, workers=0)
    try:
        with LabServer(port, app, root) as server:
            if not resume:
                cert = (root / "cert.pem").read_bytes()
                tokens = app.seed(["demo-a", "demo-b"], {})
                for person, secret in tokens.items():
                    _write(
                        root / (person + ".hestia"),
                        dict(
                            format=LAB,
                            employee=person,
                            session=secret,
                            port=server.server_port,
                            cert=cert.decode("ascii"),
                        ),
                    )
                _write(marker, [LAB, server.server_port, sha(cert)])
            yield server
    finally:
        app.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    path = parser.add_mutually_exclusive_group(required=True)
    path.add_argument("--new-lab", type=Path)
    path.add_argument("--resume-lab", type=Path)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--model-port", type=int)
    parser.add_argument("--codex-bin", type=Path)
    args = parser.parse_args()
    if (args.model_port is None) != (
        args.codex_bin is None
    ) or not 1024 <= args.port <= 65535:
        parser.error("Expected an unprivileged port and both model settings or neither")
    os.umask(0o077)
    engine = Offline()
    if args.codex_bin is not None:
        engine = CodexChat(
            f"http://127.0.0.1:{args.model_port}/v1", GLIMMER.key, args.codex_bin
        )
    with laboratory(
        args.new_lab or args.resume_lab, engine, args.port, resume=bool(args.resume_lab)
    ) as server:
        stopped = False

        def stop(*_):
            nonlocal stopped
            stopped = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, stop)
        server.timeout = 0.25
        print("Hestia synthetic lab ready", server.server_port, flush=True)
        while not stopped:
            server.handle_request()


if __name__ == "__main__":
    main()
