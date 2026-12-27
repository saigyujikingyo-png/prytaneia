"""Schema 15. Durable first delivery, independent of private workspace expiry."""

from hashlib import sha256
import json

SCHEMA = (
    """CREATE TABLE archive_batches(
        id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32),
        owner TEXT NOT NULL REFERENCES persons, project TEXT NOT NULL REFERENCES projects,
        audience TEXT NOT NULL CHECK(length(audience)=64),
        pin TEXT NOT NULL CHECK(length(pin)=64),
        files INTEGER NOT NULL CHECK(files BETWEEN 1 AND 10000),
        logical INTEGER NOT NULL CHECK(logical>0),
        state TEXT NOT NULL CHECK(state IN ('receiving','sealed','abandoned')),
        opened INTEGER NOT NULL UNIQUE REFERENCES changes,
        closed INTEGER UNIQUE REFERENCES changes, reason TEXT,
        CHECK((state='receiving')=(closed IS NULL)),
        CHECK((state='abandoned')=(reason IS NOT NULL)))""",
    """CREATE UNIQUE INDEX one_first_archive ON archive_batches(project)
       WHERE state<>'abandoned'""",
    """CREATE TABLE archive_assets(
        batch TEXT NOT NULL REFERENCES archive_batches,
        blob TEXT NOT NULL CHECK(length(blob)=64 AND blob NOT GLOB '*[^0-9a-f]*'),
        size INTEGER NOT NULL CHECK(size BETWEEN 1 AND 262144000),
        received INTEGER UNIQUE REFERENCES changes,
        PRIMARY KEY(batch,blob), UNIQUE(batch,blob,size))""",
    """CREATE INDEX archive_objects ON archive_assets(blob) WHERE received IS NOT NULL""",
    """CREATE TABLE archive_files(
        batch TEXT NOT NULL, position INTEGER NOT NULL CHECK(position>=0),
        path TEXT NOT NULL, portable TEXT NOT NULL, stem TEXT NOT NULL,
        blob TEXT NOT NULL, size INTEGER NOT NULL,
        PRIMARY KEY(batch,position), UNIQUE(batch,portable),
        FOREIGN KEY(batch,blob,size) REFERENCES archive_assets(batch,blob,size))""",
    """CREATE INDEX archive_by_blob ON archive_files(batch,blob,position)""",
    """CREATE INDEX archive_by_name ON archive_files(batch,stem,blob)""",
    """CREATE TABLE archive_filings(
        batch TEXT NOT NULL, blob TEXT NOT NULL,
        doc TEXT NOT NULL REFERENCES docs, version TEXT NOT NULL REFERENCES versions,
        recorded INTEGER NOT NULL UNIQUE REFERENCES changes, PRIMARY KEY(batch,blob),
        FOREIGN KEY(batch,blob) REFERENCES archive_assets(batch,blob))""",
    """CREATE TRIGGER archive_no_rewrite BEFORE UPDATE ON archive_batches
       WHEN OLD.state<>'receiving' OR NEW.state='receiving'
       OR NEW.id<>OLD.id OR NEW.pin<>OLD.pin OR NEW.project<>OLD.project
       OR NEW.owner<>OLD.owner OR NEW.files<>OLD.files OR NEW.logical<>OLD.logical
       OR NEW.opened<>OLD.opened OR NEW.audience<>OLD.audience
       OR NEW.state='sealed' AND (EXISTS(SELECT 1 FROM archive_assets
            WHERE batch=OLD.id AND received IS NULL)
            OR (SELECT count(*) FROM archive_files WHERE batch=OLD.id)<>OLD.files)
       BEGIN SELECT RAISE(ABORT,'Invalid archive state change'); END""",
    """CREATE TRIGGER archive_asset_receipt BEFORE UPDATE ON archive_assets
       WHEN OLD.batch<>NEW.batch OR OLD.blob<>NEW.blob OR OLD.size<>NEW.size
       OR OLD.received IS NOT NULL OR NEW.received IS NULL OR NOT EXISTS(
           SELECT 1 FROM archive_batches WHERE id=OLD.batch AND state='receiving')
       BEGIN SELECT RAISE(ABORT,'Immutable archive object'); END""",
    """CREATE TRIGGER archive_link_version BEFORE INSERT ON archive_filings
       WHEN NOT EXISTS(SELECT 1 FROM archive_batches b
           JOIN docs d ON d.project=b.project JOIN versions v ON v.doc=d.id
           JOIN archive_assets a ON a.batch=b.id AND a.blob=v.blob AND a.size=v.bytes
           WHERE b.id=NEW.batch AND b.state='sealed' AND a.received IS NOT NULL
           AND d.id=NEW.doc AND v.id=NEW.version AND v.blob=NEW.blob)
       BEGIN SELECT RAISE(ABORT,'Mismatched archive version'); END""",
    *(
        f"""CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
          BEGIN SELECT RAISE(ABORT,'Immutable archive history'); END"""
        for table in (
            "archive_files",
            "archive_assets",
            "archive_batches",
            "archive_filings",
        )
        for verb in (
            ("DELETE",)
            if table in ("archive_assets", "archive_batches")
            else ("UPDATE", "DELETE")
        )
    ),
    *(
        f"""CREATE TRIGGER {table}_open BEFORE INSERT ON {table}
          WHEN NOT EXISTS(SELECT 1 FROM archive_batches WHERE id=NEW.batch AND state='receiving')
          BEGIN SELECT RAISE(ABORT,'Closed archive'); END"""
        for table in ("archive_files", "archive_assets")
    ),
)


def manifest_pin(project, records):
    raw = json.dumps(
        ["office-initial/1", project, records],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256(raw.encode()).hexdigest()


def check(db):
    installed = {
        tuple(r[0].split())
        for r in db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name GLOB 'archive_*' AND sql IS NOT NULL"
        )
    }
    if any(tuple(x.split()) not in installed for x in SCHEMA):
        raise ValueError("Incomplete first-delivery schema")
    for table in (
        "archive_batches",
        "archive_assets",
        "archive_files",
        "archive_filings",
    ):
        if db.execute(f"PRAGMA foreign_key_check({table})").fetchone():
            raise ValueError("Detached first-delivery record")
    # FK checks catch missing events. Also detect the reverse (e.g. a restored
    # data table from an older checkpoint paired with the newer audit trail).
    expected = {
        "archive-begin": "SELECT count(*) FROM archive_batches",
        "archive-sealed": "SELECT count(*) FROM archive_batches WHERE state='sealed'",
        "archive-abandoned": "SELECT count(*) FROM archive_batches WHERE state='abandoned'",
        "archive-received": "SELECT count(received) FROM archive_assets",
        "archive-filed": "SELECT count(*) FROM archive_filings",
    }
    observed = dict(
        db.execute("""SELECT kind,count(*) FROM changes
                              WHERE kind GLOB 'archive-*' GROUP BY kind""")
    )
    if any(
        observed.get(k, 0) != db.execute(q).fetchone()[0] for k, q in expected.items()
    ):
        raise ValueError("Detached first-delivery event")
    for batch, owner, project, pin, n, total, state, opened, closed in db.execute(
        "SELECT id,owner,project,pin,files,logical,state,opened,closed FROM archive_batches"
    ):
        rows = [
            tuple(r)
            for r in db.execute(
                "SELECT position,path,portable,stem,blob,size FROM archive_files WHERE batch=? ORDER BY position",
                (batch,),
            )
        ]
        if (
            len(rows) != n
            or sum(r[-1] for r in rows) != total
            or any(i != r[0] for i, r in enumerate(rows))
            or manifest_pin(project, rows) != pin
        ):
            raise ValueError("Damaged initial manifest")
        mark = db.execute(
            "SELECT kind,target,actor FROM changes WHERE id=?", (opened,)
        ).fetchone()
        if not mark or tuple(mark) != ("archive-begin", batch + "/" + pin, owner):
            raise ValueError("Initial manifest has no matching opening event")
        if closed:
            close = db.execute(
                "SELECT kind,target FROM changes WHERE id=?", (closed,)
            ).fetchone()
            if (
                not close
                or tuple(close) != ("archive-" + state, batch + "/" + pin)
                or closed <= opened
            ):
                raise ValueError("Missing archive decision")
        if db.execute(
            """SELECT 1 FROM archive_assets a LEFT JOIN changes c ON c.id=a.received
           WHERE a.batch=? AND (NOT EXISTS (SELECT 1 FROM archive_files f WHERE f.batch=a.batch AND f.blob=a.blob)
            OR (?='sealed' AND a.received IS NULL)
            OR (a.received IS NOT NULL AND (c.kind IS NOT 'archive-received'
                 OR c.target IS NOT (a.batch||'/'||a.blob) OR c.actor IS NOT ?
                 OR a.received<=? OR a.received>=?))) LIMIT 1""",
            (batch, state, owner, opened, closed),
        ).fetchone():
            raise ValueError("Inconsistent archive objects")
    if db.execute("""SELECT 1 FROM archive_filings f JOIN archive_batches b ON b.id=f.batch
         JOIN archive_assets a ON a.batch=f.batch AND a.blob=f.blob JOIN changes c ON c.id=f.recorded
         JOIN docs d ON d.id=f.doc JOIN versions v ON v.id=f.version
         WHERE b.state<>'sealed' OR b.project<>d.project OR f.doc<>v.doc
         OR v.blob<>a.blob OR v.bytes<>a.size OR a.received IS NULL OR f.recorded<=b.closed
         OR c.kind<>'archive-filed'
         OR c.target<>(b.id||'/'||a.blob||'/'||f.version) LIMIT 1""").fetchone():
        raise ValueError("Archive filing does not match the authorized version")
