"""Trusted read-only host adapters. No credentials, routes or network on startup."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass
import re
from typing import Callable
from urllib.parse import quote

from central import Rejected, encode
import office_availability
import office_supply as supply
import office_portfolio as portfolio
from office_stock_groups import Consent, scheduled as is_scheduled
from office_files import fail, finite, sha
from office_https import MAX_JSON, Transport, destination, origin
from office_wedrive import CHUNK, Original, Reply, page_request, read_json, read_request

WEWORK = "https://qyapi.weixin.qq.com"


@dataclass(frozen=True, repr=False)
class Read:
    """Private contract for the credential broker, never an employee message."""

    person: str
    revision: int
    team: str
    provider: str
    subject: str
    company: str
    document: str
    purpose: str
    audience: str
    operation: str
    arguments: str
    binding: str
    until: float

    @property
    def fingerprint(self):
        return sha(encode(asdict(self)).encode())


@dataclass(frozen=True, repr=False)
class Lease:
    """A short-lived, delegated read scoped by an independent owner.

    live() checks the owner's current grant, including revocation. It must
    be a cheap local check. No implicit credentials or service-wide fallback.
    """

    fingerprint: str
    credential: str
    expires: float
    live: Callable[[], bool]

    def check(self, app, request):
        if (
            self.fingerprint != request.fingerprint
            or type(self.credential) is not str
            or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", self.credential)
            or not app.now() < finite(self.expires) <= request.until
            or not callable(self.live)
            or _owner(self.live) is not True
        ):
            raise PermissionError("No current provider grant")


@dataclass(frozen=True)
class Evidence:
    """Source owner attestation, independent of the preview body."""

    fingerprint: str
    response_sha256: str
    revision: int
    valid_until: float
    consent: Consent | None = None
    delivery: str | None = None
    plan: str | None = None


def _owner(call, *args):
    # Exceptions from host extensions can contain a credential or raw URL.
    try:
        return call(*args)
    except PermissionError:
        raise PermissionError("Owner declined read") from None
    except OSError:
        raise ConnectionError("Owner unavailable") from None
    except Exception:
        raise Rejected(502, "Owner check failed") from None


def _authorize(issue, request, check):
    check()
    lease = _owner(issue, request)
    if type(lease) is not Lease:
        raise PermissionError("No delegated read")
    return lease


def _we_payload(raw):
    data = read_json(raw)
    if type(data.get("errcode")) is not int:
        fail(502, "Missing drive result")
    if data["errcode"] == -1:
        raise ConnectionError("Drive busy")
    if data["errcode"] != 0:
        raise PermissionError("Drive did not authorize this read")
    return data


def _cookie(data):
    name, value = data.get("cookie_name"), data.get("cookie_value")
    if not (
        type(name) is str
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
        and type(value) is str
        and re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,4096}", value)
    ):
        fail(502, "Unusable download cookie")
    return name + "=" + value


class WeDrive:
    """A bounded directory scan or one selected file per resume, on demand."""

    @staticmethod
    def destinations(api, downloads):
        host, _ = origin(api)
        if api != WEWORK and host != "127.0.0.1":
            fail(400, "Unexpected WeDrive API origin")
        if type(downloads) not in (tuple, list) or not 1 <= len(downloads) <= 16:
            fail(400, "Expected an approved download origin list")
        for server in downloads:
            if (origin(server)[0] == "127.0.0.1") != (host == "127.0.0.1") or origin(
                server
            ) == origin(api):
                fail(400, "Use a separate download origin in the same environment")
        return tuple(downloads)

    def __init__(self, issue, *, downloads, api=WEWORK, ca_file=None, timeout=60):
        self.downloads = self.destinations(api, downloads)
        self.api = api
        self.issue = issue
        self.transport = Transport(ca_file=ca_file, timeout=timeout)

    def resume(
        self, app, token, run, *, reviewer=None, limit=64, expected_revision=None
    ):
        """Do not persist a download URL, cookie, token or open stream."""
        with app.cv:
            actor = app.identity(token)
            _, feed, folder, _ = app.drive._job(actor, run, issuer=sha(token.encode()))
            binding = app.staff.source(
                token, "wedrive", folder.company, folder.document
            )
            if folder.mode != "directory" or binding["subject"] != folder.userid:
                fail(403, "No matching directory identity")
        with ExitStack() as stack:
            read = _DriveRead(self, stack, app, token, run, folder, feed, binding)
            try:
                return app.drive.resume(
                    actor,
                    run,
                    reader=read,
                    reviewer=reviewer,
                    limit=limit,
                    expected_revision=expected_revision,
                )
            except Rejected as exc:
                # The owner can revoke the feed between the last lease check and
                # loading the next chunk. Only this admitted call knows the feed.
                # Keep hidden resources and later attempts indistinguishable.
                if exc.status == 404:
                    with app.cv:
                        if app.one(
                            "SELECT 1 FROM drive_feeds WHERE id=? AND revoked IS NOT NULL",
                            (feed["id"],),
                        ):
                            fail(403, "Source no longer authorized")
                raise


class _DriveRead:
    def __init__(self, connector, stack, app, token, run, folder, feed, binding):
        self.connector = connector
        self.stack = stack
        self.app = app
        self.token = token
        self.run = run
        self.folder = folder
        self.feed = feed
        self.binding = binding
        self.request = None
        self.lease = None
        self.stream = None
        self.offset = 0

    def _current(self):
        a = self.app
        folder = self.folder
        with a.cv:
            person = self.binding["person"]
            r, f, scope, _ = a.drive._job(
                person, self.run, issuer=sha(self.token.encode())
            )
            if (
                scope != folder
                or f["scan"] != self.feed["scan"]
                or f["id"] != self.feed["id"]
                or self.binding
                != a.staff.source(
                    self.token, "wedrive", folder.company, folder.document
                )
                or self.run not in a.drive.busy
            ):
                fail(409, "Source changed")
            ticket = str(r["revision"]) + "." + self.run
            if r["state"] == "page":
                return page_request(scope, ticket, r["cursor"]), None, 0
            if r["state"] == "read":
                original = Original(r["remote"], r["edition"], r["bytes"], r["pin"])
                return (
                    read_request(scope, ticket, original, r["progress"]),
                    original,
                    r["progress"],
                )
            fail(409, "No active read")

    def _check(self):
        if self.lease is not None:
            self.lease.check(self.app, self.request)
        if self._current()[0] != self.query:
            fail(409, "Drive claim superseded")

    def _call(self, operation, body):
        c = self.connector
        self.request = Read(
            **self.binding,
            document=self.folder.document,
            purpose=self.folder.purpose,
            audience=c.api,
            operation=operation,
            arguments=body,
            binding=self.query.fingerprint,
            until=self.feed["expires"],
        )
        self.lease = None
        self.lease = _authorize(c.issue, self.request, self._check)
        self._check()
        path = (
            "/cgi-bin/"
            + operation
            + "?access_token="
            + quote(self.lease.credential, safe="")
        )
        return c.transport.post(c.api, path, body, self._check)

    def _begin(self, original, offset):
        # The remote API returns a one-time URL for a whole file. After a
        # restart read from byte zero and verify every skipped checkpoint.
        c = self.connector
        meta = _we_payload(
            self._call(
                "wedrive/file_download",
                encode(dict(userid=self.folder.userid, fileid=original.remote)),
            )
        )
        server, path = destination(meta.get("download_url"), c.downloads)
        self.stream = self.stack.enter_context(
            c.transport.open(
                server, path, {"Cookie": _cookie(meta)}, self._check, size=original.size
            )
        )
        with self.app.cv:
            parts = self.app.db.execute(
                """SELECT offset,bytes,blob FROM drive_parts
                WHERE run=? ORDER BY offset""",
                (self.run,),
            ).fetchall()
        for start, size, digest in parts:
            if start != self.offset or size != CHUNK or start + size > offset:
                fail(409, "Unexpected download checkpoint")
            if sha(self.stream.read(size, final=False)) != digest:
                fail(409, "Downloaded prefix changed")
            self.offset += size

    def __call__(self, query):
        self.query = query
        expected, original, offset = self._current()
        if query != expected:
            fail(409, "Wrong read claim")
        if original is None:
            raw = self._call("wedrive/file_list", query.arguments)
            _we_payload(raw)
        else:
            if self.stream is None:
                self._begin(original, offset)
            if self.offset != offset:
                fail(409, "Non-contiguous stream")
            n = min(CHUNK, original.size - offset)
            raw = self.stream.read(n, final=offset + n == original.size)
            if len(raw) != n:
                raise ConnectionError("Short drive transfer")
            self.offset += n
        self._check()
        lease, request = self.lease, self.request
        return Reply(
            query.fingerprint, raw, check_source=lambda: lease.check(self.app, request)
        )


INVENTORY_REVISION = "X-Prytaneia-Inventory-Revision"


def inventory_revision(values):
    """Accept exactly one positive signed-64-bit integer on the wire."""
    if (
        type(values) is not list
        or len(values) != 1
        or type(values[0]) is not str
        or not re.fullmatch(r"[1-9][0-9]{0,18}", values[0])
    ):
        fail(502, "Missing inventory revision")
    revision = int(values[0])
    if revision >= 2**63:
        fail(502, "Out-of-range inventory revision")
    return revision


class Inventory:
    """An operator-configured preview route with per-employee authority."""

    def __init__(
        self, issue, witness, *, api, ca_file=None, timeout=20, independent=False
    ):
        origin(api)
        self.independent = independent
        self.api = api
        self.issue = issue
        self.witness = witness
        self.transport = Transport(ca_file=ca_file, timeout=timeout)

    def check(self, app, token, scope, run, item):
        def preview(query):
            with app.cv:
                desk, grant = app.erp._authorized(scope)
                access = grant.access
                identity = app.staff.source(
                    token, "inventory", access.organization, access.document
                )
                if (
                    desk.login != sha(token.encode())
                    or not grant.preview
                    or grant.preview.run != run
                ):
                    fail(403, "Require the original personal grant")
                read = Read(
                    **identity,
                    document=access.document,
                    purpose=access.purpose,
                    audience=self.api,
                    operation="inventory/availability/preview",
                    arguments=query.body,
                    binding=query.fingerprint,
                    until=access.expires,
                )
            lease = None

            def current():
                if lease is not None:
                    lease.check(app, read)
                with app.cv:
                    if (
                        app.erp._authorized(scope)[1] is not grant
                        or app.staff.source(
                            token, "inventory", access.organization, access.document
                        )
                        != identity
                    ):
                        fail(409, "Inventory read superseded")

            lease = _authorize(self.issue, read, current)
            current()
            path = office_availability.PREVIEW_PATH
            headers = {"Authorization": "Bearer " + lease.credential}
            source = None
            plan_hashes = []
            if self.independent:
                with self.transport.open(
                    self.api,
                    path,
                    {"Content-Type": "application/json", **headers},
                    current,
                    body=query.body.encode(),
                ) as stream:
                    revision = inventory_revision(
                        stream.reply.headers.get_all(INVENTORY_REVISION, [])
                    )
                    plan_hashes = stream.reply.headers.get_all(supply.HEADER, [])
                    body = stream.read(MAX_JSON, final=True)
                # Stable for this provider account and exact query across logins.
                # Never compare different scopes of visibility against each other.
                source = sha(
                    encode(
                        [
                            "inventory.v1",
                            origin(self.api),
                            read.company,
                            read.subject,
                            read.team,
                            read.purpose,
                            read.arguments,
                            *(
                                [supply.MODE, read.document, grant.delivery]
                                if grant.joint
                                else []
                            ),
                        ]
                    ).encode()
                )
            else:
                body = self.transport.post(
                    self.api, path, query.body, current, headers=headers
                )
            current()
            digest = sha(body)
            proof = _owner(self.witness, read, digest)
            current()
            if type(proof) is not Evidence:
                fail(502, "Missing current source confirmation")
            scheduled = is_scheduled(proof.consent)
            planned = grant.joint or scheduled
            if scheduled:
                # Compare like schedules across logins, not different order sets
                # or the stock-only response for the same inventory question.
                source = sha(
                    encode(
                        [
                            source,
                            portfolio.MODE,
                            read.document,
                            proof.consent.group.domain,
                            [(r.doc, r.catalog) for r in proof.consent.group.lines],
                        ]
                    ).encode()
                )
            if (
                proof.fingerprint != read.fingerprint
                or proof.response_sha256 != digest
                or proof.delivery != grant.delivery
                or (proof.plan is not None) != planned
                or (
                    planned
                    and (
                        not self.independent
                        or type(proof.plan) is not str
                        or plan_hashes != [sha(proof.plan.encode())]
                    )
                )
                or (not planned and plan_hashes)
                or (self.independent and proof.revision != revision)
                or not app.now() < finite(proof.valid_until) <= lease.expires
            ):
                fail(502, "Missing current source confirmation")
            return office_availability.Snapshot(
                query.fingerprint,
                proof.revision,
                proof.valid_until,
                body,
                check_source=lambda: lease.check(app, read),
                authority=source,
                consent=proof.consent,
                delivery=proof.delivery,
                plan=proof.plan,
            )

        return office_availability.check(app, token, scope, run, item, preview)
