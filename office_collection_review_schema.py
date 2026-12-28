"""Append-only review history for employee collections in the Office ledger."""

import json

from central import encode
from office_files import sha


def pin(*values):
    return sha(encode(["collection-review/1", *values]).encode())


_TABLES = (
    "collection_cuts", "collection_sources", "collection_steps",
    "collection_checks", "collection_baselines",
)
SCHEMA = (
    """CREATE TABLE collection_cuts(
       id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32), project TEXT NOT NULL REFERENCES projects,
       mode TEXT NOT NULL CHECK(mode IN ('initial','increment')),
       pin TEXT NOT NULL UNIQUE CHECK(length(pin)=64), total INTEGER NOT NULL CHECK(total>0),
       frozen INTEGER NOT NULL UNIQUE REFERENCES changes)""",
    """CREATE UNIQUE INDEX collection_initial_cut ON collection_cuts(project) WHERE mode='initial'""",
    """CREATE TABLE collection_sources(
       cut TEXT NOT NULL REFERENCES collection_cuts, seq INTEGER NOT NULL CHECK(seq>=0),
       batch TEXT NOT NULL, position INTEGER NOT NULL,
       state TEXT NOT NULL CHECK(state IN ('received','withdrawn','missing','quarantined')),
       receipt INTEGER, stem TEXT NOT NULL, blob TEXT NOT NULL, size INTEGER NOT NULL,
       PRIMARY KEY(cut,batch,position), UNIQUE(cut,seq),
       FOREIGN KEY(batch,position) REFERENCES collection_items(batch,position))""",
    """CREATE INDEX collection_source_digest ON collection_sources(blob,cut)""",
    """CREATE INDEX collection_source_name ON collection_sources(cut,stem,blob)""",
    """CREATE INDEX collection_source_hash ON collection_sources(cut,blob)""",
    """CREATE INDEX collection_previous_source ON collection_sources(batch,position,state)""",
    """CREATE TABLE collection_steps(
       event INTEGER PRIMARY KEY REFERENCES changes, cut TEXT NOT NULL,
       batch TEXT NOT NULL, position INTEGER NOT NULL, kind TEXT NOT NULL
          CHECK(kind IN ('clean','discard','organize','confirm','reject','resolve','answer','file')),
       actor TEXT NOT NULL REFERENCES persons, audience TEXT NOT NULL CHECK(length(audience)=64),
       previous TEXT UNIQUE REFERENCES collection_steps(pin), payload TEXT NOT NULL,
       pin TEXT NOT NULL UNIQUE CHECK(length(pin)=64), doc TEXT REFERENCES docs,
       version TEXT REFERENCES versions,
       CHECK((kind='file')=(doc IS NOT NULL) AND (kind='file')=(version IS NOT NULL)),
       FOREIGN KEY(cut,batch,position) REFERENCES collection_sources(cut,batch,position))""",
    """CREATE INDEX collection_last_step ON collection_steps(cut,batch,position,event DESC)""",
    """CREATE INDEX collection_by_version ON collection_steps(version,event) WHERE kind='file'""",
    """CREATE TRIGGER collection_step_guard BEFORE INSERT ON collection_steps
       WHEN NEW.previous IS NOT (SELECT pin FROM collection_steps
         WHERE cut=NEW.cut AND batch=NEW.batch AND position=NEW.position ORDER BY event DESC LIMIT 1)
       OR NOT EXISTS(SELECT 1 FROM collection_sources s JOIN collection_items i
          ON i.batch=s.batch AND i.position=s.position
          WHERE s.cut=NEW.cut AND s.batch=NEW.batch AND s.position=NEW.position
          AND s.state='received' AND i.blob=s.blob AND i.size=s.size AND i.receipt=s.receipt
          AND ((NEW.kind<>'file' AND i.state='received') OR (NEW.kind='file'
            AND i.state='filed' AND i.doc=NEW.doc AND i.version=NEW.version)))
       BEGIN SELECT RAISE(ABORT,'Stale collection review'); END""",
    """CREATE TABLE collection_checks(
       draft TEXT PRIMARY KEY NOT NULL REFERENCES versions,
       actor TEXT NOT NULL REFERENCES persons, audience TEXT NOT NULL CHECK(length(audience)=64),
       epoch INTEGER NOT NULL, event INTEGER NOT NULL UNIQUE REFERENCES changes)""",
    """CREATE TABLE collection_baselines(
       event INTEGER PRIMARY KEY REFERENCES changes, cut TEXT NOT NULL REFERENCES collection_cuts,
       kind TEXT NOT NULL CHECK(kind IN ('verify','activate')),
       actor TEXT NOT NULL REFERENCES persons, audience TEXT NOT NULL CHECK(length(audience)=64),
       pin TEXT NOT NULL UNIQUE CHECK(length(pin)=64), payload TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX collection_one_activation ON collection_baselines(cut)
       WHERE kind='activate'""",
    *(
        f"""CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
         BEGIN SELECT RAISE(ABORT,'Immutable collection review history'); END"""
        for table in _TABLES for verb in ("DELETE", "UPDATE")
    ),
)


def cut_pin(project, mode, rows):
    return pin("freeze", project, mode, rows)


def check(db):
    installed = {
        tuple(r[0].split()) for r in db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name GLOB 'collection_*' AND sql IS NOT NULL"
        )
    }
    if any(tuple(stmt.split()) not in installed for stmt in SCHEMA):
        raise ValueError("Incomplete collection review schema")
    for table in _TABLES:
        if db.execute(f"PRAGMA foreign_key_check({table})").fetchone():
            raise ValueError("Detached collection review")
    events = {
        event: (kind, target, actor)
        for event, kind, target, actor in db.execute(
            "SELECT id,kind,target,actor FROM changes WHERE kind GLOB 'intake-review-*'"
        )
    }

    def take(event, kind, target, actor):
        if events.pop(event, None) != ("intake-review-" + kind, target, actor):
            raise ValueError("Detached collection review event")

    for cut, project, mode, expected, total, event, actor in db.execute(
        """SELECT s.*, c.actor FROM collection_cuts s JOIN changes c ON c.id=s.frozen"""
    ):
        rows = [tuple(r) for r in db.execute(
            """SELECT s.seq,s.batch,s.position,s.state,s.receipt,s.stem,s.blob,s.size,b.pin
               FROM collection_sources s JOIN collection_batches b ON b.id=s.batch
               JOIN collection_items i ON i.batch=s.batch AND i.position=s.position
               WHERE s.cut=? AND b.project=? AND s.blob=i.blob AND s.size=i.size
                 AND b.opened<? AND (s.state<>'received' OR s.receipt=i.receipt AND s.receipt<?)
               ORDER BY s.seq""", (cut, project, event, event)
        )]
        if len(rows) != total or cut_pin(project, mode, rows) != expected:
            raise ValueError("Changed collection snapshot")
        take(event, "freeze", cut + "/" + expected, actor)
    for event, cut, batch, pos, kind, actor, audience, previous, raw, expected, doc, version in db.execute(
        "SELECT * FROM collection_steps"
    ):
        if pin(event, cut, batch, pos, kind, actor, audience, previous, json.loads(raw), doc, version) != expected:
            raise ValueError("Changed collection review")
        take(event, kind, cut + "/" + batch + "/" + str(pos), actor)
    if db.execute(
        """SELECT 1 FROM collection_steps s JOIN collection_sources r
           ON r.cut=s.cut AND r.batch=s.batch AND r.position=s.position
           JOIN collection_cuts c ON c.id=s.cut
           LEFT JOIN collection_steps p ON p.pin=s.previous
           LEFT JOIN versions v ON v.id=s.version LEFT JOIN docs d ON d.id=v.doc
           JOIN collection_items i ON i.batch=s.batch AND i.position=s.position
           WHERE r.state<>'received' OR c.frozen>=s.event
           OR (p.pin IS NOT NULL AND (p.cut<>s.cut OR p.batch<>s.batch OR p.position<>s.position
                OR p.event>=s.event OR (p.actor=s.actor AND s.kind IN ('confirm','reject'))))
           OR s.kind IN ('confirm','reject') AND p.kind IS NOT 'organize'
           OR s.kind='answer' AND (p.kind IS NOT 'resolve' OR p.actor=s.actor)
           OR s.kind='organize' AND (p.kind IS NULL OR p.kind NOT IN ('clean','answer'))
           OR s.kind='file' AND (s.actor=p.actor OR p.event>=i.filed)
           OR s.kind='file' AND (p.kind IS NOT 'confirm' OR i.state<>'filed'
             OR s.version IS NOT i.version OR s.doc IS NOT i.doc OR s.doc<>v.doc
             OR v.blob<>r.blob OR v.bytes<>r.size OR d.project<>c.project) LIMIT 1"""
    ).fetchone():
        raise ValueError("Invalid collection source or approval")
    if db.execute(
        """SELECT 1 FROM collection_items i WHERE i.state='filed' AND NOT EXISTS(
            SELECT 1 FROM collection_steps s WHERE s.kind='file'
            AND s.batch=i.batch AND s.position=i.position) LIMIT 1"""
    ).fetchone():
        raise ValueError("Missing collection filing")
    if db.execute(
        """SELECT 1 FROM collection_checks k JOIN changes c ON c.id=k.event
           JOIN versions v ON v.id=k.draft LEFT JOIN reviews r ON r.draft=v.id
           WHERE c.kind<>'shelf-review-confirmed' OR c.actor<>k.actor OR k.actor=v.author
             OR k.actor IS NOT r.actor OR v.kind<>'draft' OR v.source NOT LIKE 'collection:%'
           LIMIT 1"""
    ).fetchone():
        raise ValueError("Invalid independent collection review")
    if db.execute(
        """SELECT 1 FROM versions v JOIN receipts lib
           ON lib.actor='@library' AND lib.op='shelf.doc' AND lib.nonce=v.doc
           LEFT JOIN reviews r ON r.draft=v.id
           LEFT JOIN collection_checks k ON k.draft=v.id
           LEFT JOIN receipts t ON t.actor=v.author AND t.op='shelf.origin' AND t.nonce=v.id
           WHERE v.kind='draft' AND v.source LIKE 'collection:%' AND (
             (r.draft IS NOT NULL AND k.draft IS NULL)
             OR json_extract(t.reply,'$.origin') IS NOT 'collection'
             OR json_extract(t.reply,'$.digest') IS NOT v.blob
             OR json_extract(t.reply,'$.doc') IS NOT v.doc
             OR NOT EXISTS(SELECT 1 FROM collection_steps s WHERE s.kind='file'
                 AND s.doc=v.doc AND s.version=v.id AND s.actor=v.author
                 AND v.source='collection:'||s.previous
                 AND json_extract(t.reply,'$.locator.pin')=s.previous))
           LIMIT 1"""
    ).fetchone():
        raise ValueError("Detached collection draft")
    for event, cut, kind, actor, audience, expected, raw in db.execute(
        "SELECT * FROM collection_baselines ORDER BY event"
    ):
        info = json.loads(raw)
        if pin(event, cut, kind, actor, audience, info) != expected:
            raise ValueError("Changed collection baseline")
        base = db.execute(
            "SELECT total FROM collection_cuts WHERE id=? AND mode='initial' AND frozen<?",
            (cut, event),
        ).fetchone()
        if not base:
            raise ValueError("Missing initial collection snapshot")
        if kind == "verify":
            if (len(info["entries"]) != base[0] or pin(info["entries"]) != info["inventory"]
                    or info["checkpoint"] >= event):
                raise ValueError("Invalid restored collection manifest")
        else:
            prior = db.execute(
                """SELECT pin,actor,payload FROM collection_baselines WHERE cut=?
                   AND kind='verify' AND event<? ORDER BY event DESC LIMIT 1""", (cut, event)
            ).fetchone()
            if not prior or prior[0] != info["verified"] or prior[1] == actor:
                raise ValueError("Missing independent baseline approval")
            receipt = json.loads(prior[2])
            if any(receipt[k] != info[k] for k in ("inventory", "backup", "checkpoint")):
                raise ValueError("Mismatched restored collection manifest")
        take(event, kind, cut, actor)
    if events:
        raise ValueError("Missing collection review history")
