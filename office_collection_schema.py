"""Schema 17. Employee delivery remains separate from short-lived workspaces."""

from hashlib import sha256
from central import encode

CHUNK = 4 << 20
MAX_FILES = 500

SCHEMA = (
    """CREATE TABLE collection_batches(
       id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32),
       project TEXT NOT NULL REFERENCES projects CHECK(project IN ('lib-jb','lib-prk')),
       owner TEXT NOT NULL REFERENCES persons, receiver TEXT NOT NULL REFERENCES persons,
       nonce TEXT NOT NULL CHECK(length(nonce)=32),
       audience TEXT NOT NULL CHECK(length(audience)=64), pin TEXT NOT NULL CHECK(length(pin)=64),
       note TEXT NOT NULL, purpose TEXT NOT NULL, current TEXT NOT NULL,
       files INTEGER NOT NULL CHECK(files BETWEEN 1 AND 500), logical INTEGER NOT NULL CHECK(logical>0),
       opened INTEGER NOT NULL UNIQUE REFERENCES changes, created REAL NOT NULL,
       UNIQUE(project,owner,nonce))""",
    """CREATE INDEX collection_mine ON collection_batches(project,owner,opened)""",
    """CREATE INDEX collection_queue ON collection_batches(project,opened)""",
    """CREATE TABLE collection_items(
       batch TEXT NOT NULL REFERENCES collection_batches, position INTEGER NOT NULL CHECK(position>=0),
       path TEXT NOT NULL, name TEXT NOT NULL,
       size INTEGER NOT NULL CHECK(size BETWEEN 1 AND 262144000),
       blob TEXT NOT NULL CHECK(length(blob)=64 AND blob NOT GLOB '*[^0-9a-f]*'),
       state TEXT NOT NULL DEFAULT 'missing'
         CHECK(state IN ('missing','received','quarantined','withdrawn','filed')),
       offset INTEGER NOT NULL DEFAULT 0 CHECK(offset BETWEEN 0 AND size),
       receipt INTEGER UNIQUE REFERENCES changes, received REAL,
       isolated INTEGER UNIQUE REFERENCES changes,
       withdrawn INTEGER UNIQUE REFERENCES changes, reason TEXT,
       doc TEXT REFERENCES docs, version TEXT REFERENCES versions, filed INTEGER UNIQUE REFERENCES changes,
       correction INTEGER UNIQUE REFERENCES changes,
       PRIMARY KEY(batch,position),
       CHECK((receipt IS NULL)=(received IS NULL)),
       CHECK((receipt IS NOT NULL)+(isolated IS NOT NULL)=(offset=size)),
       CHECK((state='missing' AND offset<size)
          OR (state='withdrawn' AND offset IN (0,size))
          OR (state IN ('received','filed') AND receipt IS NOT NULL)
          OR (state='quarantined' AND isolated IS NOT NULL)),
       CHECK((state='withdrawn')=(withdrawn IS NOT NULL)),
       CHECK((state='filed')=(filed IS NOT NULL) AND (doc IS NULL)=(filed IS NULL)
          AND (version IS NULL)=(filed IS NULL)),
       CHECK(correction IS NULL OR state='filed'),
       CHECK((correction IS NULL AND withdrawn IS NULL)=(reason IS NULL)))""",
    """CREATE INDEX collection_original ON collection_items(blob) WHERE offset=size""",
    """CREATE TABLE collection_parts(
       batch TEXT NOT NULL, position INTEGER NOT NULL,
       offset INTEGER NOT NULL CHECK(offset>=0 AND offset%4194304=0),
       blob TEXT NOT NULL CHECK(length(blob)=64 AND blob NOT GLOB '*[^0-9a-f]*'),
       accepted INTEGER NOT NULL UNIQUE REFERENCES changes,
       PRIMARY KEY(batch,position,offset),
       FOREIGN KEY(batch,position) REFERENCES collection_items(batch,position))""",
    """CREATE INDEX collection_piece ON collection_parts(blob)""",
    """CREATE TABLE collection_notes(
       batch TEXT NOT NULL REFERENCES collection_batches, note TEXT NOT NULL,
       event INTEGER PRIMARY KEY REFERENCES changes)""",
    """CREATE INDEX collection_note_order ON collection_notes(batch,event)""",
    """CREATE TRIGGER collection_item_update BEFORE UPDATE ON collection_items
       WHEN NEW.batch<>OLD.batch OR NEW.position<>OLD.position OR NEW.path<>OLD.path
          OR NEW.name<>OLD.name OR NEW.size<>OLD.size OR NEW.blob<>OLD.blob
          OR OLD.state='withdrawn' OR OLD.correction IS NOT NULL
          OR (OLD.state<>'missing' AND (NEW.offset<>OLD.offset
              OR NEW.receipt IS NOT OLD.receipt OR NEW.received IS NOT OLD.received
              OR NEW.isolated IS NOT OLD.isolated))
          OR (OLD.state='received' AND NEW.state NOT IN ('withdrawn','filed'))
          OR (OLD.state='quarantined' AND NEW.state<>'withdrawn')
          OR (OLD.state='filed' AND (NEW.filed IS NOT OLD.filed OR NEW.doc IS NOT OLD.doc
              OR NEW.version IS NOT OLD.version OR NEW.correction IS NULL))
          OR (OLD.state='missing' AND NEW.state='filed')
       BEGIN SELECT RAISE(ABORT,'Invalid collection transition'); END""",
    *(
        f"""CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
           BEGIN SELECT RAISE(ABORT,'Immutable delivery history'); END"""
        for table in ("collection_batches", "collection_notes", "collection_items")
        for verb in (("DELETE",) if table == "collection_items" else ("DELETE", "UPDATE"))
    ),
)


def _digest(data):
    return sha256(encode(data).encode()).hexdigest()


def batch_id(actor, project, nonce):
    return _digest(["desk-collection/1", actor, project, nonce])[:32]


def manifest_pin(batch, receiver, audience, note, purpose, current, rows):
    return _digest(["selected/1", batch, receiver, audience, note, purpose, current, rows])


def check(db):
    """Refuse incomplete ledgers, forged delivery states and detached evidence."""
    installed = {
        tuple(r[0].split()) for r in db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name GLOB 'collection_*' AND sql IS NOT NULL"
        )
    }
    if any(tuple(s.split()) not in installed for s in SCHEMA):
        raise ValueError("Incomplete collection schema")
    for table in ("collection_batches","collection_items","collection_parts","collection_notes"):
        if db.execute(f"PRAGMA foreign_key_check({table})").fetchone():
            raise ValueError("Detached employee delivery")

    for b, owner, project, nonce, receiver, route, pin, note, purpose, current, count, logical in db.execute(
        """SELECT id,owner,project,nonce,receiver,audience,pin,note,purpose,current,files,logical
           FROM collection_batches"""
    ):
        rows = [tuple(r) for r in db.execute(
            """SELECT position,path,name,size,blob FROM collection_items
               WHERE batch=? ORDER BY position""", (b,)
        )]
        if (
            b != batch_id(owner, project, nonce) or len(rows) != count
            or any(r[0] != i for i, r in enumerate(rows))
            or sum(r[3] for r in rows) != logical
            or pin != manifest_pin(b, receiver, route, note, purpose, current, rows)
        ):
            raise ValueError("Damaged employee manifest")
    if db.execute("""SELECT 1 FROM collection_batches b JOIN changes c ON b.opened=c.id
         WHERE c.actor<>b.owner OR c.at<>b.created OR c.kind<>'collection-begin'
         OR c.target<>b.id||'/'||b.pin LIMIT 1""").fetchone():
        raise ValueError("Missing collection opening")
    if db.execute("""SELECT 1 FROM collection_items i JOIN collection_batches b ON i.batch=b.id
         LEFT JOIN versions v ON i.version=v.id LEFT JOIN docs d ON i.doc=d.id
         LEFT JOIN changes c ON i.receipt=c.id
         WHERE i.received IS NOT c.at
           OR (i.filed IS NOT NULL AND (v.doc<>i.doc OR d.project<>b.project OR
               v.blob<>i.blob OR v.bytes<>i.size OR i.receipt>=i.filed))
           OR (i.correction IS NOT NULL AND i.correction<=i.filed)
           OR (i.withdrawn IS NOT NULL AND i.withdrawn<=coalesce(i.receipt,i.isolated,0))
           OR (CASE WHEN i.state='missing' THEN i.offset ELSE 0 END)<>
               (SELECT count(*)*4194304 FROM collection_parts p WHERE p.batch=i.batch
                   AND p.position=i.position) LIMIT 1""").fetchone():
        raise ValueError("Inconsistent collection item")
    if db.execute("""SELECT 1 FROM collection_parts p JOIN collection_items i USING(batch,position)
         JOIN collection_batches b ON i.batch=b.id JOIN changes c ON c.id=p.accepted
         WHERE p.offset>=i.offset OR c.kind<>'collection-part' OR c.actor<>b.owner
           OR c.target<>p.batch||'/'||p.position||'/'||p.offset||'/'||p.blob
           OR c.id<=b.opened LIMIT 1""").fetchone():
        raise ValueError("Inconsistent delivery progress")
    if db.execute("""SELECT 1 FROM collection_notes n JOIN collection_batches b ON n.batch=b.id
         JOIN changes c ON n.event=c.id WHERE c.kind<>'collection-note' OR c.actor<>b.owner
           OR c.id<=b.opened OR c.target<>n.batch LIMIT 1""").fetchone():
        raise ValueError("Inconsistent collection notes")
    counts = {
        "begin": "SELECT count(*) FROM collection_batches",
        "note": "SELECT count(*) FROM collection_notes",
    }
    for field, kind in (
        ("receipt", "received"), ("isolated", "quarantined"), ("withdrawn", "withdrawn"),
        ("filed", "filed"), ("correction", "correction")
    ):
        counts[kind] = f"SELECT count({field}) FROM collection_items"
        if db.execute(f"""SELECT 1 FROM collection_items i JOIN collection_batches b ON i.batch=b.id
             JOIN changes c ON c.id=i.{field} WHERE c.kind<>? OR c.id<=b.opened
             OR (?<>'filed' AND c.actor<>b.owner)
             OR c.target<>i.batch||'/'||i.position||'/'||i.blob LIMIT 1""",
             ("collection-"+kind, kind)).fetchone():
            raise ValueError("Damaged collection receipt")
    # Existing archives predate the event. Never synthesize a historical write.
    from office_applicability import applies, evidence
    seen = set()
    for target, owner, batch, pin, note, actor in db.execute(
        """SELECT c.target,b.owner,b.id,b.pin,b.note,c.actor FROM changes c
           LEFT JOIN collection_batches b ON b.id=substr(c.target,1,instr(c.target,'/')-1)
           WHERE c.kind='collection-applicability-v1'"""
    ):
        labels = applies(note)
        if (not batch or not labels or owner != actor or batch in seen
                or evidence(batch, pin, labels) != target):
            raise ValueError("Damaged applicability evidence")
        seen.add(batch)
    observed = dict(db.execute(
        "SELECT kind,count(*) FROM changes WHERE kind GLOB 'collection-*' GROUP BY kind"
    ))
    if any(observed.get("collection-"+k,0) != db.execute(sql).fetchone()[0] for k, sql in counts.items()):
        raise ValueError("Missing delivery evidence")
