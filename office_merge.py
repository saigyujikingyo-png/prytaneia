"""Three-way comparison of submitted records. Publication stays with Files."""

import io

from central import encode, ident
from office_files import fail, sha
from office_records import MAX_RECORD, _parse
from office_storage import DIGEST

RIGHTS = ("discover", "read", "history", "edit")
MAX_STEPS = 32
CREATE = "record.merge.create"


def compare(base, mine, current, intervening):
    """Equal keys only. Also guard a field changed and subsequently put back."""
    changes = {}
    result = current.copy()
    for field, original in base.items():
        left, right = mine[field], current[field]
        if left == original:
            if right != original:
                changes[field] = "current"
        elif left == right:
            changes[field] = "both"
        elif right != original:
            changes[field] = "conflict"
        elif any(version[field] != original for version in intervening):
            changes[field] = "changed_back"
        else:
            changes[field] = "draft"
            result[field] = left
    if {"conflict", "changed_back"} & set(changes.values()):
        return changes, None
    return changes, result


def _snapshot(office, actor, doc, draft):
    """Resolve both parents from the ledger under cv. A caller cannot choose the base."""
    ident(doc)
    ident(draft)
    office.need(actor, doc, *RIGHTS)
    mine = office.version(actor, doc, draft)
    if mine["kind"] != "draft" or mine["author"] != actor:
        fail()
    workspace = mine["source"].startswith("workspace:")
    if workspace:
        basis = office.one(
            "SELECT task,source_signature FROM draft_basis WHERE draft=?", (draft,)
        )
        if not basis or tuple(basis) != (None, None):
            fail(409, "Task-bound drafts require fresh evidence")
    head, epoch = office.one("SELECT head,epoch FROM docs WHERE id=?", (doc,))
    base = mine["parent"]
    if not base or not head or base == head:
        fail(409, "Expected a submitted branch behind the current version")
    chain = []
    cursor = head
    while cursor:
        row = office.version(actor, doc, cursor)
        if row["kind"] != "published" or len(chain) > MAX_STEPS:
            fail(409, "Review the intervening history manually")
        chain.append(row)
        if cursor == base:
            break
        cursor = row["parent"]
    if chain[-1]["id"] != base:
        fail(409, "Missing common published version")
    refs = [(r["id"], r["blob"], r["bytes"]) for r in (mine, *chain)]
    if any(size > MAX_RECORD for _, _, size in refs):
        fail(413, "Record too large for field comparison")
    pin = sha(
        encode(["record.merge.v1", actor, doc, epoch, mine["source"], refs]).encode()
    )
    return dict(doc=doc, draft=draft, base=base, head=head, pin=pin), refs, workspace


def _source(workspace, draft):
    return ("workspace:merge:" if workspace else "merge:") + draft


def recheck(office, actor, doc, draft, pin):
    """Only metadata under the transaction or the HTTP response guard."""
    plan, _, workspace = _snapshot(office, actor, doc, draft)
    if plan["pin"] != pin:
        fail(409, "Version or authority changed. Compare again")
    linked = office.one(
        """SELECT id FROM versions WHERE doc=? AND author=? AND kind='draft'
           AND parent=? AND source=?""",
        (doc, actor, plan["head"], _source(workspace, draft)),
    )
    candidate = office.version(actor, doc, linked[0]) if linked else None
    return workspace, candidate


def _read(office, refs):
    records = []
    for _, digest, size in refs:
        with office.store.verified(digest, size) as chunks:
            record = _parse(b"".join(chunks))
        if record is None:
            fail(409, "Expected a closed structured record")
        if records and (
            record["id"] != records[0]["id"]
            or record["fields"].keys() != records[0]["fields"].keys()
        ):
            fail(409, "Record identity or fields changed")
        records.append(record)
    mine, current, *middle, base = [item["fields"] for item in records]
    changes, fields = compare(base, mine, current, middle)
    if fields is None:
        return "conflict", changes, None
    if fields == current:
        return "already_current", changes, None
    data = encode(dict(records[0], fields=fields)).encode()
    if len(data) > MAX_RECORD:
        fail(413, "Combined record exceeds the size limit")
    return "ready", changes, data


def preview(office, actor, doc, draft):
    with office.cv:
        plan, refs, _ = _snapshot(office, actor, doc, draft)
    state, changes, data = _read(office, refs)
    with office.cv:
        _, candidate = recheck(office, actor, doc, draft, plan["pin"])
        if candidate is not None:
            if (
                data is None
                or candidate["blob"] != sha(data)
                or candidate["bytes"] != len(data)
            ):
                fail(409, "Inconsistent branch history")
            plan["candidate"] = candidate["id"]
            state = "already_submitted"
    return dict(plan, state=state, changes=changes)


def create(office, actor, doc, draft, pin, nonce):
    """A confirmed plan creates exactly one unreviewed child of the current head."""
    ident(doc)
    ident(draft)
    if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
        fail(400, "Expected the compared plan digest")
    command = [doc, draft, pin]
    with office.cv:
        office.need(actor, doc, *RIGHTS)
        _, old = office._receipt(actor, CREATE, nonce, command)
        if old is not None:
            office.version(actor, doc, old["draft"])
            return old
        plan, refs, _ = _snapshot(office, actor, doc, draft)
        if pin != plan["pin"]:
            fail(409, "Version or authority changed. Compare again")
    _, _, data = _read(office, refs)
    if data is None:
        fail(409, "No conflict-free changes to submit")

    with (
        office.store.stage(io.BytesIO(data)) as staged,
        office._link_staged(staged) as (digest, size),
    ):
        if digest != sha(data) or size != len(data):
            fail(503, "Staged record changed")
        with office.store.verified(digest, size):
            pass
        with office.tx():
            workspace, candidate = recheck(office, actor, doc, draft, pin)

            def save():
                source = _source(workspace, draft)
                if candidate is not None:
                    fail(409, "Branch already submitted for this head")
                origin = dict(task=None, source_signature=None) if workspace else None
                return office._insert_draft(
                    actor, doc, plan["head"], source, digest, size, origin
                )

            return office.remember(actor, CREATE, nonce, command, save)
