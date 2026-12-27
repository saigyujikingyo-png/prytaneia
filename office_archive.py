"""Office Git initial intake. The host alone authorizes one prepared collection per project.

Transport passes immutable relative names and verified byte streams, never local
paths. Originals survive workspace garbage collection and remain private while
a batch is open. Duplicated names, aliases and later revisions are distinct.
"""

from base64 import b64decode
from io import BytesIO
from pathlib import PurePosixPath
import unicodedata
from central import integer
from office_archive_schema import manifest_pin
from office_desk import _id
from office_files import fail
from office_intake import _basename
from office_library import digest, exact, project_role, team, plain
from office_storage import DIGEST, MAX_FILE, Attachment

MAX_NAMES = 10000
TYPES = frozenset("txt csv tsv md pdf docx xlsx pptx jpg jpeg png".split())


def _actor(a, actor, project):
    if project_role(a, actor, project) != "editor":
        fail(403)
    state = a.staff.state(actor)
    if not state or not state["active"]:
        fail(403)
    return digest(
        [
            "archive/1",
            actor,
            project,
            state["revision"],
            a._route_epoch(actor, team(project, "editor")),
            a._route_epoch(actor, team(project, "custodian")),
        ]
    )


def _path(value):
    if type(value) is not str or len(value) > 800:
        fail(400)
    segments = value.split("/")
    if len(segments) > 16 or len(segments[-1]) > 140 or segments[-1].startswith("~$"):
        fail(400)
    canonical = []
    for part in segments:
        name = _basename(unicodedata.normalize("NFKC", _basename(part)))
        canonical.append(name.casefold())
    if PurePosixPath(segments[-1]).suffix.lower()[1:] not in TYPES:
        fail(400, "Unsupported file")
    return "/".join(canonical), PurePosixPath(canonical[-1]).stem


def manifest(project, files):
    if type(files) is not list or not 1 <= len(files) <= MAX_NAMES:
        fail(400, "Expected a prepared file list")
    seen, records, sizes = set(), [], {}
    for f in files:
        exact(f, "path", "digest", "size")
        name, blob, n = f["path"], f["digest"], integer(f["size"], 1)
        lookup, stem = _path(name)
        if lookup in seen:
            fail(409, "Ambiguous path")
        seen.add(lookup)
        if n > MAX_FILE:
            fail(413)
        if (
            type(blob) is not str
            or not DIGEST.fullmatch(blob)
            or sizes.setdefault(blob, n) != n
        ):
            fail(400)
        records.append((name, lookup, stem, blob, n))
    for path in seen:
        parts = path.split("/")
        if any("/".join(parts[:i]) in seen for i in range(1, len(parts))):
            fail(409, "Conflicting folder")
    records.sort(key=lambda r: r[1])
    rows = [(i, *r) for i, r in enumerate(records)]
    return manifest_pin(project, rows), rows, sizes


def _batch(a, actor, batch, pin, *, writing=False):
    row = a.one("SELECT * FROM archive_batches WHERE id=?", (_id(batch),))
    if row is None:
        fail()
    audience = _actor(a, actor, row["project"])
    if type(pin) is not str or pin != row["pin"]:
        fail(409, "Unexpected manifest")
    if writing and (row["owner"] != actor or audience != row["audience"]):
        fail(403)
    return row


def _info(a, b):
    n, present, total, saved = a.one(
        """SELECT count(*),count(received),sum(size),
              coalesce(sum(CASE WHEN received IS NOT NULL THEN size END),0)
              FROM archive_assets WHERE batch=?""",
        (b["id"],),
    )
    filed = a.one("SELECT count(*) FROM archive_filings WHERE batch=?", (b["id"],))[0]
    conflicts = a.one(
        """SELECT count(*) FROM (SELECT stem FROM archive_files WHERE batch=?
                      GROUP BY stem HAVING count(DISTINCT blob)>1)""",
        (b["id"],),
    )[0]
    return dict(
        id=b["id"],
        company=b["project"],
        pin=b["pin"],
        names=b["files"],
        logical=b["logical"],
        unique=n,
        received=present,
        bytes=total,
        saved=saved,
        conflicts=conflicts,
        filed=filed,
        state=b["state"],
        receipt=b["closed"],
        opened=b["opened"],
    )


def overview(a, actor, project):
    with a.cv:
        audience = _actor(a, actor, project)
        b = a.one(
            "SELECT * FROM archive_batches WHERE project=? AND state<>'abandoned'",
            (project,),
        )
        if b is None:
            return dict(company=project, state="new")
        result = _info(a, b)
        result["mayResume"] = b["owner"] == actor and b["audience"] == audience
        return result


def _room(a, sizes):
    # Estimate under the store lock, before reserving the project's one slot.
    # Installation still enforces the limit if other work consumes capacity.
    needed = sum(n for h, n in sizes.items() if not a.store.path(h).exists())
    if a.store.used() + needed > a.store.limit:
        fail(507, "Insufficient object capacity")


def preview(a, actor, project, files):
    with a.cv:
        audience = _actor(a, actor, project)
    pin, rows, sizes = manifest(project, files)
    with a.store.lock, a.cv:
        current = overview(a, actor, project)
        if audience != _actor(a, actor, project):
            fail(409)
        if current["state"] != "new":
            if current["pin"] != pin or not current["mayResume"]:
                fail(409, "First delivery already exists")
            if current["state"] == "receiving":
                _room(a, sizes)
            return current
        _room(a, sizes)
        stems = {}
        for _, _, _, stem, h, _ in rows:
            stems.setdefault(stem, set()).add(h)
        return dict(
            company=project,
            state="new",
            pin=pin,
            names=len(rows),
            unique=len(sizes),
            bytes=sum(sizes.values()),
            logical=sum(r[-1] for r in rows),
            conflicts=sum(1 for ds in stems.values() if len(ds) > 1),
            received=0,
            saved=0,
            filed=0,
            opened=None,
            receipt=None,
            mayResume=True,
        )


def begin(a, actor, project, files, pin, nonce):
    _id(nonce)
    with a.cv:
        epoch = _actor(a, actor, project)
    actual, rows, sizes = manifest(project, files)
    if pin != actual:
        fail(409)
    with a.store.lock, a.tx():
        if epoch != _actor(a, actor, project):
            fail(409)

        def create():
            existing = a.one(
                """SELECT * FROM archive_batches
                WHERE project=? AND state<>'abandoned'""",
                (project,),
            )
            if existing:
                if (
                    existing["pin"] != pin
                    or existing["owner"] != actor
                    or existing["audience"] != epoch
                ):
                    fail(409)
                return dict(id=existing["id"], pin=pin)
            _room(a, sizes)
            batch = digest(["open/1", actor, nonce])[:32]
            event = a.event("archive-begin", batch + "/" + pin, actor)
            a.db.execute(
                """INSERT INTO archive_batches
               (id,owner,project,audience,pin,files,logical,state,opened)
               VALUES(?,?,?,?,?,?,?,'receiving',?)""",
                (
                    batch,
                    actor,
                    project,
                    epoch,
                    pin,
                    len(rows),
                    sum(r[-1] for r in rows),
                    event,
                ),
            )
            a.db.executemany(
                "INSERT INTO archive_assets(batch,blob,size) VALUES(?,?,?)",
                ((batch, h, n) for h, n in sizes.items()),
            )
            a.db.executemany(
                "INSERT INTO archive_files VALUES(?,?,?,?,?,?,?)",
                ((batch, *r) for r in rows),
            )
            return dict(id=batch, pin=pin)

        prior = a.one(
            "SELECT reply FROM receipts WHERE actor=? AND op='shelf.command' AND nonce=?",
            (actor, nonce),
        )
        if prior:
            from office_library import _proof

            if _proof(a, actor, nonce, pin)["kind"] != "archive":
                fail(409)
        stamp = dict(kind="archive", pin=pin, key=nonce)
        a.remember(actor, "shelf.command", nonce, stamp, lambda: stamp)
        return a.remember(actor, "archive.begin", nonce, [project, pin, epoch], create)


def status(a, actor, batch, pin, *, cursor=0):
    with a.cv:
        b = _batch(a, actor, batch, pin)
        result = _info(a, b)
        if result["state"] == "receiving":
            rows = a.db.execute(
                """SELECT min(f.position) AS seq,a.blob FROM archive_assets a
                     JOIN archive_files f ON f.batch=a.batch AND f.blob=a.blob
                     WHERE a.batch=? AND a.received IS NULL GROUP BY a.blob
                     HAVING min(f.position)>=? ORDER BY seq LIMIT 501""",
                (batch, integer(cursor)),
            ).fetchall()
            result.update(
                missing=[r["blob"] for r in rows[:500]],
                next=rows[500]["seq"] if len(rows) > 500 else None,
            )
        return result


def _asset(a, actor, batch, pin, blob):
    b = _batch(a, actor, batch, pin, writing=True)
    if b["state"] != "receiving" or type(blob) is not str or not DIGEST.fullmatch(blob):
        fail(409)
    r = a.one(
        "SELECT size, received FROM archive_assets WHERE batch=? AND blob=?",
        (batch, blob),
    )
    if not r:
        fail(409)
    return r


def receive(a, actor, batch, pin, blob, stream):
    with a.cv:
        r = _asset(a, actor, batch, pin, blob)
        if hasattr(stream, "remaining") and stream.remaining != r["size"]:
            fail(409)
    with a.store.stage(stream) as s:
        if s.digest != blob or s.size != r["size"]:
            fail(409, "Source differs from agreed manifest")
        with a._link_staged(s), a.tx():
            current = _asset(a, actor, batch, pin, blob)
            event = current["received"]
            if event is None:
                event = a.event("archive-received", batch + "/" + blob, actor)
                a.db.execute(
                    "UPDATE archive_assets SET received=? WHERE batch=? AND blob=? AND received IS NULL",
                    (event, batch, blob),
                )
            return dict(id=batch, pin=pin, digest=blob, receipt=event)


def seal(a, actor, batch, pin, nonce):
    _id(nonce)
    with a.cv:
        b = _batch(a, actor, batch, pin, writing=True)
        if b["state"] == "sealed":
            return _info(a, b)
        if b["state"] != "receiving":
            fail(409)
        keys = list(
            a.db.execute(
                "SELECT blob,size,received FROM archive_assets WHERE batch=?", (batch,)
            )
        )
        if not keys or any(r["received"] is None for r in keys):
            fail(409, "Missing originals")
    # Objects are immutable. Re-read the content at sealing, outside the DB writer.
    for r in keys:
        with a.store.verified(r["blob"], r["size"]):
            pass
    with a.tx():
        b = _batch(a, actor, batch, pin, writing=True)

        def close():
            if b["state"] == "abandoned":
                fail(409)
            if b["state"] == "receiving":
                number = a.event("archive-sealed", batch + "/" + pin, actor)
                a.db.execute(
                    "UPDATE archive_batches SET state='sealed',closed=? WHERE id=?",
                    (number, batch),
                )
            return _info(a, _batch(a, actor, batch, pin))

        return a.remember(actor, "archive.seal", nonce, [batch, pin], close)


def abandon(a, actor, batch, pin, reason, nonce):
    # Explicit operator recovery, only before acceptance. Historical evidence stays.
    _id(nonce)
    reason = plain(reason, 280)
    with a.tx():
        b = _batch(a, actor, batch, pin)

        def cancel():
            if b["state"] != "receiving":
                fail(409)
            number = a.event("archive-abandoned", batch + "/" + pin, actor)
            a.db.execute(
                "UPDATE archive_batches SET state='abandoned',closed=?,reason=? WHERE id=?",
                (number, reason, batch),
            )
            return dict(id=batch, pin=pin, receipt=number, state="abandoned")

        return a.remember(actor, "archive.abandon", nonce, [batch, pin, reason], cancel)


def original(a, actor, batch, pin, position):
    with a.cv:
        b = _batch(a, actor, batch, pin)
        if b["state"] != "sealed":
            fail(409)
        row = a.one(
            """SELECT f.*,g.doc,g.version FROM archive_files f LEFT JOIN archive_filings g
                      ON g.batch=f.batch AND g.blob=f.blob WHERE f.batch=? AND f.position=?""",
            (batch, integer(position)),
        )
        if not row:
            fail()
        return b, row, Attachment(row["blob"], row["size"])


def listing(a, actor, batch, pin, cursor=0, query="", pending=False):
    if type(query) is not str or len(query) > 120 or type(pending) is not bool:
        fail(400)
    query = unicodedata.normalize("NFKC", query.strip()).casefold()
    with a.cv:
        b = _batch(a, actor, batch, pin)
        if b["state"] != "sealed":
            fail(409)
        rows = list(
            a.db.execute(
                """SELECT f.*,
             (SELECT count(*) FROM archive_files x WHERE x.batch=f.batch AND x.blob=f.blob) AS copies,
             EXISTS(SELECT 1 FROM archive_files x WHERE x.batch=f.batch AND x.stem=f.stem AND x.blob<>f.blob) AS conflict,
             g.version AS filed
             FROM archive_files f LEFT JOIN archive_filings g ON g.batch=f.batch AND g.blob=f.blob
             WHERE f.batch=? AND f.position>=? AND (NOT ? OR g.version IS NULL)
             AND (instr(f.portable,?)>0 OR (?<>'' AND f.blob=?)) ORDER BY f.position LIMIT 51""",
                (batch, integer(cursor), pending, query, query, query),
            )
        )
        items = [
            dict(
                position=r["position"],
                path=r["path"],
                size=r["size"],
                digest=r["blob"],
                copies=r["copies"],
                conflict=bool(r["conflict"]),
                filed=bool(r["filed"]),
            )
            for r in rows[:50]
        ]
        return dict(
            id=batch,
            pin=pin,
            entries=items,
            next=rows[50]["position"] if len(rows) > 50 else None,
        )


def handle(a, actor, msg, upload):
    op = msg["op"]
    if op == "archive.plan":
        exact(msg, "op", "project", "files")
        return preview(a, actor, msg["project"], msg["files"])
    if op == "archive.begin":
        exact(msg, "op", "project", "files", "pin", "nonce")
        return begin(a, actor, msg["project"], msg["files"], msg["pin"], msg["nonce"])
    args = a, actor, msg.get("id"), msg.get("pin")
    if op == "archive.pack":
        exact(msg, "op", "id", "pin", "parts")
        parts = msg["parts"]
        if type(parts) is not list or not 1 <= len(parts) <= 100:
            fail(400)
        # Per-object receipts remain durable on partial failure. The collection
        # cannot be filed or read until the single seal checks every object.
        accepted = []
        for p in parts:
            exact(p, "digest", "body")
            if type(p["body"]) is not str or len(p["body"]) > 1400000:
                fail(400)
            accepted.append(
                receive(
                    *args, p["digest"], BytesIO(b64decode(p["body"], validate=True))
                )
            )
        return dict(id=msg["id"], pin=msg["pin"], done=[x["digest"] for x in accepted])
    if op == "archive.put":
        exact(msg, "op", "id", "pin", "digest")
        if upload is None:
            fail(400)
        return receive(*args, msg["digest"], upload)
    if op == "archive.status":
        exact(msg, "op", "id", "pin", "cursor")
        return status(*args, cursor=msg["cursor"])
    if op == "archive.seal":
        exact(msg, "op", "id", "pin", "nonce")
        return seal(*args, msg["nonce"])
    if op == "archive.abandon":
        exact(msg, "op", "id", "pin", "nonce", "reason")
        return abandon(*args, msg["reason"], msg["nonce"])
    if op == "archive.list":
        exact(msg, "op", "id", "pin", "cursor", "query", "pending")
        result = listing(*args, msg["cursor"], msg["query"], msg["pending"])
        from office_sorter import suggest

        suggest(a, actor, result)
        return result
    fail(404)
