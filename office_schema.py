"""Schema additive to the existing single Central ledger. Version 0 is the original demo."""

import hashlib
import json
import re
from pathlib import Path
from office_storage import snapshot

from office_archive_schema import SCHEMA as ARCHIVE_SCHEMA, check as check_archive

from office_copy_schema import SCHEMA as COPY_SCHEMA, check as check_copies

from office_collection_schema import SCHEMA as COLLECTION_SCHEMA, check as check_collection
from office_collection_review_schema import SCHEMA as COLLECTION_REVIEW_SCHEMA, check as check_collection_review

VERSION = 17
DDL = """
CREATE TABLE persons(id TEXT PRIMARY KEY);
CREATE TABLE projects(id TEXT PRIMARY KEY);
CREATE TABLE members(person TEXT REFERENCES persons, project TEXT REFERENCES projects, PRIMARY KEY(person,project));
CREATE TABLE teams(id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects);
CREATE TABLE team_members(person TEXT REFERENCES persons, team TEXT REFERENCES teams, PRIMARY KEY(person,team));
CREATE TABLE auth(token TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES persons, expires REAL NOT NULL);
CREATE TABLE docs(id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects, title TEXT NOT NULL, head TEXT, epoch INTEGER NOT NULL DEFAULT 0);
CREATE TABLE versions(id TEXT PRIMARY KEY, doc TEXT NOT NULL REFERENCES docs, parent TEXT, source TEXT NOT NULL, author TEXT NOT NULL REFERENCES persons, kind TEXT NOT NULL, blob TEXT NOT NULL, bytes INTEGER NOT NULL, created REAL NOT NULL);
CREATE INDEX versions_doc ON versions(doc,created);
CREATE TABLE reviews(draft TEXT PRIMARY KEY REFERENCES versions, actor TEXT NOT NULL REFERENCES persons, reviewed REAL NOT NULL);
CREATE TABLE grants(doc TEXT REFERENCES docs, whom TEXT, action TEXT, expires REAL, PRIMARY KEY(doc,whom,action));
CREATE TABLE requests(id TEXT PRIMARY KEY, doc TEXT REFERENCES docs, actor TEXT NOT NULL REFERENCES persons, action TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE receipts(actor TEXT, op TEXT, nonce TEXT, digest TEXT NOT NULL, reply TEXT NOT NULL, PRIMARY KEY(actor,op,nonce));
CREATE TABLE changes(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE work(task INTEGER PRIMARY KEY REFERENCES tasks, selector TEXT NOT NULL, doc TEXT NOT NULL REFERENCES docs, pinned TEXT, deadline REAL NOT NULL, budget INTEGER NOT NULL, adapter TEXT NOT NULL, last_sig TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', cursor INTEGER NOT NULL DEFAULT 0);
CREATE INDEX work_deps ON work(doc,selector);
CREATE TABLE observations(attempt INTEGER PRIMARY KEY REFERENCES attempts, doc TEXT NOT NULL, version TEXT, sig TEXT NOT NULL);
CREATE TABLE projections(mail INTEGER PRIMARY KEY REFERENCES mail, doc TEXT NOT NULL, source TEXT);
CREATE TABLE workspaces(id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES persons, task INTEGER REFERENCES tasks, title TEXT NOT NULL, bytes BLOB NOT NULL, expires REAL NOT NULL, source_signature TEXT);
CREATE TABLE proposals(id TEXT PRIMARY KEY, actor TEXT NOT NULL REFERENCES persons, doc TEXT NOT NULL REFERENCES docs, version TEXT NOT NULL REFERENCES versions, dest TEXT NOT NULL, purpose TEXT NOT NULL, payload BLOB NOT NULL, digest TEXT NOT NULL, expires REAL NOT NULL, risk TEXT NOT NULL, state TEXT NOT NULL, terminal TEXT);
CREATE TABLE connectors(id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects, revision INTEGER NOT NULL, value TEXT NOT NULL, online INTEGER NOT NULL);
CREATE TABLE syncs(actor TEXT, source TEXT REFERENCES connectors, cursor INTEGER NOT NULL, PRIMARY KEY(actor,source));
CREATE TABLE tool_audit(id INTEGER PRIMARY KEY, actor TEXT, task INTEGER, op TEXT, sources TEXT, at REAL);
PRAGMA user_version=1;
"""


# The older version-1 layout remains the input to a small, atomic upgrade.
# The binding belongs to the draft, so clearing temporary bytes does not erase
# its dependency. An absent row for a workspace draft means unresolved.
BASIS = """
CREATE TABLE draft_basis(
    draft TEXT PRIMARY KEY REFERENCES versions(id),
    task INTEGER REFERENCES work(task),
    source_signature TEXT,
    CHECK((task IS NULL) = (source_signature IS NULL))
)
"""


WORKSPACE_OBJECTS = """
CREATE TABLE workspace_objects(
    item TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
    blob TEXT NOT NULL,
    size INTEGER NOT NULL CHECK(size>0)
)
"""


# Each statement runs inside migrate's transaction (executescript would
# commit the previous migration). A v3 database has no implicit releases.
RELEASE_SCHEMA = (
    """CREATE TABLE project_entities(
       project TEXT PRIMARY KEY REFERENCES projects,
       entity TEXT NOT NULL)""",
    """CREATE TABLE release_plans(
       doc TEXT PRIMARY KEY REFERENCES docs,
       reviewers TEXT NOT NULL REFERENCES teams,
       recipients TEXT NOT NULL REFERENCES teams,
       purpose TEXT NOT NULL, arity INTEGER NOT NULL CHECK(arity BETWEEN 1 AND 8),
       reusable INTEGER NOT NULL CHECK(reusable IN (0,1)), template TEXT REFERENCES release_plans,
       CHECK(reusable=0 OR template IS NULL))""",
    """CREATE TABLE release_slots(
       doc TEXT NOT NULL REFERENCES release_plans, slot TEXT NOT NULL,
       source TEXT NOT NULL REFERENCES docs, topic TEXT NOT NULL,
       team TEXT NOT NULL REFERENCES teams, connector TEXT REFERENCES connectors,
       PRIMARY KEY(doc,slot), UNIQUE(doc,source,topic), CHECK(doc<>source))""",
    """CREATE INDEX by_source_doc ON release_slots(source,topic)""",
    """CREATE TABLE attestations(
       id INTEGER PRIMARY KEY REFERENCES changes,
       doc TEXT NOT NULL, slot TEXT NOT NULL, issuer TEXT NOT NULL REFERENCES persons,
       version TEXT REFERENCES versions, field_event INTEGER REFERENCES events,
       epoch INTEGER NOT NULL, expires REAL, anchor TEXT, value_digest TEXT,
       FOREIGN KEY(doc,slot) REFERENCES release_slots(doc,slot),
       CHECK((expires IS NULL)=(version IS NULL)
         AND (expires IS NULL)=(field_event IS NULL) AND (expires IS NULL)=(value_digest IS NULL)))""",
    """CREATE INDEX latest_attestation ON attestations(doc,slot,id DESC)""",
    """CREATE TABLE review_evidence(
       draft TEXT PRIMARY KEY REFERENCES reviews,
       evidence TEXT NOT NULL, epoch INTEGER NOT NULL, expires REAL)""",
    """CREATE INDEX by_change_target ON changes(kind,target,id DESC)""",
    """CREATE INDEX proposal_progress ON proposals(doc,state,version)""",
)


# Existing decisions have no onward scope. Shift marks contain only action
# fingerprints, never document names, field values, or generated instructions.
CONTINUITY_SCHEMA = (
    """ALTER TABLE release_slots ADD COLUMN upstream INTEGER NOT NULL
       DEFAULT 0 CHECK(upstream IN (0,1))""",
    "ALTER TABLE attestations ADD COLUMN onward TEXT",
    """CREATE TABLE shift_marks(
        actor TEXT PRIMARY KEY REFERENCES persons,
        revision INTEGER NOT NULL REFERENCES changes, fingerprints TEXT NOT NULL)""",
    "CREATE INDEX actor_changes ON changes(actor,id)",
)


# Older writers cannot evaluate this restriction and must not open v6.
# A null rule preserves the exact v5 policy and receipt format.
ERP_SCHEMA = (
    """ALTER TABLE release_slots ADD COLUMN erp TEXT
       CHECK(erp IS NULL OR (upstream=0 AND connector IS NULL))""",
)


# Only pre-registered direct uses may opt in. Older writers must never
# interpret a scoped approval as a plain, exact-version approval.
RECORD_SCHEMA = (
    """ALTER TABLE release_slots ADD COLUMN record TEXT
       CHECK(record IS NULL OR (upstream=0 AND connector IS NULL AND erp IS NULL))""",
    """CREATE TABLE record_checks(
       decision INTEGER NOT NULL REFERENCES attestations, version TEXT NOT NULL REFERENCES versions,
       change_id INTEGER NOT NULL REFERENCES changes, projection TEXT,
       outcome TEXT NOT NULL CHECK(outcome IN ('issued','unchanged','changed','unverified','restored')),
       PRIMARY KEY(decision,version), UNIQUE(decision,change_id),
       CHECK((projection IS NOT NULL)=(outcome IN ('issued','unchanged','changed'))))""",
)


# Comparison policy belongs to the target. A prior release never implicitly
# acquires a rule. Prevent older writers from silently dropping it on reuse.
COMPARISON_SCHEMA = ("ALTER TABLE release_plans ADD COLUMN checks TEXT",)


ACTIVE_REVIEW = """CREATE UNIQUE INDEX active_review_draft ON review_assignments(draft)
       WHERE stage IN ('invited','accepted')"""


# Permission for a joint check is a separate, optional part of a single
# source release. No pre-existing document, shift mark or role opts in.
SHARED_WORK_SCHEMA = (
    # Only a rejoin of this person's own route invalidates that route token.
    "ALTER TABLE team_members ADD COLUMN joined INTEGER REFERENCES changes(id)",
    """ALTER TABLE attestations ADD COLUMN shared TEXT
       CHECK(shared IS NULL OR (expires IS NOT NULL AND onward IS NULL))""",
    "ALTER TABLE shift_marks ADD COLUMN return_at REAL",
    """CREATE TABLE review_assignments(
        id TEXT PRIMARY KEY,
        doc TEXT NOT NULL REFERENCES release_plans,
        draft TEXT NOT NULL REFERENCES versions,
        sender TEXT NOT NULL REFERENCES persons,
        reviewer TEXT NOT NULL REFERENCES persons,
        basis TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        expires REAL NOT NULL,
        stage TEXT NOT NULL CHECK(stage IN
            ('invited','accepted','declined','withdrawn','reviewed','superseded')),
        revision INTEGER NOT NULL REFERENCES changes,
        CHECK(sender<>reviewer)
    )""",
    ACTIVE_REVIEW,
    "CREATE INDEX review_history ON review_assignments(draft,revision)",
    "CREATE INDEX assigned_to ON review_assignments(reviewer,stage,expires)",
    "CREATE INDEX requested_by ON review_assignments(sender,stage,expires)",
)


# A contact is an opt-in way to find an existing counterpart. A team
# membership by itself must not publish anybody's identity.
ACTIVE_CONTACT = """CREATE UNIQUE INDEX current_contact
      ON contact_offers(actor,doc,role,slot) WHERE closed IS NULL"""
CONTACT_SCHEMA = (
    """CREATE TABLE contact_offers(
      id TEXT PRIMARY KEY,
      actor TEXT NOT NULL REFERENCES persons,
      doc TEXT NOT NULL REFERENCES release_plans,
      role TEXT NOT NULL CHECK(role IN ('source','recipient','reviewer')),
      slot TEXT NOT NULL, scope TEXT NOT NULL, expires REAL NOT NULL,
      issued INTEGER NOT NULL UNIQUE REFERENCES changes,
      closed INTEGER REFERENCES changes,
      CHECK((role='reviewer')=(slot='')),
      CHECK(closed IS NULL OR closed>issued))""",
    ACTIVE_CONTACT,
    "CREATE INDEX contacts_for ON contact_offers(doc,role,slot,expires) WHERE closed IS NULL",
    "CREATE INDEX contacts_history ON contact_offers(actor,doc,role,slot,issued DESC)",
)


# One volunteer for the exact set of confirmed comparisons. A fresh
# statement has a different binding even if the values happen to match.
OPEN_FOLLOWUP = """CREATE UNIQUE INDEX one_followup
    ON followups(binding) WHERE closed IS NULL"""
FOLLOWUP_SCHEMA = (
    """CREATE TABLE followups(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES persons,
        binding TEXT NOT NULL, members TEXT NOT NULL, consent TEXT NOT NULL,
        check_at REAL NOT NULL, wait_doc TEXT, wait_slot TEXT,
        opened INTEGER NOT NULL UNIQUE REFERENCES changes,
        revision INTEGER NOT NULL REFERENCES changes,
        closed TEXT CHECK(closed IN ('released','superseded')),
        FOREIGN KEY(wait_doc, wait_slot) REFERENCES release_slots(doc, slot),
        CHECK((wait_doc IS NULL)=(wait_slot IS NULL)),
        CHECK(opened<=revision))""",
    OPEN_FOLLOWUP,
    "CREATE INDEX my_followups ON followups(owner,opened DESC)",
    "CREATE INDEX check_followups ON followups(check_at) WHERE closed IS NULL",
    "CREATE INDEX followup_history ON followups(binding,opened DESC)",
)


# Only connector checkpoints and private provenance are durable. Provider
# credentials, live permissions and authoritative ERP values are never stored.
DRIVE_SCHEMA = (
    """CREATE TABLE drive_feeds(
        id TEXT PRIMARY KEY, channel TEXT NOT NULL, generation INTEGER NOT NULL,
        owner TEXT NOT NULL REFERENCES persons, login TEXT NOT NULL,
        scope TEXT NOT NULL, version TEXT NOT NULL REFERENCES versions,
        epoch INTEGER NOT NULL, expires REAL NOT NULL,
        scan TEXT, revoked INTEGER REFERENCES changes, UNIQUE(channel,generation))""",
    "CREATE UNIQUE INDEX one_drive_grant ON drive_feeds(channel) WHERE revoked IS NULL",
    """CREATE TABLE drive_runs(
        id TEXT PRIMARY KEY, feed TEXT NOT NULL REFERENCES drive_feeds, remote TEXT,
        edition TEXT, pin TEXT, bytes INTEGER, item TEXT UNIQUE, report TEXT,
        state TEXT NOT NULL CHECK(state IN
            ('page','read','assemble','inspect','complete','cancelled','blocked','retired')),
        cursor TEXT, progress INTEGER NOT NULL DEFAULT 0 CHECK(progress>=0),
        tries INTEGER NOT NULL DEFAULT 0 CHECK(tries>=0), error TEXT,
        opened INTEGER UNIQUE NOT NULL REFERENCES changes,
        revision INTEGER NOT NULL REFERENCES changes)""",
    """CREATE UNIQUE INDEX one_drive_transfer ON drive_runs(feed,remote)
        WHERE state NOT IN ('retired','cancelled','blocked')""",
    """CREATE TABLE drive_entries(
        feed TEXT NOT NULL REFERENCES drive_feeds, remote TEXT NOT NULL,
        seen TEXT NOT NULL REFERENCES drive_runs, name TEXT NOT NULL, kind TEXT NOT NULL,
        bytes INTEGER NOT NULL, edition TEXT NOT NULL, delta TEXT NOT NULL,
        PRIMARY KEY(feed,remote))""",
    "CREATE INDEX drive_seen ON drive_entries(seen,remote)",
    """CREATE TABLE drive_pages(
        run TEXT NOT NULL REFERENCES drive_runs, position TEXT NOT NULL, content TEXT NOT NULL,
        PRIMARY KEY(run,position))""",
    """CREATE TABLE drive_parts(
        run TEXT NOT NULL REFERENCES drive_runs, offset INTEGER NOT NULL,
        blob TEXT NOT NULL, bytes INTEGER NOT NULL CHECK(bytes>0), PRIMARY KEY(run,offset))""",
)


STAFF_SCHEMA = (
    """CREATE TABLE staff(
        person TEXT PRIMARY KEY REFERENCES persons, active INTEGER NOT NULL CHECK(active IN (0,1)),
        revision INTEGER NOT NULL REFERENCES changes(id))""",
    """CREATE TABLE staff_sources(
        person TEXT NOT NULL REFERENCES staff, company TEXT NOT NULL,
        provider TEXT NOT NULL CHECK(provider IN ('wedrive','inventory')),
        subject TEXT NOT NULL COLLATE NOCASE, team TEXT NOT NULL REFERENCES teams,
        PRIMARY KEY(person,company,provider), UNIQUE(company,provider,subject),
        FOREIGN KEY(person,team) REFERENCES team_members(person,team))""",
)


# Exactly one local checkpoint. A pin remains even when the remote source is
# unavailable. No provider credentials, raw notices or inventory bodies here.
SERVICE_SCHEMA = (
    """CREATE TABLE revocation_cursor(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        binding TEXT NOT NULL, position INTEGER NOT NULL CHECK(position>=0),
        digest TEXT NOT NULL, goal INTEGER NOT NULL CHECK(goal>=position),
        goal_digest TEXT NOT NULL)""",
    """CREATE TABLE inventory_heads(
        source TEXT PRIMARY KEY NOT NULL,
        receipt INTEGER NOT NULL UNIQUE REFERENCES tool_audit(id))""",
)


def _verify_services(db):
    installed = {
        tuple(r[0].split())
        for r in db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name IN ('revocation_cursor','inventory_heads')"
        )
    }
    if any(tuple(x.split()) not in installed for x in SERVICE_SCHEMA):
        raise ValueError("Missing or incorrect service schema")
    pin = db.execute(
        "SELECT binding FROM revocation_cursor WHERE singleton=1"
    ).fetchone()
    start = db.execute(
        "SELECT target FROM changes WHERE kind='revocation-stream' LIMIT 2"
    ).fetchall()
    if (not pin and start) or (pin and (len(start) != 1 or start[0][0] != pin[0])):
        raise ValueError("Inconsistent revocation authority")
    # A partial restore must not reset the stock floor to an older valid
    # receipt. Recompute the index from its source rows, ignoring legacy reads.
    latest = {}
    for row, op, raw in db.execute(
        """SELECT id,op,sources FROM tool_audit
        WHERE op IN ('erp.inventory.preview','erp.inventory.disputed') ORDER BY id"""
    ):
        entry = json.loads(raw)
        disputed = op == "erp.inventory.disputed"
        if not disputed and "authority" not in entry:
            continue
        source = entry.get("authority")
        revision = entry.get("revision")
        response = entry.get("response")
        if (
            not all(
                type(x) is str and re.fullmatch(r"[0-9a-f]{64}", x)
                for x in (source, response)
            )
            or type(revision) is not int
            or not 0 < revision < 2**63
        ):
            raise ValueError("Invalid inventory observation")
        previous = latest.get(source)
        if previous and revision == previous[0]:
            # A second matching receipt is not a new head. A conflicting one
            # must be marked disputed. No third value may settle that revision.
            if previous[3] or disputed != (response != previous[1]):
                raise ValueError("Inconsistent inventory history")
            if not disputed:
                continue
        elif disputed or (previous and revision < previous[0]):
            raise ValueError("Inconsistent inventory history")
        latest[source] = (revision, response, row, disputed)
    if dict(db.execute("SELECT source,receipt FROM inventory_heads")) != {
        source: value[2] for source, value in latest.items()
    }:
        raise ValueError("Inconsistent inventory evidence")


def _verify_staff(db):
    installed = {
        tuple(r[0].split())
        for r in db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name IN ('staff','staff_sources')"
        )
    }
    if any(tuple(x.split()) not in installed for x in STAFF_SCHEMA):
        raise ValueError("Missing or incorrect staff schema")
    if db.execute("""SELECT 1 FROM staff s LEFT JOIN changes c ON s.revision=c.id
                     WHERE c.kind IS NOT 'staff' OR s.active=0 AND (
                       EXISTS(SELECT 1 FROM auth WHERE person=s.person)
                       OR EXISTS(SELECT 1 FROM members WHERE person=s.person)
                       OR EXISTS(SELECT 1 FROM team_members WHERE person=s.person)
                       OR EXISTS(SELECT 1 FROM grants WHERE whom='p:'||s.person)
                       OR EXISTS(SELECT 1 FROM drive_feeds WHERE owner=s.person AND revoked IS NULL))
                     LIMIT 1""").fetchone():
        raise ValueError("Inconsistent staff state")
    if db.execute("""SELECT 1 FROM staff_sources x WHERE NOT EXISTS(
                       SELECT 1 FROM staff s JOIN team_members m ON m.person=s.person
                       JOIN teams t ON t.id=m.team JOIN project_entities e ON e.project=t.project
                       JOIN members p ON p.person=m.person AND p.project=t.project
                       WHERE s.person=x.person AND s.active=1 AND t.id=x.team AND e.entity=x.company)
                    LIMIT 1""").fetchone():
        raise ValueError("Inconsistent source assignment")


def _verify_drive(db):
    installed = {
        tuple(row[0].split())
        for row in db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name GLOB 'drive_*' AND sql IS NOT NULL"
        )
    }
    if any(tuple(sql.split()) not in installed for sql in DRIVE_SCHEMA):
        raise ValueError("Missing or incorrect drive schema")


def _verify_release_schema(db):
    check_archive(db)
    check_copies(db)
    check_collection(db)
    check_collection_review(db)
    _verify_drive(db)
    _verify_staff(db)
    _verify_services(db)
    claim = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='followups' AND name='one_followup'"
    ).fetchone()
    if not claim or claim[0].split() != OPEN_FOLLOWUP.split():
        raise ValueError("Missing or incorrect follow-up constraint")
    db.execute("""SELECT id,owner,binding,members,consent,check_at,wait_doc,wait_slot,opened,revision,closed
        FROM followups INDEXED BY my_followups LIMIT 0""")

    # A partial restore may keep the rows but lose the one-live-claim invariant.
    guard = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='review_assignments' AND name='active_review_draft'"
    ).fetchone()
    if not guard or guard[0].split() != ACTIVE_REVIEW.split():
        raise ValueError("Missing or incorrect active review constraint")
    contact = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='contact_offers' AND name='current_contact'"
    ).fetchone()
    if not contact or contact[0].split() != ACTIVE_CONTACT.split():
        raise ValueError("Missing or incorrect contact constraint")
    db.execute("""SELECT id,actor,doc,role,slot,scope,expires,issued,closed
        FROM contact_offers INDEXED BY contacts_for WHERE closed IS NULL LIMIT 0""")
    db.execute("SELECT joined FROM team_members LIMIT 0")
    db.execute("""SELECT pe.entity,p.doc,p.checks,p.reviewers,p.recipients,p.purpose,p.arity,p.reusable,p.template,s.slot,s.source,s.topic,s.team,s.connector,
                  a.id,a.issuer,a.version,a.field_event,a.epoch,a.expires,a.anchor,a.value_digest,r.draft,r.evidence,r.epoch,r.expires
                  FROM project_entities pe, release_plans p, release_slots s, attestations a,
                  review_evidence r LIMIT 0""")
    db.execute("""SELECT s.upstream,s.erp,s.record,a.onward,a.shared,m.actor,m.revision,m.fingerprints,m.return_at
                  FROM release_slots s,attestations a,shift_marks m LIMIT 0""")

    db.execute(
        "SELECT decision,version,change_id,projection,outcome FROM record_checks LIMIT 0"
    )

    db.execute("""SELECT id,doc,draft,sender,reviewer,basis,epoch,expires,stage,revision
                  FROM review_assignments INDEXED BY assigned_to LIMIT 0""")


def _upgrade_promotions(db):
    rows = db.execute(
        """SELECT v.id, v.blob, w.bytes, w.task, w.source_signature,
                  v.author, v.doc, t.owner, job.doc
           FROM versions v JOIN workspaces w
             ON v.source='workspace:' || w.id AND v.author=w.owner
           LEFT JOIN tasks t ON w.task=t.id LEFT JOIN work job ON w.task=job.task
           WHERE v.kind='draft'"""
    )
    for draft, blob, data, task, signature, author, document, owner, origin in rows:
        if task is not None and (author != owner or document != origin):
            continue
        if (task is None) != (signature is None) or hashlib.sha256(
            data
        ).hexdigest() != blob:
            continue
        db.execute("INSERT INTO draft_basis VALUES(?,?,?)", (draft, task, signature))


def migrate(db, path, existing):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == VERSION:
        _verify_release_schema(db)
        # A partially restored schema must not be interpreted as manual drafts.
        db.execute("SELECT draft,task,source_signature FROM draft_basis LIMIT 0")
        db.execute("SELECT item,blob,size FROM workspace_objects LIMIT 0")
        return
    if version not in range(VERSION):
        raise ValueError("Unsupported Office schema")
    with db:
        if version == 0:
            db.executescript("BEGIN IMMEDIATE;\n" + DDL)
        else:
            db.execute("BEGIN IMMEDIATE")
        if version < 2:
            db.execute(BASIS)
        else:
            db.execute("SELECT draft,task,source_signature FROM draft_basis LIMIT 0")
        if version == 1:
            _upgrade_promotions(db)
        if version < 3:
            db.execute(WORKSPACE_OBJECTS)
        else:
            db.execute("SELECT item,blob,size FROM workspace_objects LIMIT 0")
        if version < 4:
            for statement in RELEASE_SCHEMA:
                db.execute(statement)
        if version < 5:
            for statement in CONTINUITY_SCHEMA:
                db.execute(statement)
        if version < 6:
            for statement in ERP_SCHEMA:
                db.execute(statement)
        if version < 7:
            for statement in RECORD_SCHEMA:
                db.execute(statement)
        if version < 8:
            for statement in COMPARISON_SCHEMA:
                db.execute(statement)
        if version < 9:
            for statement in SHARED_WORK_SCHEMA:
                db.execute(statement)
        if version < 10:
            for statement in CONTACT_SCHEMA:
                db.execute(statement)
        if version < 11:
            for statement in FOLLOWUP_SCHEMA:
                db.execute(statement)
        if version < 12:
            for statement in DRIVE_SCHEMA:
                db.execute(statement)
        if version < 13:
            for statement in STAFF_SCHEMA:
                db.execute(statement)
        if version < 14:
            for statement in SERVICE_SCHEMA:
                db.execute(statement)
        if version < 15:
            for statement in ARCHIVE_SCHEMA:
                db.execute(statement)
        if version < 16:
            for statement in COPY_SCHEMA:
                db.execute(statement)
        if version < 17:
            for statement in (*COLLECTION_SCHEMA, *COLLECTION_REVIEW_SCHEMA):
                db.execute(statement)
        _verify_release_schema(db)
        db.execute(f"PRAGMA user_version={VERSION}")


def backup_legacy(db, path):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    target = Path(path).with_suffix(
        ".pre-alpha.sqlite" if version == 0 else f".pre-v{version + 1}.sqlite"
    )
    if target.exists():
        # Never overwrite an earlier recovery point.
        from uuid import uuid4

        target = target.with_name(target.name + "." + uuid4().hex)
    snapshot(db, target)
