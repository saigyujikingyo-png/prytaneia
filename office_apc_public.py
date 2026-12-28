"""One published, read-only document per audience, solely for the offline APC lab.

The authority, tokenizer and clock belong to the host. No cache key or boundary
is parsed from a request. Mixed evidence, a read, or a calculation stays private.
"""

from __future__ import annotations

import hmac
import math
import re
import secrets
import threading
import time
import weakref
from dataclasses import dataclass, field, replace
from typing import Callable

from inference import data_json
from office_apc import Assignment, Lease, Profile, _text, digest
from office_codex import CodexChat, Evidence
from office_hestia import instructions
from office_models import ProfileChat

POLICY = "qualified-evidence-v1"


def short_note(document):
    """Only compact prose is a candidate for reordering in the offline lab.

    Never move a long document or tabular content ahead of the question.
    The selection sees only authorized evidence, never the task or expected answer.
    """
    if type(document) is not str or not document.strip():
        return False
    return (
        len(document.encode("utf-8")) <= 512
        and len(document.splitlines()) <= 4
        and all(c not in document for c in ("\t", "|", "="))
    )


def view_for(document, question, *, first):
    e = Evidence(
        dict(
            question=question,
            topics=["document"],
            facts=[dict(topic="document", text=document)],
        )
    )
    e.perform(e.propose('{"read":[1]}'))
    system, view = e.prompt()
    if not first:
        return view
    candidate = dict(evidence=view["evidence"])
    candidate.update(
        (k, v) for k, v in view.items() if k not in ("question", "evidence")
    )
    candidate["question"] = question
    if system != instructions(candidate):
        raise ValueError("changed instruction")
    return candidate


def answer_body(view, *, measure):
    client = ProfileChat("http://127.0.0.1:1/v1", "glimmer")
    body = CodexChat._request_body(
        client, dict(system=instructions(view), view=view), None
    )
    if measure:
        body.update(return_token_ids=True, stream_options=dict(include_usage=True))
    return body


@dataclass(frozen=True)
class Bulletin:
    company: str
    audience: str
    purpose: str
    number: str
    revision: int
    acl_epoch: int
    members: frozenset[str]
    text: str = field(repr=False)
    deadline: float
    state: str = "published-document"

    def __post_init__(self):
        for v in (self.company, self.audience, self.purpose, self.number):
            _text(v)
        if type(self.members) is not frozenset or not self.members:
            raise ValueError("empty grant")
        for a in self.members:
            _text(a)
        if (
            self.state != "published-document"
            or type(self.text) is not str
            or not self.text.strip()
            or len(self.text) > 32768
            or "\0" in self.text
            or type(self.deadline) not in (float, int)
            or not math.isfinite(self.deadline)
            or any(type(i) is not int or i < 1 for i in (self.revision, self.acl_epoch))
        ):
            raise ValueError("invalid publication")

    @property
    def audience_key(self):
        return self.company, self.audience, self.purpose, self.number

    def authorizes(self, s, now):
        return (
            type(s) is Assignment
            and (s.company, s.audience, s.purpose, s.acl_epoch)
            == (self.company, self.audience, self.purpose, self.acl_epoch)
            and s.actor in self.members
            and now < self.deadline
        )


@dataclass(frozen=True)
class TokenProof:
    """Identity of the actual full template, never just the raw user JSON."""

    full: str
    length: int
    public_end: int

    def __post_init__(self):
        if (
            not re.fullmatch("[0-9a-f]{64}", self.full)
            or type(self.length) is not int
            or type(self.public_end) is not int
            or not 0 < self.public_end < self.length <= 294912
        ):
            raise ValueError("invalid token measurement")


@dataclass(frozen=True)
class Span:
    domain: str
    assignment: Assignment
    profile: Profile
    body: str
    tokens: TokenProof
    authorized: Callable[[], bool] = field(repr=False, compare=False)

    def confirm(self, lease, body_hash):
        if (
            lease.scope != self.assignment
            or lease.profile != self.profile
            or not hmac.compare_digest(self.body, body_hash)
            or type(self.tokens) is not TokenProof
            or not re.fullmatch("[0-9a-f]{64}", self.domain)
            or self.authorized() is not True
        ):
            raise PermissionError("outdated, altered or unauthorized prefix")


class Editions:
    """Standalone simulation of an issuer. Host supplies immutable, published records only."""

    def __init__(self, measure_tokens, clock=time.monotonic):
        if not callable(measure_tokens):
            raise TypeError("need trusted tokenizer")
        self._measure = measure_tokens
        self._issued = weakref.WeakValueDictionary()
        self._lock = threading.Lock()
        self._clock = clock
        self._rows = {}
        self._latest = {}

    def publish(self, row):
        if type(row) is not Bulletin or self._clock() >= row.deadline:
            raise PermissionError("document is not available")
        key = row.audience_key
        with self._lock:
            old = self._latest.get(key)
            if old and (
                row.acl_epoch < old.acl_epoch
                or row.revision < old.revision
                or (row.revision == old.revision and row.text != old.text)
                or (
                    row.acl_epoch == old.acl_epoch
                    and (
                        row.revision == old.revision
                        or row.members != old.members
                        or key not in self._rows
                    )
                )
            ):
                raise PermissionError("stale publication or audience")
            self._latest[key] = row
            # Refresh the domain on every publication, including identical bytes.
            self._rows[key] = (row, secrets.token_hex(32))

    def revoke(self, row):
        with self._lock:
            if self._rows.get(row.audience_key, (None, None))[0] is not row:
                raise PermissionError("stale withdrawal")
            self._rows.pop(row.audience_key)

    def check(self, lease, body_hash):
        span = lease.shared
        with self._lock:
            if type(span) is not Span or self._issued.get(id(span)) is not span:
                raise PermissionError("foreign grant")
        span.confirm(lease, body_hash)

    def authorize(self, lease, row, view, *, first=True, measure=True):
        if (
            type(lease) is not Lease
            or lease.shared is not None
            or type(row) is not Bulletin
        ):
            raise PermissionError("missing host proof")
        lease.check()
        with self._lock:
            current = self._rows.get(row.audience_key)
            if (
                not current
                or current[0] is not row
                or not row.authorizes(lease.scope, self._clock())
            ):
                raise PermissionError("no shared evidence")
            epoch = current[1]
        if (
            type(view) is not dict
            or type(view.get("question")) is not str
            or not view["question"].strip()
        ):
            raise PermissionError("missing private question")
        expected = view_for(row.text, view["question"], first=first)
        if (
            data_json(view) != data_json(expected)
            or type(first) is not bool
            or type(measure) is not bool
        ):
            raise PermissionError("ineligible evidence or layout")
        wire = answer_body(expected, measure=measure)
        domain = digest(
            [
                POLICY,
                first,
                row.audience_key,
                row.revision,
                row.acl_epoch,
                epoch,
                vars(lease.profile),
            ]
        )

        def active():
            with self._lock:
                return self._rows.get(row.audience_key) == (
                    row,
                    epoch,
                ) and row.authorizes(lease.scope, self._clock())

        tokens = self._measure(wire, lease.profile)
        span = Span(domain, lease.scope, lease.profile, digest(wire), tokens, active)
        with self._lock:
            self._issued[id(span)] = span
        new = replace(lease, shared=span)
        self.check(new, digest(wire))
        return new
