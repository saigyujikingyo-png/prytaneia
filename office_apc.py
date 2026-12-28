"""Synthetic host-side admissions for the Glimmer cache experiment.

No HTTP handler mints authority. The host resolves an opaque handle against the
live assignment on each model call. The adapter, never a caller's JSON, builds
the request. Only a short-lived, single-use reference crosses the loopback hop.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256

from office_models import GLIMMER


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode("ascii")).hexdigest()


def _text(value):
    if type(value) is not str or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,254}", value
    ):
        raise ValueError("invalid host scope")
    return value


@dataclass(frozen=True)
class Profile:
    model: str
    tokenizer: str
    template: str
    policy: str
    adapter: str
    layout: str

    def __post_init__(self):
        for v in vars(self).values():
            _text(v)


@dataclass(frozen=True)
class Assignment:
    company: str
    audience: str
    actor: str
    task: str
    acl_epoch: int
    purpose: str

    def __post_init__(self):
        for v in (self.company, self.audience, self.actor, self.task, self.purpose):
            _text(v)
        if type(self.acl_epoch) is not int or self.acl_epoch < 1:
            raise ValueError("missing authority generation")


@dataclass(frozen=True)
class Lease:
    scope: Assignment
    profile: Profile
    current: Callable[[], bool]
    shared: object | None = None

    def check(self):
        if (
            type(self.scope) is not Assignment
            or type(self.profile) is not Profile
            or not callable(self.current)
            or self.current() is not True
        ):
            raise PermissionError("no current task")
        if self.shared is not None and self.shared.authorized() is not True:
            raise PermissionError("expired publication")


@dataclass(frozen=True)
class Admission:
    issued: float
    lease: Lease
    body_hash: str
    private: str
    trace: str
    protect: bool
    public: str | None = None


class Host:
    """One private host instance per engine generation. No persistence or refresh."""

    def __init__(self, *, clock=time.monotonic):
        self._key = secrets.token_bytes(32)
        self._clock = clock
        self._lock = threading.Lock()
        self._pending = {}
        self._live = True
        self._revoked = set()
        self._branches = {}
        self._discard = None
        self._editions = None

    def bind_public(self, editions):
        from office_apc_public import Editions

        with self._lock:
            if (
                type(editions) is not Editions
                or self._editions is not None
                or not self._live
            ):
                raise PermissionError("one publisher per generation")
            self._editions = editions

    def bind_discard(self, release):
        with self._lock:
            if self._discard is not None or not callable(release):
                raise PermissionError("one scheduler per engine")
            self._discard = release

    def _derive(self, lease, *, root=False):
        if (
            type(lease) is not Lease
            or type(lease.scope) is not Assignment
            or type(lease.profile) is not Profile
        ):
            raise PermissionError("missing host assignment")
        fields = ["hestia-apc-1", vars(lease.profile), vars(lease.scope)]
        if not root and lease.shared is not None:
            fields.append(lease.shared.domain)
        context = digest(fields)
        return hmac.digest(self._key, context.encode(), "sha256").hex()

    def retire(self, lease):
        # Revoke even when the old assignment can no longer be resolved.
        root = self._derive(lease, root=True)
        with self._lock:
            if not self._live or root in self._revoked:
                return
            affected = self._branches.pop(root, set())
            affected.add(root)
            self._revoked.update(affected)
            for token, item in tuple(self._pending.items()):
                if item.private in affected:
                    del self._pending[token]
            discard = self._discard
        if discard:
            for private in sorted(affected):
                discard(private)

    def ensure(self, private):
        with self._lock:
            if not self._live or private in self._revoked:
                raise PermissionError("retired scope")

    def partition(self, lease):
        if type(lease) is Lease and lease.shared is not None:
            if self._editions is None:
                raise PermissionError("public sharing disabled")
            self._editions.check(lease, lease.shared.body)
        private = self._derive(lease)
        lease.check()
        root = self._derive(lease, root=True)
        with self._lock:
            if not self._live or root in self._revoked or private in self._revoked:
                raise PermissionError("retired assignment")
            if private != root:
                self._branches.setdefault(root, set()).add(private)
            return private

    def close(self):
        with self._lock:
            self._live = False
            self._pending.clear()

    def _expire(self):
        now = self._clock()
        for ticket, record in tuple(self._pending.items()):
            if not 0 <= now - record.issued < 10:
                self._pending.pop(ticket)

    def issue(self, lease, body, *, protect=False):
        if (
            type(lease) is not Lease
            or type(body) is not dict
            or type(protect) is not bool
            or body.get("model") != GLIMMER.served
            or body.get("stream") is not True
            or type(body.get("messages")) is not list
            or not body["messages"]
            or not _permitted(lease, body)
        ):
            raise PermissionError("only a host-built Glimmer request can be admitted")
        private = self.partition(lease)
        public = None
        body_hash = digest(body)
        if lease.shared is not None:
            self._editions.check(lease, body_hash)
            public = hmac.digest(
                self._key, ("published-v1:" + lease.shared.domain).encode(), "sha256"
            ).hex()
        token = secrets.token_hex(24)
        record = Admission(
            self._clock(),
            lease,
            body_hash,
            private,
            secrets.token_hex(12),
            protect,
            public,
        )
        with self._lock:
            self._expire()
            if not self._live or private in self._revoked or len(self._pending) >= 128:
                raise PermissionError("closed or busy")
            self._pending[token] = record
        return dict(body, cache_salt=token), record.trace

    def redeem(self, ticket, body_hash):
        if type(ticket) is not str or not re.fullmatch("[0-9a-f]{48}", ticket):
            raise PermissionError("invalid admission")
        with self._lock:
            self._expire()
            item = self._pending.pop(ticket, None)
        if not item or not hmac.compare_digest(item.body_hash, body_hash):
            raise PermissionError("stale, reused or changed request")
        item.lease.check()
        if item.public is not None:
            self._editions.check(item.lease, body_hash)
        self.ensure(item.private)
        return item


def _permitted(lease, body):
    extra = body.keys() - ALLOWED
    if not extra:
        return True
    # Closed QA dialogue. Exactly the reviewed synthetic hestia_read([1])
    # declaration (including choice and parallel policy). No other tools and
    # never a shared prefix, even for another assignment of the same operator.
    return (
        extra == {"tools", "tool_choice", "parallel_tool_calls"}
        and lease.shared is None
        and lease.profile.adapter == "qa-dialogue-v1"
        and lease.scope.purpose == "qa"
        and digest({key: body[key] for key in extra})
        == "74154e1bf7fb82d8d56e29c968a8820f0a241e81832e8c7c158103144b5332bc"
    )


ALLOWED = frozenset(
    (
        "model",
        "messages",
        "stream",
        "temperature",
        "max_completion_tokens",
        "add_generation_prompt",
        "continue_final_message",
        "chat_template_kwargs",
        "skip_special_tokens",
        "response_format",
        "return_token_ids",
        "stream_options",
    )
)


class Bound:
    """Add to a reviewed ProfileChat subclass. A nested Codex turn retains its host lease."""

    def bind_host(self, host, resolve):
        self._apc_host = host
        self._apc_resolve = resolve
        self._apc_call = ContextVar("glimmer-admission")
        return self

    @contextmanager
    def assignment(self, lease, protect=False, observe=None):
        private = self._apc_host.partition(lease)
        token = self._apc_call.set((lease, protect, observe))
        try:
            yield
            lease.check()
            self._apc_host.ensure(private)
        finally:
            self._apc_call.reset(token)

    def _request_body(self, run, measure):
        binding = self._apc_call.get(None)
        if binding is None:
            raise PermissionError("missing host assignment")
        lease, protect, observe = binding
        body = super()._request_body(run, measure)
        body, trace = self._apc_host.issue(lease, body, protect=protect)
        if observe:
            observe(trace)
        return body

    def generate(self, run, current, **kwargs):
        if not hasattr(self, "_apc_call"):
            raise PermissionError("host not bound")
        lease, protect, observe = self._apc_resolve(run)

        private = self._apc_host.partition(lease)

        def checked():
            lease.check()
            self._apc_host.ensure(private)
            return current() is True

        with self.assignment(lease, protect, observe):
            if not checked():
                raise PermissionError("stale task")
            result = super().generate(run, checked, **kwargs)
            if not checked():
                raise PermissionError("stale delivery")
            return result


def ceiling(old, new, equal, *, block, shared=False):
    """Optimistic complete-page bound only. The native groups may match less."""
    if (
        type(equal) is not int
        or equal < 0
        or type(block) is not int
        or block < 1
        or type(shared) is not bool
    ):
        raise ValueError("invalid boundary")
    for item in (old, new):
        if type(item) is not dict:
            raise ValueError("unknown snapshot")
        for field in ("company", "scope", "profile", "actor", "task"):
            _text(item[field])
        for field in ("engine_epoch", "acl_epoch", "tokens", "public_end"):
            if type(item[field]) is not int or item[field] < int(field != "public_end"):
                raise ValueError("invalid snapshot")
        if item["public_end"] > item["tokens"]:
            raise ValueError("public span outside prompt")
    if any(
        old[k] != new[k]
        for k in ("engine_epoch", "profile", "company", "scope", "acl_epoch")
    ):
        return 0
    common = min(equal, old["tokens"], new["tokens"] - 1)
    if any(old[k] != new[k] for k in ("actor", "task")):
        if not shared:
            return 0
        common = min(common, old["public_end"], new["public_end"])
    return common // block * block
