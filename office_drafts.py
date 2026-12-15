"""Employee-selected private items to reviewed document branches. No auto-publication."""

import io
from contextlib import ExitStack

from central import encode, ident
from office_files import fail, sha
from office_intake import BATCH_FILES
from office_storage import DIGEST


def _selection(entries):
    if not isinstance(entries, list) or not 1 <= len(entries) <= BATCH_FILES:
        fail(400, "Expected a bounded selection of private files")
    files, docs = set(), set()
    result = []
    for e in entries:
        if not isinstance(e, dict) or set(e) != {"item", "doc", "parent"}:
            fail(400, "Expected an item, document and explicit parent")
        item, doc = ident(e["item"]), ident(e["doc"])
        parent = ident(e["parent"]) if e["parent"] is not None else None
        if item in files or doc in docs:
            fail(400, "A selection needs distinct items and destinations")
        files.add(item)
        docs.add(doc)
        result.append((item, doc, parent))
    return result


def _snapshot(office, actor, selection):
    """Under the ledger lock. Never collect all inline files in memory."""
    display, bindings = [], []
    for item, doc, parent in selection:
        source = office._draft_origin(actor, item, doc)
        office.need(actor, doc, "edit", "read", "discover")
        d = office.one("SELECT head,epoch,title FROM docs WHERE id=?", (doc,))
        if d["head"] != parent:
            fail(409, "Formal head changed")
        digest = source["blob"] or sha(source["bytes"])
        same = False
        if parent is not None:
            head = office.version(actor, doc, parent, download=True)
            same = head["blob"] == digest and head["bytes"] == source["size"]
        display.append(
            {
                "item": item,
                "file": source["title"],
                "size": source["size"],
                "doc": doc,
                "document": d["title"],
                "parent": parent,
                "action": "skip_identical" if same else "draft",
            }
        )
        bindings.append(
            {
                "digest": digest,
                "inline": source["blob"] is None,
                "expires": source["expires"],
                "epoch": d["epoch"],
                "task": source["task"],
                "source_signature": source["source_signature"],
            }
        )
    pin = sha(encode(["space.drafts.v1", actor, display, bindings]).encode())
    return {"entries": display, "pin": pin}, bindings


def _check(office, actor, selection, pin):
    result, bindings = _snapshot(office, actor, selection)
    if result["pin"] != pin:
        fail(409, "File selection, destination or authority changed")
    return result["entries"], bindings


def recheck(office, actor, entries, pin):
    """The HTTP response guard holds the ledger lock. Don't read objects here."""
    _check(office, actor, _selection(entries), pin)


def preview(office, actor, entries):
    selection = _selection(entries)
    with office.cv:
        result, bindings = _snapshot(office, actor, selection)
    # A metadata match alone is never allowed to discharge a submission.
    with office.store.lock:
        for row, binding in zip(result["entries"], bindings, strict=True):
            if row["action"] == "skip_identical":
                with office.store.verified(binding["digest"], row["size"]):
                    pass
    with office.cv:
        _check(office, actor, selection, result["pin"])
    return result


def _prepare(office, actor, rows, bindings, stack):
    checked = set()
    for row, binding in zip(rows, bindings, strict=True):
        digest = binding["digest"]
        identity = (digest, row["size"])
        if identity in checked:
            continue
        if binding["inline"] and row["action"] == "draft":
            with office.cv:
                body = office._draft_origin(actor, row["item"], row["doc"])["bytes"]
            if sha(body) != digest or len(body) != row["size"]:
                fail(409, "Private file changed")
            staged = stack.enter_context(office.store.stage(io.BytesIO(body)))
            if staged.digest != digest or staged.size != row["size"]:
                fail(503, "Draft staging changed")
            stack.enter_context(office._link_staged(staged))
        with office.store.verified(*identity):
            pass
        checked.add(identity)


def create(office, actor, entries, pin, nonce):
    """Revalidate live dependencies inside the write after all potentially slow file I/O."""
    ident(nonce)
    if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
        fail(400, "Expected the reviewed plan digest")
    selection = _selection(entries)
    with office.store.lock, ExitStack() as stack:
        with office.cv:
            rows, bindings = _check(office, actor, selection, pin)
        _prepare(office, actor, rows, bindings, stack)
        with office.tx():
            rows, bindings = _check(office, actor, selection, pin)

            def save():
                drafts = []
                for row, binding in zip(rows, bindings, strict=True):
                    draft = None
                    if row["action"] == "draft":
                        draft = office._insert_draft(
                            actor,
                            row["doc"],
                            row["parent"],
                            "workspace:" + row["item"],
                            binding["digest"],
                            row["size"],
                            binding,
                        )["draft"]
                    drafts.append(
                        {
                            "item": row["item"],
                            "doc": row["doc"],
                            "action": row["action"],
                            "parent": row["parent"],
                            "draft": draft,
                        }
                    )
                return {"pin": pin, "entries": drafts}

            return office.remember(actor, "space.drafts.create", nonce, [pin], save)
