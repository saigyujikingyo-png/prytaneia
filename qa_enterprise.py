"""A synthetic Office team, an HTTPS issuer and three isolated HTTPS origins."""

import argparse
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_authority import Office, Offline
from office_documents import Sandbox
from office_files import sha
from office_identity import Issuer, Workspaces
from office_read_port import ReadPort
from office_web import Server
from qa_backend import require
from qa_coordination import Client
from qa_office_pipelines import TEAM
from qa_pipeline_inputs import CSV, ITEM
from qa_provider import Providers, Response, _server, certificate
from qa_workweek import OP, apply, delegate, directory, handoff, initialize, select


def enroll(app, *, item=ITEM):
    """Adopt the existing synthetic project's exact memberships."""
    client, source, version, target = initialize(app, item=item)
    records = []
    for person in TEAM:
        if person != "qa":
            record = app.staff.current(OP, person)
            del record["revision"]
            records.append(record)
    apply(app, records, "remaining-team")
    return client, source, version, target


class Tenant(Providers):
    """Test issuer and distinct API receivers. Never installed by office_web."""

    def __init__(self):
        super().__init__()
        self.secret = secrets.token_urlsafe(40)
        self.tokens = {}
        self.hooks = {}
        self.endpoints = []
        self.exchanges = []
        self.permits = {}
        self.used = []
        self.stamps = {}

    def credential(self, app, person="qa"):
        bearer = "test.login." + secrets.token_urlsafe(32)
        self.tokens[bearer] = dict(
            iss=self.owner,
            sub="sso-" + person,
            jti=secrets.token_hex(16),
            aud="urn:test:office",
            client_id="test-client",
            token_type="Bearer",
            scope="prytaneia.workspace",
            staff_revision=app.staff.state(person)["revision"],
            iat=int(app.now()),
            exp=int(app.now()) + 3600,
            active=True,
        )
        return bearer

    def config(self):
        return dict(
            issuer=self.owner,
            audience="urn:test:office",
            client_id="test-server",
            client_secret=self.secret,
            application="test-client",
            subjects={"sso-" + name: name for name in TEAM},
            ca_file=str(self.ca),
        )

    def _reply(self, path, result):
        if path in self.hooks:
            result = self.hooks[path](result)
        if isinstance(result, Response):
            return result
        return Response(
            encode(result).encode(), headers={"Content-Type": "application/json"}
        )

    def _owner(self, method, path, headers, raw):
        basic = b64encode(("test-server:" + self.secret).encode()).decode()
        require(
            method == "POST"
            and headers["Authorization"] == "Basic " + basic
            and headers["Content-Type"] == "application/x-www-form-urlencoded"
            and not headers.get("Cookie"),
            "wrong issuer client",
        )
        pairs = parse_qsl(raw.decode(), strict_parsing=True)
        form = dict(pairs)
        require(len(form) == len(pairs), "repeated field")
        self.endpoints.append(path)
        if path == "/oauth2/introspect":
            require(
                set(form) == {"token", "token_type_hint"}
                and form["token_type_hint"] == "access_token",
                "introspection form",
            )
            return self._reply(
                path, dict(self.tokens.get(form["token"], {"active": False}))
            )
        if path == "/prytaneia/evidence":
            held = self.stamps.get(form["attempt"])
            if not held or held["session"] != form["session"]:
                return Response(b"", 403)
            proof = self.receipts.get((form["request_sha256"], form["response_sha256"]))
            if not proof or proof.fingerprint != held["request_sha256"]:
                return Response(b"", 403)
            return self._reply(
                path,
                dict(**form, revision=proof.revision, valid_until=proof.valid_until),
            )
        require(path == "/oauth2/token", "unexpected owner method")
        token_type = "urn:ietf:params:oauth:token-type:access_token"
        require(
            set(form)
            == {
                "grant_type",
                "subject_token_type",
                "requested_token_type",
                "subject_token",
                "resource",
                "scope",
                "prytaneia_read",
            }
            and form["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
            and form["subject_token_type"]
            == form["requested_token_type"]
            == token_type,
            "wrong exchange contract",
        )
        principal = self.tokens.get(form["subject_token"])
        context = json.loads(form["prytaneia_read"])
        require(
            set(context)
            == {
                "session",
                "attempt",
                "request_sha256",
                "arguments_sha256",
                "provider",
                "company",
                "subject",
                "team",
                "document",
                "purpose",
                "staff_revision",
                "until",
            },
            "extra source information",
        )
        self.exchanges.append(context)
        scope, resource = form["scope"], form["resource"]
        provider = context["provider"]
        actions = {
            "prytaneia.directory.list": (
                "wedrive",
                self.api,
                "/cgi-bin/wedrive/file_list",
            ),
            "prytaneia.file.read": (
                "wedrive",
                self.api,
                "/cgi-bin/wedrive/file_download",
            ),
            "prytaneia.inventory.preview": (
                "inventory",
                self.erp,
                "/api/inventory/availability/preview",
            ),
        }
        if (
            not principal
            or not principal.get("active")
            or (provider, resource) != actions[scope][:2]
            or context["subject"] != self.user
            or principal["sub"] != self.approved_user
            or context["staff_revision"] != principal["staff_revision"]
            or context["session"]
            != sha(encode(["office.session", self.owner, principal["jti"]]).encode())
            or context["team"] != "quality"
            or context["company"] != "factory"
            or context["purpose"] != "offer"
            or context["document"] != self.document
        ):
            return Response(b"", 403)
        attempt = context["attempt"]
        require(attempt not in self.stamps, "grant ID reused")
        self.stamps[attempt] = context
        token = "test.read." + secrets.token_hex(16)
        self.permits[token] = (actions[scope][2], context)
        return self._reply(
            path,
            dict(
                token_type="Bearer",
                issued_token_type=token_type,
                expires_in=30,
                scope=scope,
                resource=resource,
                session=context["session"],
                attempt=attempt,
                request_sha256=context["request_sha256"],
                access_token=token,
            ),
        )

    def _accept(self, service, method, url, headers, raw):
        parts = urlsplit(url)
        token = (
            headers.get("Authorization", "").removeprefix("Bearer ")
            if service == "inventory"
            else parts.query.removeprefix("access_token=")
        )
        require(
            token not in self.tokens and self.secret not in str(headers),
            "login forwarded",
        )
        permit = self.permits.pop(token, None)
        if not permit:
            return Response(b"", 403)
        path, request = permit
        if (
            parts.path != path
            or request["provider"] != service
            or request["arguments_sha256"] != sha(raw)
        ):
            return Response(b"", 403)
        self.used.append(token)
        self.grants[token] = SimpleNamespace(
            provider=service,
            subject=request["subject"],
            arguments=raw.decode(),
            fingerprint=request["request_sha256"],
            until=self.clock() + 15,
        )
        return self._api(method, url, headers, raw)

    @contextmanager
    def serve(self, fixture, clock, document, *, issuer_backlog=24):
        self.clock, self.document = clock, document
        self.approved_user = "sso-qa"
        self.ca, tls = fixture
        with (
            _server(tls, self._owner, backlog=issuer_backlog) as self.owner,
            _server(tls, self._file) as self.files,
            _server(tls, lambda *a: self._accept("wedrive", *a)) as self.api,
            _server(tls, lambda *a: self._accept("inventory", *a)) as self.erp,
        ):
            self.payload = dict(
                errcode=0,
                download_url=self.files + "/download/abc?once=synthetic",
                cookie_name="downloadTicket",
                cookie_value="synthetic-only",
            )
            yield self


@contextmanager
def workplace(app, tenant, client):
    spaces = Workspaces(app, Issuer(**tenant.config()))
    port = ReadPort(
        spaces,
        downloads=[tenant.files],
        inventory_api=tenant.erp,
        drive_api=tenant.api,
        ca_file=tenant.ca,
        reviewer=Sandbox(),
    )
    with Server(0, app, workspaces=spaces) as server:
        client.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield spaces, port, server
        finally:
            server.shutdown()
            thread.join(3)
            require(not thread.is_alive(), "workspace server shutdown")


def approved(client, port, ref, run, **kwargs):
    handle = port.offer(ref, run, **kwargs)
    tasks = client.call("qa", "workspace.jobs")["jobs"]
    require(
        len(tasks) == 1 and tasks[0]["job"] == handle and tasks[0]["run"] == run,
        "missing personal offer",
    )
    for name in TEAM[1:]:
        require(
            not client.call(name, "workspace.jobs")["jobs"],
            "another employee saw a job",
        )
        client.call(name, "workspace.read", 404, job=handle)
    result = client.call("qa", "workspace.read", job=handle)
    require(result == tasks[0], "different approved operation")
    client.call("qa", "workspace.read", 404, job=handle)
    return client.calls[-1]


def exercise(root):
    app = Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0)
    try:
        _, source, version, target = enroll(app)
        with Tenant().serve(certificate(root / "tls"), app.now, source) as tenant:
            c = Client({name: tenant.credential(app, name) for name in TEAM})
            with workplace(app, tenant, c) as (spaces, port, _):
                refs = {}
                for who in TEAM:
                    session = c.call(who, "workspace.open")
                    require(
                        session["principal"] == who
                        and c.call(who, "org.mine")["staff_revision"]
                        == session["staff_revision"],
                        "unbound employee",
                    )
                    c.call(who, "workday.get")
                    refs[who] = session["session"]
                require(len(set(refs.values())) == len(TEAM), "duplicate session")
                ref = refs["qa"]
                actor = spaces.for_host(ref)
                feed, scan = directory(app, actor.token, source, tenant.user)
                duplicates = [approved(c, port, ref, scan)]
                run = select(app, "qa", feed, scan, CSV)
                duplicates.append(approved(c, port, ref, run))
                report = c.call("qa", "drive.report", run=run)
                require(report["order"]["quantity"] == "42", "lost quantity")
                c.call(
                    "qa",
                    "field.set",
                    doc=source,
                    topic="stock.required",
                    version=version,
                    value="42",
                    expected=0,
                )
                scope = delegate(app, actor.token, source, target)
                duplicates.append(approved(c, port, ref, run, scope=scope, item=ITEM))
                check = c.call("qa", "erp.check", scope=scope)
                require(
                    check["comparison"] == "conflict" and check["anchor"] is None,
                    "incorrect inventory treatment",
                )
                for name in TEAM[1:]:
                    c.call(name, "drive.report", 404, run=run)
                    c.call(name, "erp.check", 404, scope=scope)
                recipients, _ = handoff(c, "qa", "coordinate")
                require(recipients == ["editor", "lead", "qa"], "unscoped conflict")
                app.erp.revoke(scope)
                cleared, next_steps = handoff(c, "qa", "check_erp")
                require(not cleared, "withdrawn preview still visible")
                require(
                    c.call("qa", "drive.report", run=run)["original_sha256"]
                    == sha(CSV),
                    "unrelated document lost",
                )
                spaces.revoke(tenant.owner, tenant.tokens[c.tokens["qa"]]["jti"])
                c.call("qa", "workspace.open", 401)
                c.call("qa", "drive.report", 401, run=run)
                c.call("qa", "erp.check", 401, scope=scope)
                for who in TEAM[1:]:
                    c.call(who, "workspace.close")
                    c.call(who, "org.mine", 401)
                require(
                    tenant.calls == ["catalog", "download", "bytes", "inventory"],
                    "unexpected business traffic",
                )
                require(
                    len(tenant.used)
                    == len(tenant.exchanges)
                    == len(set(tenant.used))
                    == 3,
                    "credential reuse",
                )
                stored = "\n".join(app.db.iterdump())
                require(
                    all(
                        s not in stored
                        for s in (
                            *c.tokens.values(),
                            *tenant.used,
                            actor.token,
                            tenant.secret,
                            "synthetic-only",
                            "once=synthetic",
                            "LOT-12",
                        )
                    ),
                    "credential in durable data",
                )
                require(
                    len(c.calls) == tenant.endpoints.count("/oauth2/introspect"),
                    "missing token inspection",
                )
                return dict(
                    employees=len(refs),
                    workday_reads=sum(
                        row["operation"] == "workday.get" for row in c.calls
                    ),
                    employee_http=len(c.calls),
                    rejected_foreign_attempts=sum(
                        row["status"] == 404 for row in c.calls
                    )
                    - len(duplicates),
                    repeated_jobs_rejected=sum(
                        row["status"] == 404 for row in duplicates
                    ),
                    owner_introspections=tenant.endpoints.count("/oauth2/introspect"),
                    exchanges=len(tenant.exchanges),
                    inventory_evidence=tenant.endpoints.count("/prytaneia/evidence"),
                    business_reads=tenant.calls,
                    comparison=check["comparison"],
                    coordinate=recipients,
                    after_preview_revocation=next_steps,
                    employee_logouts=sum(
                        row["operation"] == "workspace.close" for row in c.calls
                    ),
                    owner_revocations=app.one(
                        "SELECT count(*) FROM changes WHERE kind='workspace-close' AND target=?",
                        (ref,),
                    )[0],
                    denied_after_end=sum(row["status"] == 401 for row in c.calls),
                    inventory_preview_reads=tenant.calls.count("inventory"),
                    real_enterprise="NOT_RUN",
                )
    finally:
        app.stop()


def simultaneous(root, backlog):
    """Ten simultaneous applicants, including a live removal and an outage."""
    app = Office(root / "service", Offline(), workers=0)
    inspect = "/oauth2/introspect"
    try:
        _, source, _, _ = enroll(app)
        with Tenant().serve(
            certificate(root / "tls"), app.now, source, issuer_backlog=backlog
        ) as tenant:
            c = Client({p: tenant.credential(app, p) for p in TEAM})
            with (
                workplace(app, tenant, c) as (ws, _, _),
                ThreadPoolExecutor(max_workers=len(TEAM)) as pool,
            ):
                barrier = threading.Barrier(len(TEAM))

                def burst(op, expected):
                    def fetch(person):
                        barrier.wait(timeout=8)
                        return c.call(person, op, expected(person))

                    start = len(c.calls)
                    replies = list(pool.map(fetch, TEAM))
                    audits = c.calls[start:]
                    require(
                        len(audits) == len(TEAM)
                        and all(r["operation"] == op for r in audits),
                        "missing terminal",
                    )
                    return replies, audits

                sessions, _ = burst("workspace.open", lambda _: 200)
                require(
                    [r["principal"] for r in sessions] == list(TEAM),
                    "crossed employee sessions",
                )
                durations = []
                for _ in range(10):
                    _, healthy = burst("workday.get", lambda _: 200)
                    durations.extend([r["connect_ns"], r["ns"]] for r in healthy)
                tenant.hooks[inspect] = lambda _: Response(b"", 503)
                _, down = burst("workday.get", lambda _: 503)
                victim = tenant.tokens[c.tokens["qa"]]["jti"]

                def remove(reply):
                    if reply.get("jti") == victim:
                        ws.revoke(tenant.owner, victim)
                    return reply

                tenant.hooks[inspect] = remove
                _, after = burst(
                    "workday.get", lambda name: 401 if name == "qa" else 200
                )
                tenant.hooks.clear()
                c.call("qa", "workspace.open", 401)
                require(
                    not tenant.calls
                    and not tenant.exchanges
                    and len(c.calls) == tenant.endpoints.count(inspect),
                    "authorization mismatch",
                )
                timings = sorted(t for _, t in durations)
                require(len(timings) == 100, "unexpected team size")
                return dict(
                    employees=len(TEAM),
                    requests=len(c.calls),
                    issuer_backlog=backlog,
                    introspections=tenant.endpoints.count(inspect),
                    workday_reads=len(timings),
                    unavailable=sum(row["status"] == 503 for row in down),
                    revoked_during_inspection=sum(
                        row["status"] == 401 for row in after
                    ),
                    colleagues_still_reading=sum(row["status"] == 200 for row in after),
                    subsequent_open_status=c.calls[-1]["status"],
                    business_reads=len(tenant.calls),
                    observations=dict(
                        http_connect_and_workday_ns=durations,
                        http_connect_p95_ms=round(
                            sorted(d[0] for d in durations)[94] * 1e-6, 3
                        ),
                        workday_p50_ms=round(timings[49] * 1e-6, 3),
                        workday_p95_ms=round(timings[94] * 1e-6, 3),
                    ),
                )
    finally:
        app.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--simultaneous",
        type=int,
        choices=(5, 24),
        nargs="?",
        const=24,
        help="ten concurrent employees, using this test issuer backlog",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = (
            simultaneous(Path(tmp), args.simultaneous)
            if args.simultaneous
            else exercise(Path(tmp))
        )
    with args.out.open("x") as f:
        f.write(encode(result) + "\n")
