"""Stateless checks for a trusted inventory provider. No tokens, DB or listener.

The issuer authenticates the confidential client and employee first. It resolves
the current right independently. The resource consumes a credential exactly
once, before opening stock. The witness loads a committed observation by
attempt from the source ledger. None of these objects are bearer credentials.
See docs/prytaneia/inventory-interop.md for the required transaction boundaries.
"""

from dataclasses import asdict, dataclass
import re
from urllib.parse import parse_qsl

from central import encode, ident, integer
import office_supply as supply
import office_portfolio as portfolio
from office_availability import (
    PREVIEW_PATH,
    inspect_preview,
    preview_arguments,
    stock_through as stock_through,
)
from office_files import finite, sha
from office_https import origin
from office_read_port import ACCESS, EXCHANGE, SCOPES
from office_wedrive import digest, read_json


SCOPE = SCOPES[("inventory", "inventory/availability/preview")]


def _require(condition):
    if not condition:
        raise PermissionError("Unconfirmed inventory read")


def read_form(raw):
    """Parse a bounded Office form after client authentication, before binding.

    The Office client sends UTF-8 via application/x-www-form-urlencoded.
    Reject empty, duplicate and malformed fields before reducing to a dict.
    Never include the form or its access token in an error.
    """
    _require(type(raw) is bytes and 0 < len(raw) <= 32768)
    _require(not re.search(rb"%(?![a-fA-F0-9]{2})", raw))
    try:
        pairs = parse_qsl(
            raw.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
            max_num_fields=7,
        )
    except ValueError:
        raise PermissionError("Malformed inventory form") from None
    fields = dict(pairs)
    _require(fields and len(fields) == len(pairs))
    _require(all(k and v and k.isprintable() and v.isprintable() for k, v in pairs))
    return fields


def _challenge(value):
    _require(type(value) is str and re.fullmatch(r"[a-f0-9]{32}", value))
    return value


@dataclass(frozen=True, repr=False)
class Authority:
    """Owner-resolved right for exactly one approved query, never from the form.

    generation must change on a company switch, revocation or regrant, even
    when the same subject and access are subsequently restored. expires is an
    absolute upper bound. Fail closed if a current record cannot be obtained.
    """

    resource: str
    session: str
    subject: str
    company: str
    team: str
    document: str
    purpose: str
    staff_revision: int
    arguments_sha256: str
    generation: str
    expires: float
    delivery_sha256: str | None = None
    joint: bool = False

    def fingerprint(self):
        origin(self.resource)
        digest(self.session)
        digest(self.arguments_sha256)
        digest(self.generation)
        for value in (
            self.subject,
            self.company,
            self.team,
            self.document,
            self.purpose,
        ):
            ident(value)
        integer(self.staff_revision, 1)
        finite(self.expires)
        rights = asdict(self)
        _require(
            type(self.joint) is bool
            and (not self.joint or self.delivery_sha256 is not None)
        )
        if not self.joint:
            del rights["joint"]
        if self.delivery_sha256 is None:
            del rights["delivery_sha256"]  # Preserve the original read-only binding.
        else:
            digest(self.delivery_sha256)
        return sha(encode(["inventory.right.v1", rights]).encode())


@dataclass(frozen=True, repr=False)
class Permit:
    """Trusted server record. The host supplies its own atomic one-use store."""

    right: str
    resource: str
    session: str
    attempt: str
    request_sha256: str
    arguments_sha256: str
    inventory_scope: str
    issued: float
    lifetime: int
    group_sha256: str | None = None
    approval_sha256: str | None = None
    delivery_sha256: str | None = None
    joint: bool = False
    schedule: bool = False

    @property
    def expires(self):
        return self.issued + self.lifetime

    def _live(self, current, now, group):
        _require(
            type(current) is Authority
            and self.right == current.fingerprint()
            and self.delivery_sha256 == current.delivery_sha256
            and self.joint is current.joint
            and (group is None or type(group) is GroupRight)
            and self.schedule is (group is not None and group.schedule)
            and not (self.schedule and self.joint)
            and (self.delivery_sha256 is None or group is None)
            and self.session == current.session
            and self.resource == current.resource
            and self.arguments_sha256 == current.arguments_sha256
            and integer(self.lifetime, 1) <= 60
        )
        _require(0 <= finite(self.issued) <= finite(now) < self.expires)
        _require(self.expires <= current.expires)
        _require(
            (self.group_sha256, self.approval_sha256)
            == _group_pins(group, self.right, self.inventory_scope)
        )

    def claims(self):
        """The authenticated issuer must add the opaque single-use access token."""
        scope = supply.SCOPE if self.joint else SCOPE
        return dict(
            resource=self.resource,
            session=self.session,
            attempt=self.attempt,
            request_sha256=self.request_sha256,
            token_type="Bearer",
            issued_token_type=ACCESS,
            expires_in=self.lifetime,
            scope=portfolio.SCOPE if self.schedule else scope,
            **({"group_sha256": self.group_sha256} if self.group_sha256 else {}),
            **(
                {"delivery_sha256": self.delivery_sha256}
                if self.delivery_sha256
                else {}
            ),
        )

    def question(self, current, method, path, body, *, now, group=None):
        """Call after irrevocably claiming the ticket and before reading stock."""
        self._live(current, now, group)
        _require(method == "POST" and path == PREVIEW_PATH)
        data = preview_arguments(body)
        _require(
            data["company_code"] == current.company
            and sha(body) == self.arguments_sha256
        )
        return data

    def observe(
        self, current, question, answer, *, now, revision, valid_until, group=None
    ):
        """The owner commits this digest and business revision in one snapshot."""
        self.question(current, "POST", PREVIEW_PATH, question, now=now, group=group)
        if group is not None:
            _require(group.revision == revision)
        integer(revision, 1)
        _require(now < finite(valid_until) <= self.expires)
        inspect_preview(question, answer)
        return Observation(self, revision, sha(answer), now, valid_until)


@dataclass(frozen=True, repr=False)
class GroupRight:
    """Optional exact group consent from the owner, never from an HTTP form.

    Resolve in the same transaction as the observation. The balance identifies
    one unallocated inventory snapshot under one visibility policy. The demand
    identifies an outstanding business line, not a document, login or read.
    Revoke the underlying handle on any change to demand, supply or consent.
    """

    right: str
    inventory_scope: str
    revision: int
    group_sha256: str
    balance_sha256: str
    demand_sha256: str
    schedule: bool = False


def _group_pins(group, right, scope):
    if group is None:
        return None, None
    _require(
        type(group) is GroupRight
        and group.right == right
        and group.inventory_scope == scope
    )
    integer(group.revision, 1)
    digest(group.balance_sha256)
    digest(group.demand_sha256)
    _require(type(group.schedule) is bool)
    body = asdict(group)
    if not group.schedule:
        del body["schedule"]
    return digest(group.group_sha256), sha(
        encode(["inventory.approval.v1", body]).encode()
    )


@dataclass(frozen=True, repr=False)
class Observation:
    permit: Permit
    revision: int
    response_sha256: str
    recorded: float
    valid_until: float

    def proof(self, current, fields, *, now, current_revision, group=None, plan=None):
        """For an independently authenticated verifier using the owner's record."""
        p = self.permit
        p._live(current, now, group)
        _require(p.issued <= finite(self.recorded) <= now)
        _require(now < finite(self.valid_until) <= p.expires)
        _require(integer(current_revision, 1) == integer(self.revision, 1))
        _require(type(fields) is dict)
        expected = dict(
            session=p.session,
            attempt=p.attempt,
            request_sha256=p.request_sha256,
            arguments_sha256=p.arguments_sha256,
            resource=p.resource,
            challenge=_challenge(fields.get("challenge")),
        )
        if p.delivery_sha256 is not None:
            expected["delivery_sha256"] = p.delivery_sha256
        sharing = {}
        if p.joint:
            _require(
                type(plan) is dict
                and plan.get("schema") == supply.MODE
                and plan.get("document") == current.document
                and plan.get("company") == current.company
                and integer(plan.get("revision"), 1) == self.revision
                and len(encode(plan).encode()) <= 12288
            )
            sharing["supply"] = plan
        elif p.schedule:
            _require(
                type(plan) is dict and len(encode(plan).encode()) <= portfolio.MAX_BYTES
            )
            try:
                demands = portfolio.envelope(plan, current.company, self.revision)
                _require(group.demand_sha256 in demands)
            except (ValueError, TypeError, KeyError, ArithmeticError):
                raise PermissionError("Invalid scheduled orders") from None
            sharing["supply"] = plan
        else:
            _require(plan is None)
        if group is not None:
            _require(group.revision == self.revision)
            expected["group_sha256"] = digest(group.group_sha256)
            sharing.update(
                balance_sha256=digest(group.balance_sha256),
                demand_sha256=digest(group.demand_sha256),
            )
        _require(expected == fields)
        return dict(
            **expected,
            **sharing,
            response_sha256=digest(self.response_sha256),
            revision=self.revision,
            valid_until=self.valid_until,
        )


def bind(current, fields, *, now, group_for=None):
    """Bind an authenticated exchange *after* verifying its subject_token.

    Pass exactly the six remaining form fields with duplicates rejected by
    the HTTP parser. The withdrawal handle permits invalidation only.
    If configured, group_for(handle) resolves an existing GroupRight or None
    from the issuer's own ledger in the transaction that creates the permit.
    """
    _require(type(current) is Authority and type(fields) is dict)
    fingerprint = current.fingerprint()
    requested = fields.get("scope")
    scheduling = requested == portfolio.SCOPE
    _require(not scheduling or current.delivery_sha256 is None)
    raw = fields.get("prytaneia_read")
    _require(type(raw) is str and raw.isascii() and len(raw) <= 4096)
    _require(
        fields
        == dict(
            scope=portfolio.SCOPE
            if scheduling
            else supply.SCOPE
            if current.joint
            else SCOPE,
            grant_type=EXCHANGE,
            resource=current.resource,
            requested_token_type=ACCESS,
            subject_token_type=ACCESS,
            prytaneia_read=raw,
        )
    )
    context = read_json(raw.encode(), 4096)
    withdrawal = context.get("withdraw")
    _require(type(withdrawal) is dict)
    scope = ident(withdrawal.get("inventory_scope"))
    attempt = _challenge(context.get("attempt"))
    request = digest(context.get("request_sha256"))
    until = finite(context.get("until"))
    expected = dict(
        provider="inventory",
        withdraw=dict(inventory_scope=scope),
        session=current.session,
        attempt=attempt,
        request_sha256=request,
        arguments_sha256=current.arguments_sha256,
        staff_revision=current.staff_revision,
        subject=current.subject,
        company=current.company,
        team=current.team,
        purpose=current.purpose,
        document=current.document,
        until=until,
    )
    if current.delivery_sha256 is not None:
        _require("group_sha256" not in context)
        expected["delivery_sha256"] = digest(current.delivery_sha256)
    if "group_sha256" in context:
        expected["group_sha256"] = digest(context["group_sha256"])
    # Byte comparison also distinguishes a boolean or 1.0 from revision 1.
    _require(encode(expected) == raw)
    limit = min(current.expires, until)
    _require(0 <= finite(now) < limit)
    lifetime = int(min(60, limit - now))
    _require(lifetime > 0 and now < now + lifetime <= limit)
    group = group_for(scope) if group_for is not None else None
    group_pin, approval = _group_pins(group, fingerprint, scope)
    _require(expected.get("group_sha256") == group_pin)
    _require(scheduling is (group is not None and group.schedule))
    return Permit(
        fingerprint,
        current.resource,
        current.session,
        attempt,
        request,
        current.arguments_sha256,
        scope,
        now,
        lifetime,
        group_pin,
        approval,
        current.delivery_sha256,
        current.joint,
        scheduling,
    )
