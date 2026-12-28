"""Offline integrity scan. Prints counts only and never opens an issuer or a listener."""

import argparse
from contextlib import closing
import json
import sqlite3
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_schema import _verify_release_schema, VERSION
from office_collection_store import references, transfer
from office_storage import filehash, regular, referenced_blobs, DIGEST, object_limit
from qa_team_vault import VAULT, OP, _verify


def audit(path):
    root, _, _, seal = _verify(Path(path), True)
    store = root / "office"
    if (store / "RESTORE-FENCED").exists() or (
        store / "objects"
    ).resolve() != store / "objects":
        raise ValueError("Recovery fence or unexpected object location")
    ledger = store / "ledger.sqlite"
    with closing(
        sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=0.5)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != 0x47434F31
            or db.execute("PRAGMA user_version").fetchone()[0] != VERSION
        ):
            raise ValueError("Expected a current Office database")
        identity = db.execute(
            "SELECT reply FROM receipts WHERE actor=? AND op=? AND nonce='identity'",
            (OP, VAULT),
        ).fetchone()
        if not identity or json.loads(identity[0]) != seal:
            raise ValueError("Unrecognized rehearsal")
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Check database recovery")
        _verify_release_schema(db)
        if db.execute("""SELECT 1 FROM docs d LEFT JOIN versions v ON d.head=v.id
           WHERE d.head IS NOT NULL AND (v.doc IS NOT d.id OR v.kind='draft') LIMIT 1""").fetchone():
            raise ValueError("Invalid authoritative head")
        if db.execute("""SELECT 1 FROM versions v LEFT JOIN versions p ON v.parent=p.id
           WHERE v.parent IS NOT NULL AND (v.doc IS NOT p.doc OR p.kind='draft') LIMIT 1""").fetchone():
            raise ValueError("Broken version chain")
        collections = references(db)
        transfer(store, collections)
        required = {}
        objects_sql = """
              SELECT blob,bytes FROM versions UNION SELECT blob,size FROM workspace_objects
              UNION SELECT blob,bytes FROM drive_parts UNION SELECT a.blob,a.size FROM archive_assets a
              JOIN archive_batches b ON a.batch=b.id WHERE a.received IS NOT NULL AND b.state<>'abandoned'"""
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='form_v1'").fetchone():
            objects_sql += " UNION SELECT blob,size FROM form_v1 WHERE blob IS NOT NULL"
        for key, count in db.execute(objects_sql):
            if not DIGEST.fullmatch(key) or required.setdefault(key, count) != count:
                raise ValueError("Conflicting object declaration")
        if set(required) != referenced_blobs(db):
            raise ValueError("Missing reference")
        total = 0
        for key, count in required.items():
            target = store / "objects" / key
            with regular(target) as f:
                if f.seek(0, 2) != count:
                    raise ValueError("Unexpected object length")
            if filehash(target) != key:
                raise ValueError("Damaged referenced object")
            total += count
        states = dict(
            db.execute("SELECT state,count(*) FROM archive_batches GROUP BY state")
        )
        report = dict(
            synthetic=True,
            version=VERSION,
            integrity="ok",
            foreign_keys="ok",
            objects=len(required),
            bytes=total,
            capacity=object_limit(db),
            collection_objects=len(collections),
            collection_bytes=sum(row[2] for row in collections),
            first=states,
            sources=db.execute(
                "SELECT count(*) FROM archive_files f JOIN archive_batches b ON b.id=f.batch WHERE b.state='sealed'"
            ).fetchone()[0],
            linked=db.execute("SELECT count(*) FROM archive_filings").fetchone()[0],
            versions=db.execute("SELECT count(*) FROM versions").fetchone()[0],
            formal=db.execute(
                "SELECT count(*) FROM docs WHERE head IS NOT NULL"
            ).fetchone()[0],
        )
        db.rollback()
        return report


def rehearse(source, pin):
    """Validate and recover an operator-pinned synthetic backup, keeping it fenced."""
    from tempfile import TemporaryDirectory
    from office_storage import restore

    source = Path(source)
    if (
        not source.is_absolute()
        or source.resolve() != source
        or not source.is_dir()
        or source.stat().st_mode & 0o077
        or not pin
        or not DIGEST.fullmatch(pin)
    ):
        raise ValueError("Expected independent backup with trusted pin")
    with TemporaryDirectory() as tmp:
        copy = Path(tmp) / "fenced"
        checkpoint = restore(source, copy, pin)
        if not (copy / "RESTORE-FENCED").is_file():
            raise ValueError("Recovery fence required")
        with closing(
            sqlite3.connect((copy / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            if (
                db.execute("PRAGMA application_id").fetchone()[0] != 0x47434F31
                or db.execute("PRAGMA user_version").fetchone()[0] != VERSION
                or db.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise ValueError("Expected a complete current Office database")
            _verify_release_schema(db)
            row = db.execute(
                "SELECT reply FROM receipts WHERE actor=? AND op=? AND nonce='identity'",
                (OP, VAULT),
            ).fetchone()
            if not row or json.loads(row[0]).get("kind") != VAULT:
                raise ValueError("Expected a synthetic backup")
            return dict(
                synthetic=True,
                version=VERSION,
                checkpoint=checkpoint,
                objects=len(referenced_blobs(db)),
                integrity="ok",
                fenced=True,
                sources=db.execute("SELECT count(*) FROM archive_files").fetchone()[0],
                versions=db.execute("SELECT count(*) FROM versions").fetchone()[0],
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--vault", type=Path)
    source.add_argument("--backup", type=Path)
    p.add_argument("--pin")
    args = p.parse_args()
    if (args.pin is not None) != (args.backup is not None):
        p.error("--backup requires an independently retained --pin")
    print(encode(audit(args.vault) if args.vault else rehearse(args.backup, args.pin)))
