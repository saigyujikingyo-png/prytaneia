"""Synthetic purpose-specific projections of reviewed, published Office records.

The fixture owner grants exact uses after publication. The observer only reads.
All references and routing metadata stay local. An index never proves a value.
"""

from dataclasses import dataclass
import json
import math
import re

from central import Obsolete, Rejected, ident
from office_files import sha
from office_library import digest
from office_records import _parse
from office_workflow import active

PURPOSE = "packaging"
USE = "lab.pack.use.v1"
HOST = "lab.attention.v1"
LIMIT = 64
KINDS = {
    "pack_order": ("task", "material", "name", "unit", "units", "need_day"),
    "stock": ("material", "name", "unit", "available"),
    "supply": ("material", "name", "unit", "eta_day"),
    "schedule": ("task", "need_day", "unit"),
    "edit": ("field",),
}
OPTIONAL = {"pack_order": {"note", "condition"}, "schedule": {"note"}}
NUMBERS = frozenset(("units", "available", "need_day", "eta_day"))
UNITS = frozenset(("件", "kg", "g", "t", "箱", "袋", "桶", "L"))


@dataclass(frozen=True)
class Scope:
    actor: str
    company: str
    purpose: str = PURPOSE

    @property
    def team(self):
        return self.company + "-" + self.purpose


@dataclass(frozen=True)
class Event:
    scope: Scope
    generation: tuple
    doc: str
    version: str
    revision: int
    kind: str
    happened: int
    known: int
    published: float
    until: float
    parent: str | None
    task: str | None
    material: str | None
    urgent: bool

    @property
    def token(self):
        return digest([self.doc, self.version, self.generation])


class Incomplete(Exception):
    """Do not equate an incomplete read, withheld candidate or overflow with safety."""


def fields(kind, data):
    """Bound and type the exact public field set before it may enter a prompt."""
    obj = _parse(data)
    if not obj or kind not in KINDS or obj["id"] != kind:
        raise Incomplete
    raw = obj["fields"]
    required = set(KINDS[kind])
    if not required <= set(raw) <= required | OPTIONAL.get(kind, set()):
        raise Incomplete
    result = {}
    for name, value in raw.items():
        if len(value) > 160 or not value.isprintable():
            raise Incomplete
        if name in NUMBERS:
            if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})", value):
                raise Incomplete
            value = int(value)
            if (name.endswith("_day") and value > 730) or (
                name == "units" and not value
            ):
                raise Incomplete
        elif name in ("task", "material"):
            ident(value)
        elif name == "unit" and value not in UNITS:
            raise Incomplete
        elif name == "field" and value != "print_note":
            raise Incomplete
        result[name] = value
    return result


def index(data):
    return tuple(
        digest([name, data[name]]) if name in data else None
        for name in ("task", "material")
    )


def projections(a, scope):
    """Caller holds the Office condition on a committed state. No blob reads here."""
    if (
        scope.purpose != PURPOSE
        or not active(a, scope.actor)
        or a.stopping
        or a.db.in_transaction
        or a._session_check.get() is not None
    ):
        return ()
    state = a.staff.state(scope.actor)
    if not state or not state["active"] or not a._in_team(scope.actor, scope.team):
        return ()
    stamp = (state["revision"], a._route_epoch(scope.actor, scope.team))
    now = a.now()
    # The release inventory is private to the original operator, not an
    # observer-owned copy. Hidden rows cannot affect a limit, order or count.
    rows = a.db.execute(
        """SELECT d.id, d.epoch, v.id AS version, v.created, v.parent, r.reply
           FROM docs d JOIN versions v ON d.head=v.id AND d.id=v.doc AND v.kind='published'
           JOIN versions s ON s.id=v.source AND s.doc=d.id AND s.kind='draft'
           JOIN reviews q ON q.draft=s.id AND q.actor=v.author
           JOIN receipts r ON r.actor='local-operator' AND r.op=? AND r.nonce=v.id
           WHERE d.project=? AND v.created<=? AND s.author!=v.author
             AND json_extract(r.reply, '$.purpose')=?
             AND json_extract(r.reply, '$.scope')='shared'
             AND json_extract(r.reply, '$.known')<=?
             AND json_extract(r.reply, '$.happened')<=?
             AND json_extract(r.reply, '$.expires')>?
             AND EXISTS (SELECT 1 FROM json_each(r.reply,'$.readers') WHERE value=?)
           ORDER BY v.rowid""",
        (USE, scope.company, now, scope.purpose, now, now, now, scope.actor),
    )
    result = []
    for row in rows:
        try:
            deadline = a.need(scope.actor, row["id"], "discover", "read")
        except Rejected:
            continue
        p = json.loads(row["reply"])
        if (
            p["kind"] not in KINDS
            or p["doc"] != row["id"]
            or p["company"] != scope.company
            or p["version"] != row["version"]
            or p["published"] != row["created"]
            or type(p["urgent"]) is not bool
            or p["published"] > p["known"]
            or not all(math.isfinite(p[k]) for k in ("known", "happened", "expires"))
        ):
            raise Incomplete
        result.append(
            Event(
                scope,
                stamp + (row["epoch"], digest(p["readers"])),
                row["id"],
                row["version"],
                p["revision"],
                p["kind"],
                p["happened"],
                p["known"],
                row["created"],
                min(deadline, p["expires"]),
                row["parent"],
                p["task"],
                p["material"],
                p["urgent"],
            )
        )
        if len(result) > LIMIT:
            raise Incomplete
    return tuple(result)


def next_activation(a, scopes):
    """Wake on a delayed release becoming knowable even without a new write."""
    wake = a._presence.boundary()
    now = a.now()
    for scope in scopes:
        if not a._in_team(scope.actor, scope.team):
            continue
        rows = a.db.execute(
            """SELECT d.id, max(json_extract(r.reply,'$.known'),
                                json_extract(r.reply,'$.happened')) AS ready
               FROM docs d JOIN receipts r ON r.actor='local-operator'
               AND r.op=? AND r.nonce=d.head
               WHERE d.project=? AND json_extract(r.reply,'$.purpose')=?
               AND json_extract(r.reply,'$.scope')='shared'
               AND ready>? AND ready<json_extract(r.reply,'$.expires')
               AND EXISTS(SELECT 1 FROM json_each(r.reply,'$.readers') WHERE value=?)""",
            (USE, scope.company, scope.purpose, now, scope.actor),
        )
        for doc, ready in rows:
            if a.allowed(scope.actor, doc, "read") and a.allowed(
                scope.actor, doc, "discover"
            ):
                wake = min(wake, ready)
        for event in projections(a, scope):
            wake = min(wake, event.until)
    return wake


def read(a, event):
    """Authorization encloses the unlocked immutable object read."""
    with a.cv:
        if event not in projections(a, event.scope):
            raise Obsolete("Superseded use")
        v = a.version(event.scope.actor, event.doc, event.version)
    raw = a.read(event.scope.actor, event.doc, event.version, max_bytes=4096)
    if sha(raw) != v["blob"]:
        raise Incomplete
    values = fields(event.kind, raw)
    if index(values) != (event.task, event.material):
        raise Incomplete
    with a.cv:
        if event not in projections(a, event.scope):
            raise Obsolete("Superseded use")
    return values


HISTORY = "lab.pack.precedent.v1"


def precedent(a, order):
    """Resolve only a separately approved, independently confirmed earlier case.

    No automatic use of the viewer's entire organization memory. An operator
    receipt pins both sides of the existing Office precedents relationship.
    """
    from office_library import _receipt
    from office_memory import precedents
    from office_workflow import visible

    scope = order.scope
    with a.cv:
        if order not in projections(a, scope):
            raise Obsolete("Expired order")
        permit = _receipt(a, "local-operator", HISTORY, order.version)
        if (
            not permit
            or permit["actor"] != scope.actor
            or permit["purpose"] != scope.purpose
            or permit["generation"] != list(order.generation)
            or not permit["known"] <= a.now() < permit["until"]
        ):
            return None
        memory = visible(a, scope.actor, shared_only=True).get("memory", {})
        if memory.get("limited"):
            return None
        rows = memory.get("records", [])
        hints = precedents(rows)
        by_id = {r["id"]: r for r in rows}
        old, live = by_id.get(permit["previous"]), by_id.get(permit["current"])
        if (
            not live
            or not old
            or hints.get(live["id"]) != old["id"]
            or live["revision"] != permit["current_revision"]
            or old["revision"] != permit["previous_revision"]
            or old["state"] != "confirmed"
            or live["company"] != scope.company
            or old["history"][0]["at"] > order.known
        ):
            return None
        note = live["sources"][0]["note"]
        if (
            note["task"] != "备货"
            or digest(["material", note["subject"]]) != order.material
            or digest(["task", note["shared"]]) != order.task
        ):
            return None
        return digest(permit), old["outcome"]
