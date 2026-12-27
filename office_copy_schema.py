"""Schema 16. Employee working copies are private until explicitly submitted.

Bytes use the quota, expiry, backup and recovery of the existing workspace.
Expiry removes private bytes, never the audit path to a reviewed document.
"""

SCHEMA = (
    """CREATE TABLE copy_edits(
        item TEXT PRIMARY KEY NOT NULL CHECK(length(item)=32),
        owner TEXT NOT NULL REFERENCES persons,
        doc TEXT NOT NULL REFERENCES docs,
        base TEXT NOT NULL REFERENCES versions,
        audience TEXT NOT NULL CHECK(length(audience)=64),
        previous TEXT UNIQUE REFERENCES copy_edits,
        original TEXT REFERENCES versions,
        reason TEXT,
        blob TEXT NOT NULL CHECK(length(blob)=64),
        size INTEGER NOT NULL CHECK(size>0 AND size<=262144000),
        expires REAL NOT NULL,
        saved INTEGER NOT NULL UNIQUE REFERENCES changes,
        CHECK(previous IS NULL OR original IS NULL),
        CHECK(reason IS NULL OR (previous IS NOT NULL AND length(trim(reason))>0)))""",
    """CREATE INDEX copy_actor ON copy_edits(owner,doc,saved)""",
    """CREATE TABLE copy_submissions(
       item TEXT PRIMARY KEY NOT NULL REFERENCES copy_edits,
       version TEXT NOT NULL REFERENCES versions,
       sent INTEGER NOT NULL UNIQUE REFERENCES changes)""",
    """CREATE INDEX copy_destination ON copy_submissions(version)""",
    """CREATE TABLE copy_ends(
       item TEXT PRIMARY KEY NOT NULL REFERENCES copy_edits,
       ended INTEGER NOT NULL UNIQUE REFERENCES changes)""",
    """CREATE TRIGGER copy_end_guard BEFORE INSERT ON copy_ends WHEN NOT EXISTS(
       SELECT 1 FROM copy_edits p JOIN changes c ON c.id=NEW.ended
         JOIN workspaces w ON w.id=p.item
       WHERE p.item=NEW.item AND c.actor=p.owner AND c.target=p.item AND c.kind='copy-ended'
         AND p.saved<c.id AND p.expires>c.at
         AND NOT EXISTS(SELECT 1 FROM copy_edits n WHERE n.previous=p.item)
         AND NOT EXISTS(SELECT 1 FROM copy_submissions s WHERE s.item=p.item))
       BEGIN SELECT RAISE(ABORT,'Inactive personal change'); END""",
    """CREATE TRIGGER copy_bind BEFORE INSERT ON copy_edits WHEN
       NOT EXISTS(SELECT 1 FROM versions v JOIN workspaces w ON w.id=NEW.item
          JOIN workspace_objects o ON w.id=o.item JOIN changes c ON c.id=NEW.saved
          WHERE v.id=NEW.base AND v.doc=NEW.doc AND v.kind='published'
          AND w.owner=NEW.owner AND w.expires=NEW.expires AND w.task IS NULL
          AND w.source_signature='desk-copy:'||NEW.audience
          AND o.blob=NEW.blob AND o.size=NEW.size
          AND c.actor=NEW.owner AND c.kind='copy-saved' AND c.target=NEW.item)
       OR NEW.previous IS NOT NULL AND NOT EXISTS(
          SELECT 1 FROM copy_edits p WHERE p.item=NEW.previous AND p.doc=NEW.doc
          AND p.owner=NEW.owner AND p.saved<NEW.saved AND p.audience=NEW.audience
          AND (p.base=NEW.base)=(NEW.reason IS NULL)
          AND NOT EXISTS(SELECT 1 FROM copy_ends x WHERE x.item=p.item)
          AND NOT EXISTS(SELECT 1 FROM copy_submissions x WHERE x.item=p.item))
       OR NEW.original IS NOT NULL AND NOT EXISTS(
          SELECT 1 FROM versions v WHERE v.id=NEW.original AND v.doc=NEW.doc
          AND v.author=NEW.owner AND v.kind='draft' AND v.parent=NEW.base
          AND v.blob=NEW.blob AND v.bytes=NEW.size)
       BEGIN SELECT RAISE(ABORT,'Invalid private edit'); END""",
    """CREATE TRIGGER copy_submit BEFORE INSERT ON copy_submissions WHEN NOT EXISTS(
        SELECT 1 FROM copy_edits p JOIN versions v ON p.doc=v.doc JOIN changes c ON c.id=NEW.sent
        WHERE p.item=NEW.item AND v.id=NEW.version AND v.blob=p.blob AND v.bytes=p.size
        AND ((v.kind='draft' AND v.author=p.owner AND v.parent=p.base) OR v.id=p.base)
        AND c.kind='copy-submitted' AND c.target=p.item AND c.actor=p.owner AND p.saved<c.id
        AND NOT EXISTS(SELECT 1 FROM copy_ends x WHERE x.item=p.item)
        AND NOT EXISTS(SELECT 1 FROM copy_edits next_copy WHERE next_copy.previous=p.item))
        BEGIN SELECT RAISE(ABORT,'Invalid copy submission'); END""",
    *(
        f"""CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
           BEGIN SELECT RAISE(ABORT,'Immutable working history'); END"""
        for table in ("copy_edits", "copy_submissions", "copy_ends")
        for verb in ("UPDATE", "DELETE")
    ),
)


def check(db):
    installed = {
        tuple(row[0].split())
        for row in db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name GLOB 'copy_*' AND sql IS NOT NULL"
        )
    }
    if any(tuple(stmt.split()) not in installed for stmt in SCHEMA):
        raise ValueError("Incomplete private history schema")
    for table, name, ref in (
        ("copy_edits", "copy-saved", "saved"),
        ("copy_submissions", "copy-submitted", "sent"),
        ("copy_ends", "copy-ended", "ended"),
    ):
        if db.execute(f"PRAGMA foreign_key_check({table})").fetchone():
            raise ValueError("Detached working copy")
        if db.execute(
            f"""SELECT 1 FROM changes c LEFT JOIN {table} p ON c.id=p.{ref}
            WHERE c.kind=? AND (p.item IS NULL OR c.target<>p.item) LIMIT 1""",
            (name,),
        ).fetchone():
            raise ValueError("Missing private history")
    if db.execute("""SELECT 1 FROM copy_edits p JOIN versions v ON v.id=p.base
         JOIN changes c ON c.id=p.saved LEFT JOIN copy_edits r ON r.item=p.previous
         LEFT JOIN versions x ON x.id=p.original
         LEFT JOIN workspaces w ON w.id=p.item LEFT JOIN workspace_objects o ON o.item=p.item
         WHERE v.doc<>p.doc OR v.kind<>'published' OR c.actor<>p.owner OR c.kind<>'copy-saved'
         OR c.target<>p.item OR c.at>=p.expires
         OR (r.item IS NOT NULL AND (r.owner<>p.owner OR r.doc<>p.doc OR r.saved>=p.saved OR r.audience<>p.audience
             OR (r.base=p.base)<>(p.reason IS NULL)
             OR EXISTS(SELECT 1 FROM copy_submissions y WHERE r.item=y.item)))
         OR (x.id IS NOT NULL AND (x.kind<>'draft' OR x.doc<>p.doc OR x.author<>p.owner
             OR x.parent IS NOT p.base OR x.blob<>p.blob OR x.bytes<>p.size))
         OR (w.id IS NOT NULL AND (p.owner<>w.owner OR p.blob IS NOT o.blob OR p.size IS NOT o.size
            OR w.source_signature IS NOT 'desk-copy:'||p.audience OR w.task IS NOT NULL OR w.expires<>p.expires))
         LIMIT 1""").fetchone():
        raise ValueError("Invalid edit ancestry or private object")
    if db.execute("""SELECT 1 FROM copy_submissions x JOIN versions v ON v.id=x.version
         JOIN copy_edits p ON p.item=x.item JOIN changes c ON c.id=x.sent
         WHERE v.doc<>p.doc OR v.blob<>p.blob OR v.bytes<>p.size
         OR NOT ((v.kind='draft' AND v.author=p.owner AND v.parent IS p.base) OR v.id=p.base)
         OR c.kind<>'copy-submitted' OR c.target<>p.item OR c.actor<>p.owner OR p.saved>=c.id
         LIMIT 1""").fetchone():
        raise ValueError("Broken working copy provenance")
    if db.execute("""SELECT 1 FROM copy_ends x JOIN copy_edits p ON p.item=x.item
           JOIN changes c ON x.ended=c.id WHERE p.saved>=c.id OR c.actor<>p.owner
           OR c.kind<>'copy-ended' OR c.target<>p.item OR p.expires<=c.at
           OR EXISTS(SELECT 1 FROM copy_edits r WHERE r.previous=p.item)
           OR EXISTS(SELECT 1 FROM copy_submissions s WHERE s.item=p.item)
           LIMIT 1""").fetchone():
        raise ValueError("Invalid end of private editing")
    # A private payload reference retires in the transaction that replaces,
    # submits or ends a copy, or during the normal expiry sweep. Losing an
    # active object in an incomplete restore must never look like retirement.
    if db.execute("""SELECT 1 FROM copy_edits p
           LEFT JOIN workspaces w ON w.id=p.item
           LEFT JOIN copy_edits r ON r.previous=p.item
           LEFT JOIN copy_submissions s ON s.item=p.item
           LEFT JOIN copy_ends e ON e.item=p.item
           WHERE (r.item IS NOT NULL)+(s.item IS NOT NULL)+(e.item IS NOT NULL)+(w.id IS NOT NULL)>1
           OR (w.id IS NULL AND r.item IS NULL AND s.item IS NULL AND e.item IS NULL
             AND NOT EXISTS(SELECT 1 FROM changes c WHERE c.kind='workspace-expire'
               AND c.target='workspaces' AND c.actor='local-operator' AND c.at>=p.expires AND c.id>p.saved))
           LIMIT 1""").fetchone():
        raise ValueError("Missing or duplicated private working state")
    if db.execute("""SELECT 1 FROM workspaces w WHERE w.source_signature LIKE 'desk-copy:%'
           AND NOT EXISTS(SELECT 1 FROM copy_edits r WHERE r.item=w.id) LIMIT 1""").fetchone():
        raise ValueError("Missing copy metadata")
