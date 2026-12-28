"""Employee deliveries. Only Desk mounts these operations, never chat or a model."""

from contextlib import ExitStack, contextmanager
import errno
import os
import sqlite3
import unicodedata

from central import Rejected, integer
from office_archive import TYPES, _path
from office_applicability import applies, evidence
from office_collection_schema import CHUNK, MAX_FILES, batch_id, manifest_pin
from office_desk import _id
from office_files import fail
from office_library import COMPANIES, _receiver, digest, exact, plain, project_role, team
from office_storage import Attachment, BLOCK, DIGEST, MAX_FILE, MAX_STORE, fsync_dir, regular


def _route(a, actor, project):
    try:
        receiver, epochs = _receiver(a, actor, project)
    except Rejected:
        fail(403, "No active intake route")
    return receiver, digest(["intake/1", project, actor, receiver, epochs])


def custodian(a, actor, project):
    with a.cv:
        try:
            state = a.staff.state(actor)
            if (project_role(a, actor, project) != "editor" or not state
                    or not state["active"]):
                fail(403)
            epoch = [a._route_epoch(actor, team(project, role))
                     for role in ("editor", "custodian")]
            if a.one("SELECT count(*) FROM team_members WHERE team=?",
                     (team(project, "custodian"),))[0] != 1:
                fail(403)
            return digest(["custodian/1", actor, project, state["revision"], epoch])
        except Rejected:
            fail(403, "No current custodian")


def projects(a, actor):
    result = []
    with a.cv:
        for project, label in COMPANIES.items():
            try:
                receiver, route = _route(a, actor, project)
            except Rejected:
                continue
            result.append(dict(id=project, label=label, receiver=receiver, route=route))
    return dict(projects=result, maxFile=MAX_FILE, maxFiles=MAX_FILES,
                chunk=CHUNK, types=sorted(TYPES))


def _find(a, actor, project, nonce, *, admin=False, writing=False):
    if admin:
        custodian(a, actor, project)
        key = _id(nonce)
    else:
        _, route = _route(a, actor, project)
        key = batch_id(actor, project, _id(nonce))
    b = a.one("SELECT * FROM collection_batches WHERE project=? AND id=?", (project, key))
    if not b or (not admin and (b["owner"] != actor or b["nonce"] != nonce)):
        fail(404)
    if writing and b["audience"] != route:
        fail(409, "Route changed, confirm a new batch")
    return b


def _item(a, batch, position):
    row = a.one("SELECT * FROM collection_items WHERE batch=? AND position=?",
                (batch, integer(position)))
    if not row:
        fail(404)
    return row


def _target(row):
    return f"{row['batch']}/{row['position']}/{row['blob']}"


def original(a, actor, batch, position):
    """In-process review only. Recheck with the caller's transaction before use."""
    with a.cv:
        b = a.one("SELECT * FROM collection_batches WHERE id=?", (_id(batch),))
        if not b:
            fail()
        custodian(a, actor, b["project"])
        row = _item(a, batch, position)
        if row["state"] != "received":
            fail(409, "No pending verified original")
        return b, row, Attachment(row["blob"], row["size"])


def filed(a, actor, batch, position, doc, version):
    """Only within the existing, audited library draft transaction."""
    if not a.db.in_transaction:
        raise RuntimeError("Delivery filing requires its draft transaction")
    b, r, ref = original(a, actor, batch, position)
    if not a.one("""SELECT 1 FROM versions v JOIN docs d ON v.doc=d.id
            WHERE d.project=? AND d.id=? AND v.id=? AND v.blob=? AND v.bytes=?""",
            (b["project"], doc, version, ref.digest, ref.size)):
        fail(409, "Source does not match library version")
    event = a.event("collection-filed", _target(r), actor)
    a.db.execute("""UPDATE collection_items SET state='filed',doc=?,version=?,filed=?
                    WHERE batch=? AND position=?""", (doc, version, event, batch, position))
    return event


def _summary(a, b, admin):
    counts = dict(a.db.execute(
        "SELECT state,count(*) FROM collection_items WHERE batch=? GROUP BY state",
        (b["id"],)
    ))
    result = dict(project=b["project"], id=b["id"] if admin else b["nonce"],
                  receiver=b["receiver"], created=b["created"],
                  count=b["files"], bytes=b["logical"])
    for state in ("missing", "received", "filed", "withdrawn", "quarantined"):
        result[state] = counts.get(state, 0)
    if admin:
        result.update(owner=b["owner"], pin=b["pin"], applies=applies(b["note"]))
    return result


def _info(row, admin=False):
    receipt = None
    if row["receipt"] is not None:
        # Never expose a global event number, even after a withdrawal.
        receipt = digest(["received/1", _target(row), row["size"], row["received"]])
    result = dict(position=row["position"], path=row["path"], size=row["size"],
                  digest=row["blob"], state=row["state"], offset=row["offset"],
                  receipt=receipt, received=row["received"], correction=row["correction"] is not None)
    if admin:
        result.update(reason=row["reason"], doc=row["doc"], version=row["version"])
    return result


def _detail(a, b, admin=False):
    result = _summary(a, b, admin)
    notes = [dict(r) for r in a.db.execute(
        """SELECT n.note,c.at FROM collection_notes n JOIN changes c ON n.event=c.id
           WHERE n.batch=? ORDER BY n.event""", (b["id"],)
    )]
    items = [_info(r, admin) for r in a.db.execute(
        "SELECT * FROM collection_items WHERE batch=? ORDER BY position", (b["id"],)
    )]
    result.update(note=b["note"], purpose=b["purpose"], current=b["current"],
                  notes=notes, items=items)
    return result


def _page(a, actor, project, before, admin):
    (custodian if admin else _route)(a, actor, project)
    upper = 2**63 - 1 if before is None else _find(
        a, actor, project, before, admin=admin
    )["opened"]
    sql = "SELECT * FROM collection_batches WHERE project=? AND opened<?"
    args = [project, upper]
    if not admin:
        sql += " AND owner=?"
        args.append(actor)
    rows = a.db.execute(sql + " ORDER BY opened DESC LIMIT 21", args).fetchall()
    batches = [_summary(a, r, admin) for r in rows[:20]]
    return dict(batches=batches, next=batches[-1]["id"] if len(rows) > 20 else None)


def _text(value, limit=280):
    return "" if value == "" else plain(value, limit)


def _manifest(files):
    if type(files) is not list or not 1 <= len(files) <= MAX_FILES:
        fail(400)
    sizes, rows = {}, []
    for position, f in enumerate(files):
        exact(f, "path", "size", "digest")
        path, size, blob = f["path"], integer(f["size"], 1), f["digest"]
        _path(path)
        name = path.rsplit("/", 1)[-1]
        if unicodedata.normalize("NFKC", name).startswith("~$"):
            fail(400)
        if size > MAX_FILE:
            fail(413)
        if (type(blob) is not str or not DIGEST.fullmatch(blob)
                or sizes.setdefault(blob, size) != size):
            fail(400)
        # Source labels are never opened as paths. Two independently selected
        # files may legitimately have identical names, even within one batch.
        rows.append((position, path, name, size, blob))
    return rows


def _time(a, event):
    return a.one("SELECT at FROM changes WHERE id=?", (event,))[0]


def _begin(a, actor, m):
    project, nonce = m["project"], _id(m["id"])
    with a.cv:
        receiver, route = _route(a, actor, project)
        if m["route"] != route:
            fail(409, "Confirm the receiving office")
    key = batch_id(actor, project, nonce)
    note = _text(m["note"])
    purpose, current = (_text(m[k], 120) for k in ("purpose", "current"))
    rows = _manifest(m["files"])
    pin = manifest_pin(key, receiver, route, note, purpose, current, rows)
    total = sum(r[3] for r in rows)
    with a.tx():
        receiver, now = _route(a, actor, project)
        if now != route:
            fail(409)
        prior = a.one("SELECT * FROM collection_batches WHERE id=?", (key,))
        if prior:
            if prior["pin"] != pin or prior["owner"] != actor or prior["project"] != project:
                fail(409)
            return _detail(a, prior)
        # Charge declared bytes, including every duplicate, before any lookup
        # by hash. This is independent of workspaces and the first archive.
        used = a.one("""SELECT coalesce(sum(i.size),0) FROM collection_items i
                JOIN collection_batches b ON b.id=i.batch WHERE b.project=?
                AND (i.state<>'withdrawn' OR i.offset=i.size)""", (project,))[0]
        if used + total > min(MAX_STORE, a.collection_store(project).limit):
            fail(507, "Insufficient collection space")
        opened = a.event("collection-begin", key + "/" + pin, actor)
        a.db.execute("""INSERT INTO collection_batches
            (id,project,owner,receiver,nonce,audience,pin,note,purpose,current,files,logical,opened,created)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, project, actor, receiver, nonce, route, pin, note, purpose, current,
             len(rows), total, opened, _time(a, opened)))
        labels = applies(note)
        if labels:
            a.event("collection-applicability-v1", evidence(key, pin, labels), actor)
        a.db.executemany("""INSERT INTO collection_items(batch,position,path,name,size,blob)
                            VALUES(?,?,?,?,?,?)""", ((key, *r) for r in rows))
        return _detail(a, _find(a, actor, project, nonce))


def _parts(a, row):
    return [p[0] for p in a.db.execute(
        "SELECT blob FROM collection_parts WHERE batch=? AND position=? ORDER BY offset",
        (row["batch"], row["position"])
    )]


def _clear_parts(a, row):
    a.db.execute("DELETE FROM collection_parts WHERE batch=? AND position=?",
                 (row["batch"], row["position"]))


@contextmanager
def _cleanup(a, project, store):
    """Protect referenced parts even on commit failure or a lost acknowledgement."""
    candidates = set()
    try:
        yield candidates
    finally:
        for key in candidates:
            with a.cv:
                used = a.one("""SELECT 1 FROM collection_items i
                     JOIN collection_batches b ON b.id=i.batch
                     WHERE b.project=? AND i.blob=? AND i.offset=i.size
                     UNION ALL SELECT 1 FROM collection_parts p
                     JOIN collection_batches b ON b.id=p.batch
                     WHERE b.project=? AND p.blob=? LIMIT 1""", (project, key)*2)
            path = store.path(key)
            if not used and path.is_file() and not path.is_symlink():
                store.discard(path)
                fsync_dir(store.objects)


def _change(a, actor, m):
    project, op = m["project"], m["op"]
    with a.cv:
        _find(a, actor, project, m["id"])
        store = a.collection_store(project)
    with store.lock, _cleanup(a, project, store) as retired, a.tx():
        b = _find(a, actor, project, m["id"])
        batch = b["id"]

        def save():
            if op == "intake.note":
                note = plain(m["note"], 280)
                if a.one("SELECT count(*) FROM collection_notes WHERE batch=?", (batch,))[0] >= 100:
                    fail(413)
                event = a.event("collection-note", batch, actor)
                a.db.execute("INSERT INTO collection_notes VALUES(?,?,?)", (batch, note, event))
            else:
                r = _item(a, batch, m["position"])
                reason = _text(m["reason"])
                if r["state"] == "withdrawn" or r["correction"] is not None:
                    fail(409, "Withdrawal already recorded")
                if r["state"] == "filed":
                    event = a.event("collection-correction", _target(r), actor)
                    a.db.execute("""UPDATE collection_items SET correction=?,reason=?
                                   WHERE batch=? AND position=?""",
                                 (event, reason, batch, r["position"]))
                else:
                    retired.update(_parts(a, r))
                    _clear_parts(a, r)
                    event = a.event("collection-withdrawn", _target(r), actor)
                    a.db.execute("""UPDATE collection_items SET state='withdrawn',
                                 offset=CASE WHEN offset=size THEN size ELSE 0 END,
                                 withdrawn=?,reason=? WHERE batch=? AND position=?""",
                                 (event, reason, batch, r["position"]))
            return dict(event=event)

        a.remember(actor, op, _id(m["nonce"]), m, save)
        return _detail(a, b)


class _Join:
    """Reassemble one file with bounded memory from durable, checked chunks."""

    def __init__(self, store, parts, last):
        self.blocks = self._read(store, parts, last)

    @staticmethod
    def _read(store, parts, last):
        for key in parts:
            with store.verified(key, CHUNK) as blocks:
                yield from blocks
        with regular(last.path) as stream:
            yield from iter(lambda: stream.read(BLOCK), b"")

    def read(self, n):
        block = next(self.blocks, b"")
        if len(block) > n:
            fail(409)
        return block


def _pending(a, actor, m):
    b = _find(a, actor, m["project"], m["id"], writing=True)
    row = _item(a, b["id"], m["position"])
    if row["state"] != "missing" or row["offset"] != integer(m["offset"]):
        fail(409, "Read current progress")
    return row


def _reset(a, actor, m):
    # A wrong earlier chunk must not strand the agreed original forever.
    with a.tx():
        r = _pending(a, actor, m)
        a.event("collection-reselect", _target(r), actor)
        _clear_parts(a, r)
        a.db.execute("UPDATE collection_items SET offset=0 WHERE batch=? AND position=?",
                     (r["batch"], r["position"]))


def _put(a, actor, m, upload):
    from office_collection_screen import acceptable

    project, checksum = m["project"], m["digest"]
    if type(checksum) is not str or not DIGEST.fullmatch(checksum):
        fail(400)
    with a.cv:
        r = _pending(a, actor, m)
        expected = min(CHUNK, r["size"] - r["offset"])
        if getattr(upload, "remaining", expected) != expected:
            fail(409)
        store = a.collection_store(project)
    # Read the client with neither the SQLite writer nor the object lock held.
    with store.stage(upload) as incoming:
        if incoming.digest != checksum or incoming.size != expected:
            fail(409, "Check the selected chunk")
        with store.lock, _cleanup(a, project, store) as retired, ExitStack() as stack:
            with a.cv:
                r = _pending(a, actor, m)
                final = r["offset"] + expected == r["size"]
                parts = _parts(a, r) if final else []
            staged = incoming
            if parts:
                retired.update(parts)
                joined = _Join(store, parts, incoming)
                stack.callback(joined.blocks.close)
                try:
                    staged = stack.enter_context(store.stage(joined))
                except Rejected as exc:
                    if exc.status == 503:
                        # A lost or damaged staged prefix cannot be completed.
                        # Retire it, retaining the manifest for a clean replay.
                        _reset(a, actor, m)
                    raise
            if final and (staged.digest != r["blob"] or staged.size != r["size"]):
                _reset(a, actor, m)
                fail(409, "Reselect the original or confirm another batch")
            if not os.path.lexists(store.path(staged.digest)):
                retired.add(staged.digest)
            key, size = store.install(staged)
            approved = store.check(
                key, size, lambda blocks: final and acceptable(r["name"], size, blocks)
            )
            with a.tx():
                r = _pending(a, actor, m)
                batch, pos, offset = r["batch"], r["position"], r["offset"]
                if final:
                    _clear_parts(a, r)
                    state = "received" if approved else "quarantined"
                    event = a.event("collection-" + state, _target(r), actor)
                    a.db.execute("""UPDATE collection_items SET state=?,offset=size,
                            receipt=?,received=?,isolated=? WHERE batch=? AND position=?""",
                            (state, event if approved else None,
                             _time(a, event) if approved else None,
                             None if approved else event, batch, pos))
                else:
                    event = a.event("collection-part", f"{batch}/{pos}/{offset}/{key}", actor)
                    a.db.execute("INSERT INTO collection_parts VALUES(?,?,?,?,?)",
                                 (batch, pos, offset, key, event))
                    a.db.execute("""UPDATE collection_items SET offset=offset+?
                                    WHERE batch=? AND position=?""", (size, batch, pos))
                return dict(id=m["id"], project=project, item=_info(_item(a, batch, pos)))


_FIELDS = {
    "intake.projects": "",
    "intake.begin": "project id route files note purpose current",
    "intake.put": "project id position offset digest",
    "intake.status": "project id",
    "intake.mine": "project before",
    "intake.note": "project id nonce note",
    "intake.withdraw": "project id position nonce reason",
    "intake.queue": "project before",
    "intake.inspect": "project id",
}


def handle(a, actor, msg, upload=None):
    op = msg.get("op") if type(msg) is dict else None
    if type(op) is not str or op not in _FIELDS:
        fail(404)
    exact(msg, "op", *_FIELDS[op].split())
    if (upload is not None) != (op == "intake.put"):
        fail(400)
    try:
        if op == "intake.projects":
            return projects(a, actor)
        if op == "intake.begin":
            return _begin(a, actor, msg)
        if op == "intake.put":
            return _put(a, actor, msg, upload)
        if op in ("intake.note", "intake.withdraw"):
            return _change(a, actor, msg)
        with a.cv:
            admin = op in ("intake.queue", "intake.inspect")
            if "before" in msg:
                return _page(a, actor, msg["project"], msg["before"], admin)
            b = _find(a, actor, msg["project"], msg["id"], admin=admin)
            result = _detail(a, b, admin)
            revision = a.db.total_changes
            store = a.collection_store(b["project"])
        # Never hold the SQLite writer while rechecking bytes after restart.
        for item in result["items"]:
            if item["offset"] == item["size"]:
                store.check(item["digest"], item["size"])
        with a.cv:
            if a.db.total_changes != revision:
                guard(a, actor, msg, result)
        return result
    except (OSError, sqlite3.OperationalError) as exc:
        if (getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT)
                or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL):
            fail(507, "Insufficient storage")
        raise


def guard(a, actor, msg, result):
    """Re-project only this caller's scope at headers and each response block."""
    with a.cv:
        op = msg["op"]
        if op == "intake.projects":
            current = projects(a, actor)
        elif op in ("intake.mine", "intake.queue"):
            current = _page(a, actor, msg["project"], msg["before"], op == "intake.queue")
        else:
            admin = op == "intake.inspect"
            b = _find(a, actor, msg["project"], msg["id"], admin=admin)
            if op == "intake.put":
                current = dict(project=b["project"], id=b["nonce"],
                               item=_info(_item(a, b["id"], msg["position"])))
            else:
                current = _detail(a, b, admin)
        if current != result:
            fail(409, "Read current delivery status")
