"""Synthetic, read-only ERP boundary. No network client, private keys or business writer."""

from dataclasses import dataclass
from datetime import date
import json
import re
from types import MappingProxyType

from central import encode, ident, Rejected
from office_files import fail, finite, key, sha


# Each request is for one resource and the smallest agreed projection.
VIEWS = MappingProxyType(
    {
        "inventory.available": ("quantity", "unit", "review_required"),
        "shipping.earliest": ("date",),
        "purchase.in_transit": ("quantity", "unit", "expected_on"),
        "document.revision": ("state",),
    }
)


# The scope is readable, but the business fact is not established.
WITHHELD = ("insufficient_evidence", "review_required")
FAILURES = ("denied", "unavailable", "stale", "absent")


def _validate_value(kind, value):
    if kind == "review_required":
        if type(value) is not bool:
            raise ValueError
        return
    if not isinstance(value, str):
        raise ValueError
    if kind == "quantity":
        # No floats, exponents, locale conventions or implicit units.
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,6})?", value):
            raise ValueError
    elif kind in {"date", "expected_on"}:
        if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError
    else:
        ident(value)


def _unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError
    return record


@dataclass(frozen=True)
class Access:
    """Test issuer's binding. Never accepted from a model or request body."""

    principal: str
    organization: str
    purpose: str
    resource: str
    view: str
    document: str
    version: str
    epoch: int
    policy_revision: str
    catalog: str
    expires: float


@dataclass(frozen=True)
class Sample:
    access: Access
    revision: str | int | None
    data: str
    status: str


def request(scope, sample):
    a = sample.access
    return dict(
        request_id=key(),
        scope=scope,
        principal=a.principal,
        organization=a.organization,
        purpose=a.purpose,
        resource=a.resource,
        view=a.view,
        fields=list(VIEWS[a.view]),
        version=a.version,
        document=a.document,
        document_epoch=a.epoch,
        expires=a.expires,
        policy_revision=a.policy_revision,
        catalog=a.catalog,
        expected_revision=sample.revision,
    )


def _check_reply(raw, query, sample):
    """Validate bytes from an independently bound synthetic provider.

    A digest correlates replies. It does not authenticate an ERP or grant rights.
    """
    try:
        if type(raw) is not bytes or len(raw) > 8192:
            raise ValueError
        reply = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(reply, dict):
            raise ValueError
        if reply.get("request_sha256") != sha(encode(query).encode()):
            raise ValueError
        if reply.get("status") != "ok":
            if set(reply) != {"request_sha256", "status"}:
                raise ValueError
            status = reply["status"]
            if status in WITHHELD:
                if status != sample.status or sample.revision is not None:
                    raise ValueError
            elif status not in FAILURES:
                raise ValueError
            return None, status
        if sample.status != "ok" or set(reply) != {
            "status",
            "request_sha256",
            "revision",
            "data",
        }:
            raise ValueError
        if (
            type(reply["revision"]) is not type(sample.revision)
            or reply["revision"] != sample.revision
        ):
            return None, "stale"
        data = reply["data"]
        if not isinstance(data, dict) or set(data) != set(VIEWS[sample.access.view]):
            raise ValueError
        for k, v in data.items():
            _validate_value(k, v)
        if encode(data) != sample.data:
            raise ValueError
        return data, "ok"
    except (ValueError, TypeError, Rejected, OverflowError, RecursionError):
        fail(502, "Invalid synthetic ERP reply")


@dataclass(frozen=True)
class Observation:
    scope: str
    sample: Sample
    body: dict


def fixture_reply(query, sample):
    # Fixture only. No external request, write or LLM fallback.
    result = dict(status=sample.status, request_sha256=sha(encode(query).encode()))
    if sample.status == "ok":
        result.update(revision=sample.revision, data=json.loads(sample.data))
    return encode(result).encode()


def read_body(raw, q, sample):
    scope = q["scope"]
    data, status = _check_reply(raw, q, sample)
    if status in ("denied", "absent"):
        fail()
    if status == "stale":
        fail(409, "Refresh the read authorization")
    if status == "unavailable":
        fail(503, "Read unavailable")
    # Never infer a confirmed date or quantity from incomplete evidence.
    # A known revision can still explicitly flag a disputed observation.
    if status == "ok":
        if data.get("review_required", False):
            status, data = "review_required", None
        else:
            status = "observed"
    elif status not in WITHHELD:
        fail(502, "Unsupported synthetic ERP response")
    body = dict(
        scope=scope,
        synthetic=True,
        resource=q["resource"],
        view=q["view"],
        purpose=q["purpose"],
        revision=sample.revision,
        status=status,
        data=data,
    )
    return body


class SyntheticERP:
    """Process-local test provider. Losing the fixture removes every authorization."""

    def __init__(self, app):
        self.app = app
        self._current = {}

    def issue(
        self,
        scope,
        *,
        principal,
        organization,
        purpose,
        resource,
        view,
        document,
        policy_revision,
        catalog,
        expires,
        revision,
        data,
        status="ok",
    ):
        """Offline test setup. Never exposed as a command."""
        for s in (
            scope,
            principal,
            organization,
            purpose,
            resource,
            view,
            document,
            policy_revision,
        ):
            ident(s)
        if revision is not None or status == "ok":
            ident(revision)
        if (
            view not in VIEWS
            or not isinstance(catalog, str)
            or not re.fullmatch("[0-9a-f]{64}", catalog)
            or status not in ("ok",) + FAILURES + WITHHELD
            or (status in WITHHELD and revision is not None)
            or (status == "ok") != (data is not None)
        ):
            fail(400, "Invalid synthetic scope")
        with self.app.cv:
            a = self.app
            a.need(principal, document, "read")
            row = a.one(
                """SELECT d.head,d.epoch FROM docs d
                       JOIN project_entities pe ON pe.project=d.project
                       WHERE d.id=? AND pe.entity=?""",
                (document, organization),
            )
            if not row or not row["head"] or finite(expires) <= a.now():
                fail()
            grant = Access(
                principal,
                organization,
                purpose,
                resource,
                view,
                document,
                row["head"],
                row["epoch"],
                policy_revision,
                catalog,
                expires,
            )
            sample = Sample(grant, revision, encode(data), status)
            if status == "ok":
                query = request(scope, sample)
                _check_reply(self._reply(query, sample), query, sample)
            self._current[scope] = sample

    def revoke(self, scope):
        with self.app.cv:
            self._current.pop(ident(scope), None)

    def _check(self, actor, scope, sample):
        if sample is None or self._current.get(scope) is not sample:
            fail()
        grant = sample.access
        if grant.principal != actor or grant.expires <= self.app.now():
            fail()
        self.app.need(actor, grant.document, "read")
        row = self.app.one(
            """SELECT d.head,d.epoch FROM docs d JOIN project_entities pe
                            ON d.project=pe.project WHERE d.id=? AND pe.entity=?""",
            (grant.document, grant.organization),
        )
        if not row or tuple(row) != (grant.version, grant.epoch):
            fail(409, "Refresh the read authorization")

    _reply = staticmethod(fixture_reply)

    def read(self, actor, scope):
        with self.app.cv:
            sample = self._current.get(ident(scope))
            self._check(actor, scope, sample)
            q = request(scope, sample)
        # The ledger is not locked while the provider is working.
        try:
            raw = self._reply(json.loads(encode(q)), sample)
        except (TimeoutError, OSError):
            fail(503, "Read unavailable")
        with self.app.cv:
            self._check(actor, scope, sample)
            body = read_body(raw, q, sample)
            return Observation(scope, sample, body)


def observe(app, actor, scope):
    fixture = getattr(app, "erp_fixture", None)
    if type(fixture) is not SyntheticERP or fixture.app is not app:
        fail(503, "No ERP fixture is installed")
    return fixture.read(actor, scope)


def guard_observation(app, actor, result):
    fixture = getattr(app, "erp_fixture", None)
    if type(fixture) is not SyntheticERP or fixture.app is not app:
        fail()
    fixture._check(actor, result.scope, result.sample)
