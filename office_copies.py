"""Private employee revisions of existing Office library files.

A saved copy is scoped to a person, document, original formal version and
current editor grant. No grant is created. The formal pointer still moves
only through the normal exact-draft review and publish transaction.
"""

import re
from pathlib import PurePosixPath

from central import Rejected, encode
from office_desk import _id
from office_files import fail, sha
from office_storage import Attachment
from office_library import (
    _document,
    _file,
    _meta,
    _state,
    digest,
    exact,
    plain,
    team,
)
from office_merge import compare, MAX_STEPS
from office_records import _parse

LIFETIME = 7 * 86400
MAX_OPEN = 50
TEXT = (".txt", ".md", ".csv", ".tsv")
ACTIVE = """FROM copy_edits p JOIN workspaces w ON p.item=w.id
            JOIN workspace_objects o ON p.item=o.item
            JOIN changes c ON p.saved=c.id
            WHERE p.owner=? AND p.expires>? AND w.expires=p.expires AND w.owner=p.owner
            AND w.source_signature='desk-copy:'||p.audience AND w.task IS NULL
            AND o.blob=p.blob AND o.size=p.size
            AND NOT EXISTS(SELECT 1 FROM copy_edits n WHERE n.previous=p.item)
            AND NOT EXISTS(SELECT 1 FROM copy_submissions s WHERE s.item=p.item)
            AND NOT EXISTS(SELECT 1 FROM copy_ends e WHERE e.item=p.item)"""
SELECT = "SELECT p.*,w.title AS name,c.at AS created " + ACTIVE


def _scope(a, actor, doc):
    d, role = _document(a, actor, doc)
    if role != "editor" or not d["head"]:
        fail()
    a.need(actor, doc, "history", "download", "edit")
    state = a.staff.state(actor)
    if not state or not state["active"]:
        fail()
    return d, digest(
        [
            "copy/1",
            actor,
            doc,
            d["epoch"],
            state["revision"],
            a._route_epoch(actor, team(d["project"], "editor")),
        ]
    )


def _permitted(a, actor, row):
    if row is None:
        fail()
    d, scope = _scope(a, actor, row["doc"])
    if scope != row["audience"]:
        fail()
    a._valid_until(row["expires"])
    return d


def _active(a, actor, item):
    row = a.one(SELECT + " AND p.item=?", (actor, a.now(), _id(item)))
    return _permitted(a, actor, row), row


def _entry(d, row):
    return dict(
        item=row["item"],
        doc=d["id"],
        company=d["project"],
        title=d["title"],
        name=row["name"],
        digest=row["blob"],
        size=row["size"],
        base=row["base"],
        head=d["head"],
        created=row["created"],
        expires=row["expires"],
        behind=row["base"] != d["head"],
    )


def mine(a, actor):
    rows = []
    for row in a.db.execute(SELECT + " ORDER BY p.saved DESC", (actor, a.now())):
        try:
            d = _permitted(a, actor, row)
        except Rejected:
            continue
        rows.append(_entry(d, row))
    return rows


def private_proposal(a, desk, actor, intent):
    exact(intent, "kind", "entries", "previous", "reason", "project", "category")
    entries = intent["entries"]
    if type(entries) is not list or len(entries) != 1:
        fail(400)
    row = entries[0]
    exact(row, "doc", "title", "parent", "source")
    d, scope = _scope(a, actor, row["doc"])
    base = _id(row["parent"])
    v = a.version(actor, d["id"], base)
    if v["kind"] != "published":
        fail(409)
    meta = _meta(a, actor, v)
    if (
        intent["project"] != d["project"]
        or intent["category"] != meta["category"]
        or row["title"] != d["title"]
    ):
        fail(409)
    previous = intent["previous"]
    current = a.one(
        SELECT + " AND p.doc=? AND p.audience=?", (actor, a.now(), d["id"], scope)
    )
    if previous is not None:
        _id(previous)
    if previous != (current["item"] if current else None):
        fail(409, "Continue the latest private edit")
    if not current and len(mine(a, actor)) >= MAX_OPEN:
        fail(429)
    reason = intent["reason"]
    if current:
        _permitted(a, actor, current)
    if current and base != current["base"]:
        if base != d["head"]:
            fail(409)
        reason = plain(reason, 280)
    elif reason is not None:
        fail(400)
    # A user may keep the original basis after another editor publishes.
    # A stale copy still cannot be submitted against the new head.
    incoming = row["source"]
    if type(incoming) is not dict:
        fail(400)
    original = None
    if "draft" in incoming:
        exact(incoming, "draft")
        original = _id(incoming["draft"])
        prior = a.version(actor, d["id"], original)
        if (
            current
            or prior["author"] != actor
            or prior["parent"] != base
            or prior["kind"] != "draft"
            or _state(a, actor, d, prior, "editor")["status"] != "stale"
        ):
            fail(409)
        name = _meta(a, actor, prior)["name"]
        data = Attachment(prior["blob"], prior["bytes"])
        origin = "prior"
    elif "body" in incoming or "file" in incoming:
        name, data, origin, _ = _file(a, desk, actor, incoming, d["project"])
    else:
        fail(400)
    if (
        PurePosixPath(meta["name"]).suffix.casefold()
        != PurePosixPath(name).suffix.casefold()
    ):
        fail(400, "Keep the original file type")
    size = len(data) if isinstance(data, bytes) else data.size
    h = sha(data) if isinstance(data, bytes) else data.digest
    # Charge only the additional bytes. The superseded object leaves this
    # employee's working area atomically, never a team's retained original.
    a._check_workspace(actor, max(0, size - (current["size"] if current else 0)))
    private = dict(
        audience=scope,
        base=base,
        head=d["head"],
        previous=previous,
        reason=reason,
        original=original,
    )
    public = dict(
        name=name,
        title=d["title"],
        submitted=d["title"],
        doc=d["id"],
        parent=base,
        size=size,
        digest=h,
        origin=origin,
        action="private",
    )
    fields = dict(
        company=d["project"],
        category=meta["category"],
        entries=[public],
        previous=previous,
        reason=reason,
        behind=base != d["head"],
    )
    return fields, private, [({**public, "locator": private}, data)]


def save(a, actor, parts):
    row = parts[0][0]
    anchor = row["locator"]
    expires = a.now() + LIFETIME
    item = a._insert_workspace(
        actor,
        row["name"],
        None,
        row["digest"],
        row["size"],
        expires,
        sig="desk-copy:" + anchor["audience"],
    )
    change = a.event("copy-saved", item, actor)
    a.db.execute(
        """INSERT INTO copy_edits(item,owner,doc,base,audience,previous,original,reason,
        blob,size,expires,saved) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            item,
            actor,
            row["doc"],
            anchor["base"],
            anchor["audience"],
            anchor["previous"],
            anchor["original"],
            anchor["reason"],
            row["digest"],
            row["size"],
            expires,
            change,
        ),
    )
    if anchor["previous"]:
        _retire(a, actor, anchor["previous"])
    return dict(item=item, doc=row["doc"], audience=anchor["audience"])


def _retire(a, actor, item):
    # Only unlink the exact private reference. Published files and provenance
    # retain their own independent references. Object collection stays separate.
    r = a.db.execute(
        "DELETE FROM workspaces WHERE id=? AND owner=? AND source_signature LIKE 'desk-copy:%' AND task IS NULL",
        (item, actor),
    )
    if r.rowcount != 1:
        fail(409)


def end_preview(a, actor, intent):
    exact(intent, "kind", "item", "digest", "head", "doc")
    d, row = _active(a, actor, intent["item"])
    if (
        intent["digest"] != row["blob"]
        or intent["head"] != d["head"]
        or intent["doc"] != d["id"]
    ):
        fail(409)
    base = a.version(actor, d["id"], row["base"])
    data = _entry(d, row)
    data.update(origin="working", parent=row["base"])
    return (
        dict(
            company=d["project"],
            category=_meta(a, actor, base)["category"],
            entries=[data],
        ),
        row["audience"],
        [],
    )


def end(a, actor, item):
    d, row = _active(a, actor, item)
    change = a.event("copy-ended", item, actor)
    a.db.execute("INSERT INTO copy_ends VALUES(?,?)", (item, change))
    _retire(a, actor, item)
    return dict(item=item, doc=d["id"], audience=row["audience"])


def acknowledge(a, actor, result):
    d, scope = _scope(a, actor, result["doc"])
    if scope != result["audience"]:
        fail()
    return result["item"]


def original(a, actor, item):
    d, row = _active(a, actor, item)
    return d, row, Attachment(row["blob"], row["size"])


def submission(a, actor, project, destination, source):
    exact(source, "copy", "digest")
    d, row, ref = original(a, actor, source["copy"])
    if (
        d["id"] != destination
        or d["project"] != project
        or source["digest"] != ref.digest
        or row["base"] != d["head"]
    ):
        fail(409, "Compare this copy with the current official file first")
    return row["name"], ref, "working", row["item"]


def submitted(a, actor, item, version):
    change = a.event("copy-submitted", item, actor)
    a.db.execute("INSERT INTO copy_submissions VALUES(?,?,?)", (item, version, change))
    _retire(a, actor, item)


def resolution(a, item):
    # Only the employee's explicit review note can be exposed with a submitted draft.
    # Earlier content, unsent notes, private item IDs and the work history stay private.
    r = a.one(
        """WITH RECURSIVE path(item,previous,reason) AS (
         SELECT item,previous,reason FROM copy_edits WHERE item=?
         UNION ALL SELECT p.item,p.previous,p.reason FROM copy_edits p JOIN path
         ON path.previous=p.item WHERE path.reason IS NULL)
         SELECT reason FROM path WHERE reason IS NOT NULL LIMIT 1""",
        (item,),
    )
    return r[0] if r else None


def _text(a, name, h, n):
    if n > 64000 or not name.lower().endswith(TEXT):
        return None
    with a.store.verified(h, n) as chunks:
        raw = b"".join(chunks)
    try:
        text = raw.decode("utf-8")
        if "\0" not in text:
            return text
    except UnicodeError:
        pass
    return None


def _labelled(doc):
    # Only flat, unique, non-empty "label：value" lines with identical labels,
    # order and formatting. Never infer the meaning of paragraphs or tables.
    fields, shape, normalized = {}, [], set()
    for line in doc.splitlines(keepends=True):
        match = re.fullmatch(
            r"([一-鿿A-Za-z][一-鿿A-Za-z0-9 _-]{0,39})([：:])([^\x00-\x1f]{1,1800})(\r?\n|)",
            line,
        )
        if not match:
            return
        tag, sep, value, end = match.groups()
        key = " ".join(tag.casefold().split())
        if (
            tag != tag.strip()
            or not value.strip()
            or key in normalized
            or len(fields) >= 32
        ):
            return
        normalized.add(key)
        fields[tag] = value
        shape.append((tag, sep, end))
    if fields:
        return fields, shape


def suggest(texts):
    if any(not s for s in texts):
        return None
    docs = [_parse(t.encode()) for t in texts]
    if all(docs):
        if any(
            d["id"] != docs[0]["id"] or d["fields"].keys() != docs[0]["fields"].keys()
            for d in docs[1:]
        ):
            return None
        fields = [d["fields"] for d in docs]

        def render(values):
            return encode(dict(docs[0], fields=values))
    else:
        lines = [_labelled(t) for t in texts]
        if not all(lines) or any(x[1] != lines[0][1] for x in lines[1:]):
            return None
        fields = [parts[0] for parts in lines]

        def render(values):
            return "".join(
                name + sep + values[name] + end for name, sep, end in lines[0][1]
            )

    changes, selected = compare(*fields[:3], fields[3:])
    text = render(selected) if selected is not None else None
    if text and len(text.encode()) > 64000:
        text = None
    return dict(fields=changes, suggestion=text)


def _version(a, actor, doc, version):
    row = a.version(actor, doc, version)
    if row["kind"] != "published":
        fail(409)
    name = _meta(a, actor, row)["name"]
    return dict(
        doc=doc,
        version=version,
        name=name,
        size=row["bytes"],
        digest=row["blob"],
        created=row["created"],
        text=_text(a, name, row["blob"], row["bytes"]),
    ), row


def detail(a, actor, item):
    d, r = _active(a, actor, item)
    msg = _entry(d, r)
    base, b = _version(a, actor, d["id"], r["base"])
    head, h = _version(a, actor, d["id"], d["head"]) if msg["behind"] else (base, b)
    name = r["name"]
    mine = _text(a, name, r["blob"], r["size"])
    hint = None
    if (
        msg["behind"]
        and name.lower().endswith((".txt", ".md"))
        and mine
        and head["text"]
        and base["text"]
        and _meta(a, actor, b)["category"] != "public"
    ):
        texts = [base["text"], mine, head["text"]]
        for step in range(MAX_STEPS):
            if h["parent"] == b["id"]:
                hint = suggest(texts)
                break
            if not h["parent"]:
                break
            p, h = _version(a, actor, d["id"], h["parent"])
            texts.append(p["text"])
    return dict(
        **msg,
        category=_meta(a, actor, b)["category"],
        text=mine,
        starting=base,
        current=head,
        comparison=hint,
        note=resolution(a, item),
    )
