"""Opt-in enterprise workspace access on the existing Office authority.

Only the configured issuer sees an external access token. Office grants,
employee assignments and source authority are checked independently.
"""

from base64 import b64encode
from dataclasses import dataclass
import hmac
import json
import os
import re
from urllib.parse import urlencode

from central import Rejected, encode, ident
from office_files import fail, sha
from office_https import Transport, origin
from office_staff import OPERATOR
from office_storage import regular
from office_wedrive import read_json

SCOPE = "prytaneia.workspace"
MAX_SESSION = 8 * 3600


def _opaque(value):
    return type(value) is str and re.fullmatch(r"[\x21-\x7e]{1,255}", value)


def _digest(*values):
    return sha(encode(values).encode())


def _denied():
    fail(401, "Workspace authentication required")


@dataclass(frozen=True, repr=False)
class Session:
    ref: str
    person: str
    revision: int
    expires: int
    token: str

    @property
    def login(self):
        return sha(self.token.encode())

    def public(self):
        return dict(
            session=self.ref,
            principal=self.person,
            staff_revision=self.revision,
            expires=self.expires,
        )


class Issuer:
    """Confidential backend client. One pinned HTTPS authority, no discovery."""

    def __init__(
        self,
        *,
        issuer,
        audience,
        client_id,
        client_secret,
        application,
        subjects,
        ca_file=None,
    ):
        origin(issuer)
        if (
            not _opaque(audience)
            or not re.fullmatch(r"[A-Za-z0-9._~-]{1,128}", client_id)
            or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", client_secret)
            or type(subjects) is not dict
            or not 1 <= len(subjects) <= 2048
            or not all(
                _opaque(sub) and ident(person) != OPERATOR
                for sub, person in subjects.items()
            )
            or len(set(subjects.values())) != len(subjects)
            or client_id == application
        ):
            raise ValueError("Invalid identity service configuration")
        self.issuer = issuer
        self.audience = audience
        self.application = ident(application)
        self.subjects = dict(subjects)
        self._basic = b64encode((client_id + ":" + client_secret).encode()).decode()
        self._transport = Transport(ca_file=ca_file, timeout=5)

    @classmethod
    def load(cls, path):
        with regular(path) as f:
            st = os.fstat(f.fileno())
            if st.st_mode & 0o077 or st.st_uid != os.geteuid() or st.st_nlink != 1:
                raise ValueError("Expected an owner-only identity configuration")
            try:
                return cls(**read_json(f.read(131073), 131072))
            except (Rejected, ValueError, TypeError, OSError):
                raise ValueError("Invalid identity service configuration") from None

    def _post(self, path, fields, check):
        with self._transport.open(
            self.issuer,
            path,
            {
                "Authorization": "Basic " + self._basic,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            check,
            body=urlencode(fields).encode("ascii"),
        ) as stream:
            headers = stream.reply.headers
            if (
                len(headers.get_all("Content-Type", [])) != 1
                or headers.get_content_type() != "application/json"
                or headers.get_content_charset("utf-8") != "utf-8"
            ):
                fail(502, "Invalid issuer content type")
            return read_json(stream.read(16384, final=True), 16384)

    def reference(self, issuer, jti):
        if issuer != self.issuer or not _opaque(jti):
            fail(400, "Unknown workspace issuer or session")
        return _digest("office.session", issuer, jti)

    def inspect(self, bearer):
        try:
            reply = self._post(
                "/oauth2/introspect",
                dict(token=bearer, token_type_hint="access_token"),
                lambda: None,
            )
        except (OSError, Rejected):
            fail(503, "Identity verification unavailable")
        if reply.get("active") is False:
            return None
        if (
            reply.get("active") is not True
            or reply.get("token_type") != "Bearer"
            or "cnf" in reply
            or reply.get("iss") != self.issuer
            or reply.get("client_id") != self.application
            or reply.get("aud") not in (self.audience, [self.audience])
            or reply.get("scope") != SCOPE
            or not _opaque(reply.get("sub"))
            or not _opaque(reply.get("jti"))
            or reply["sub"] not in self.subjects
            or any(
                type(reply.get(k)) is not int for k in ("iat", "exp", "staff_revision")
            )
            or type(reply.get("nbf", 0)) is not int
            or not 0 <= reply.get("nbf", 0) < reply["exp"]
            or not 0 < reply["staff_revision"] < 2**63
            or not 0 <= reply["iat"] < reply["exp"] <= reply["iat"] + MAX_SESSION
            or reply["exp"] >= 2**63
        ):
            _denied()
        ref = self.reference(self.issuer, reply["jti"])
        actor = self.subjects[reply["sub"]]
        # An upstream bearer cannot become a local bearer after a mode change.
        # Only its separate, double-digested login identifier reaches the DB.
        binding = _digest(
            "office.login",
            self.issuer,
            self.audience,
            self.application,
            reply["sub"],
            ref,
            actor,
            reply["staff_revision"],
            reply["iat"],
            reply.get("nbf"),
            reply["exp"],
            bearer,
        )
        token = (
            "enterprise:"
            + hmac.digest(self._basic.encode(), binding.encode(), "sha256").hex()
        )
        return Session(
            ref,
            actor,
            reply["staff_revision"],
            reply["exp"],
            token,
        ), max(reply["iat"], reply.get("nbf", 0))


class Workspaces:
    """Per-process handles to durable, one-admission logins. No bearer cache."""

    def __init__(self, app, issuer):
        self.app = app
        self.issuer = issuer
        self._live = {}
        self._checking = {}
        self.reads = None
        self._fenced = False

    def fence(self):
        with self.app.cv:
            self._fenced = True
            self.app.cv.notify_all()

    def _employee(self, session):
        if self._fenced:
            fail(503, "Workspace owner unavailable")
        row = self.app.staff.state(session.person)
        if (
            not row
            or not row["active"]
            or row["revision"] != session.revision
            or self.app.now() >= session.expires
        ):
            _denied()

    def require(self, session):
        a = self.app
        with a.cv:
            if self._live.get(session.ref) != session:
                _denied()
            self._employee(session)
            if a.identity(session.token) != session.person:
                _denied()
            return session.person

    def for_host(self, ref):
        """Private host only. No request can select another session."""
        with self.app.cv:
            session = self._live.get(ref)
            if session is None:
                _denied()
            self.require(session)
            return session

    def authenticate(self, bearer, *, opening=False, throttle=None):
        if type(bearer) is not str or not re.fullmatch(
            r"[A-Za-z0-9._~+/-]{1,4096}={0,2}", bearer
        ):
            _denied()
        a = self.app
        proof = _digest("office.access", self.issuer.issuer, bearer)
        marker = object()
        with a.cv:
            if self._fenced:
                fail(503, "Workspace owner unavailable")
            self._checking[marker] = proof
        try:
            # Introspection may race another request or an owner notice.
            # Keep the network entirely outside the Office writer.
            result = self.issuer.inspect(bearer)
            with a.cv:
                if result is None:
                    # Only an explicit inactive response retires previously
                    # admitted credentials. Unknown tokens create no records.
                    for pending, value in list(self._checking.items()):
                        if value == proof:
                            self._checking.pop(pending)
                    rows = a.db.execute(
                        """SELECT nonce FROM receipts WHERE actor=?
                           AND op='workspace.open' AND digest=?""",
                        (OPERATOR, _digest(proof)),
                    ).fetchall()
                    for row in rows:
                        self._end(row[0])
                    _denied()
                session, start = result
                if marker not in self._checking:
                    self._end(session.ref)
                    _denied()
                if a.now() < start:
                    _denied()
                if throttle:
                    throttle(session.person)
                if opening:
                    self._admit(session, proof)
                self.require(session)
                return session
        finally:
            with a.cv:
                self._checking.pop(marker, None)

    def _admit(self, session, proof):
        a = self.app
        self._employee(session)
        for ref, old in list(self._live.items()):
            if a.now() >= old.expires:
                self._live.pop(ref)
        if self._live.get(session.ref) == session:
            return

        def issue():
            if len(self._live) >= 4096:
                fail(429, "Workspace limit reached")
            if a.one(
                "SELECT 1 FROM receipts WHERE actor=? AND op='workspace.close' AND nonce=?",
                (OPERATOR, session.ref),
            ):
                _denied()
            a.db.execute(
                "DELETE FROM auth WHERE person=? AND expires<=?",
                (session.person, a.now()),
            )
            a.db.execute(
                "INSERT INTO auth VALUES(?,?,?)",
                (session.login, session.person, session.expires),
            )
            a.event("workspace-open", session.ref, session.person)
            return dict(login=session.login, person=session.person)

        with a.tx():
            a._valid_until(session.expires)
            receipt = a.remember(
                OPERATOR,
                "workspace.open",
                session.ref,
                [proof],
                issue,
            )
            if receipt != dict(login=session.login, person=session.person):
                fail(409, "Workspace credential binding changed")
            if a.identity(session.token) != session.person:
                _denied()
        self._live[session.ref] = session

    def revoke(self, issuer, jti):
        """Private authenticated owner notice. May precede the first admission."""
        self._end(self.issuer.reference(issuer, jti))

    def close(self, session):
        with self.app.cv:
            self.require(session)
            self._end(session.ref)

    def _end(self, ref):
        a = self.app
        feeds = []

        def retire():
            found = a.one(
                "SELECT reply FROM receipts WHERE actor=? AND op='workspace.open' AND nonce=?",
                (OPERATOR, ref),
            )
            if found:
                receipt = json.loads(found[0])
                login = receipt["login"]
                a.db.execute(
                    "DELETE FROM auth WHERE token=? AND person=?",
                    (login, receipt["person"]),
                )
                feeds.extend(
                    r[0]
                    for r in a.db.execute(
                        "SELECT id FROM drive_feeds WHERE login=? AND revoked IS NULL",
                        (login,),
                    )
                )
                for feed in feeds:
                    a.drive._close(feed)
            a.event("workspace-close", ref, OPERATOR)
            return {}

        with a.cv:
            with a.tx():
                a.remember(OPERATOR, "workspace.close", ref, [], retire)
            a.drive.bound.difference_update(feeds)
            if self.reads is not None:
                self.reads.discard(ref)
            session = self._live.pop(ref, None)
            if session:
                for name, desk in list(a.erp._workspaces.items()):
                    if desk.login == session.login:
                        a.erp.close(name)
