"""Local immutable objects. All paths below the private service root are generated."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from central import Rejected

DIGEST = re.compile(r"[a-f0-9]{64}")
MAX_INLINE = 2 << 20  # Bound JSON, text tools and in-ledger bytes separately.
MAX_FILE = 250 << 20
MAX_STORE = 64 * MAX_FILE
BLOCK = 256 << 10


@dataclass(frozen=True)
class Attachment:
    digest: str
    size: int
    # A published document is authorized at a specific version and policy epoch.
    # Private objects have an immutable item ID and use the live workspace row.
    revision: tuple[str, int] | None = None
    unchanged: tuple[int, float] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class _Staged:
    digest: str
    size: int
    path: Path


def referenced_blobs(db):
    # Backups from before file-backed workspaces can still be restored.
    sql = "SELECT DISTINCT blob FROM versions"
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version >= 15:
        sql += """ UNION SELECT a.blob FROM archive_assets a JOIN archive_batches b ON b.id=a.batch
                   WHERE a.received IS NOT NULL AND b.state<>'abandoned'"""
    if version >= 12:
        sql += " UNION SELECT blob FROM drive_parts"
    if version >= 3:
        sql += " UNION SELECT blob FROM workspace_objects"
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='form_v1'"
    ).fetchone():
        sql += " UNION SELECT blob FROM form_v1 WHERE blob IS NOT NULL"
    return {row[0] for row in db.execute(sql)}


def object_limit(db):
    # Existing ledgers have no override. Older writers can only impose a
    # stricter ceiling, never grant more space than the operator chose.
    row = db.execute(
        "SELECT value FROM settings WHERE name='object_limit_bytes'"
    ).fetchone()
    if row is None:
        return MAX_STORE
    limit = int(row[0])
    if str(limit) != row[0] or not MAX_STORE <= limit <= 2**63 - 1:
        raise ValueError("Invalid object capacity")
    return limit


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_dir(path):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("Unsafe service path")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir() or path.stat().st_mode & 0o077:
        raise ValueError("Service directory must be private (0700)")
    return path


@contextmanager
def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("Expected regular file")
        yield f


def filehash(path):
    with regular(path) as f:
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
        return h.hexdigest()


class Objects:
    def __init__(self, root, fault=lambda point: None):
        self.root = private_dir(root)
        self.objects = private_dir(self.root / "objects")
        self.staging = private_dir(self.root / "staging")
        fsync_dir(self.root)
        self.lock = threading.RLock()
        self.active_staging = set()
        self.fault = fault
        self.limit = MAX_STORE
        self._used = None

    def used(self, *, refresh=False):
        # One writer owns this directory. Rebuild from *all* entries after
        # restart (including crash orphans), then count renames and removals.
        with self.lock:
            if refresh or self._used is None:
                self._used = sum(p.lstat().st_size for p in self.objects.iterdir())
            return self._used

    def discard(self, path):
        with self.lock:
            if path.parent != self.objects:
                raise ValueError("Not an object")
            size = path.lstat().st_size
            path.unlink()
            if self._used is not None:
                self._used = self._used - size if size <= self._used else None

    def path(self, digest):
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError("Bad stored object identity")
        return self.objects / digest

    @contextmanager
    def scratch(self, suffix=""):
        """A GC-visible private scratch file. The caller opens it exclusively."""
        if suffix and not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
            raise ValueError("Unsafe scratch type")
        name = self.staging / (uuid.uuid4().hex + suffix)
        with self.lock:
            self.active_staging.add(name)
        try:
            yield name
        finally:
            with self.lock:
                self.active_staging.discard(name)
                name.unlink(missing_ok=True)

    @contextmanager
    def stage(self, stream):
        # Never wait on a client while holding either the writer or GC lock.
        digest, size = hashlib.sha256(), 0
        with self.scratch() as name:
            with open(name, "xb") as out:
                self.fault("stage")
                while chunk := stream.read(min(BLOCK, MAX_FILE + 1 - size)):
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise Rejected(413, "File limit exceeded")
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
                self.fault("fsync")
            yield _Staged(digest.hexdigest(), size, name)

    def install(self, stream):
        # The writer holds self.lock from promotion through the metadata commit.
        # Offline restore and local fixtures may also supply an ordinary stream.
        if not isinstance(stream, _Staged):
            with self.stage(stream) as staged:
                return self._install(staged)
        return self._install(stream)

    def _install(self, staged):
        key, size, name = staged.digest, staged.size, staged.path
        with self.lock:
            if name not in self.active_staging:
                raise ValueError("Inactive upload")
            target = self.path(key)
            if os.path.lexists(target):
                if not stat.S_ISREG(target.lstat().st_mode):
                    raise Rejected(503, "Unsafe object entry")
                if filehash(target) != key:
                    raise Rejected(503, "Object integrity unavailable")
            else:
                used = self.used()
                if size + used > self.limit:
                    raise Rejected(507, "Service capacity reached")
                os.replace(name, target)
                self._used = used + size
                fsync_dir(self.objects)
            self.fault("install")
            return key, size

    @contextmanager
    def verified(self, key, size):
        """Check the entire object before opening a response, then each block again.

        Reuse the same descriptor. A later in-place edit must not inject bytes
        into an already approved reply. Only block digests survive the first pass.
        """
        try:
            with regular(self.path(key)) as f:
                if not 0 <= size <= MAX_FILE or os.fstat(f.fileno()).st_size != size:
                    raise ValueError("Object length changed")
                digest = hashlib.sha256()
                blocks = []
                left = size
                while left:
                    chunk = f.read(min(BLOCK, left))
                    if not chunk:
                        raise ValueError("Short object")
                    digest.update(chunk)
                    blocks.append((len(chunk), hashlib.sha256(chunk).digest()))
                    left -= len(chunk)
                if f.read(1) or digest.hexdigest() != key:
                    raise ValueError("Object integrity")
                f.seek(0)

                def checked():
                    for n, expected in blocks:
                        part = f.read(n)
                        if len(part) != n or hashlib.sha256(part).digest() != expected:
                            raise Rejected(503, "Object changed during transfer")
                        yield part

                yield checked()
        except (ValueError, OSError) as exc:
            raise Rejected(503, "Object unavailable or damaged") from exc

    def read(self, key):
        try:
            with regular(self.path(key)) as f:
                size = os.fstat(f.fileno()).st_size
                if size > MAX_FILE:
                    raise ValueError("Object length")
                data = f.read(size + 1)
            if len(data) != size or hashlib.sha256(data).hexdigest() != key:
                raise ValueError("integrity")
            return data
        except (ValueError, OSError) as exc:
            raise Rejected(503, "Object unavailable or damaged") from exc


def snapshot(db, dest):
    if Path(dest).exists():
        raise ValueError("Backup destination exists")
    other = sqlite3.connect(dest)
    try:
        db.backup(other)
    finally:
        other.close()
    with regular(dest) as f:
        os.fsync(f.fileno())
    fsync_dir(Path(dest).parent)


def backup(office, destination):
    from office_collection_store import inventory, transfer

    dest = Path(destination).absolute()
    if dest.is_relative_to(office.store.root) or dest.exists():
        raise ValueError("Choose a fresh independent destination")
    private_dir(dest)
    objects = private_dir(dest / "objects")
    with office.store.lock:
        with office.cv:
            if office.db.execute("PRAGMA user_version").fetchone()[0] >= 15:
                from office_archive_schema import check

                check(office.db)
            collections = inventory(office.db)
            snapshot(office.db, dest / "ledger.sqlite")
            keys = sorted(referenced_blobs(office.db))
            checkpoint = office.checkpoint()
        for key in keys:
            with (
                regular(office.store.path(key)) as src,
                open(objects / key, "xb") as out,
            ):
                digest, size = hashlib.sha256(), 0
                while chunk := src.read(BLOCK):
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise Rejected(503, "Invalid backup object size")
                    digest.update(chunk)
                    out.write(chunk)
                if digest.hexdigest() != key:
                    raise Rejected(503, "Damaged backup source")
                out.flush()
                os.fsync(out.fileno())
        fsync_dir(objects)
        transfer(office.store.root, collections, dest)
        manifest = {
            "format": 2 if collections else 1,
            "collections": collections,
            "checkpoint": checkpoint,
            "sqlite": filehash(dest / "ledger.sqlite"),
            "objects": keys,
        }
        with open(dest / "manifest.json", "x") as f:
            json.dump(manifest, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        fsync_dir(dest)
        return filehash(dest / "manifest.json")


def restore(source, dest, expected_manifest):
    """Always restore fenced; no identities or grants are usable until offline reconciliation."""
    from office_collection_store import inventory, transfer

    source, dest = Path(source), Path(dest)
    if dest.exists() or filehash(source / "manifest.json") != expected_manifest:
        raise ValueError("Restore pin mismatch or destination exists")
    with regular(source / "manifest.json") as f:
        manifest = json.load(f)
    if (
        manifest["format"] != (2 if manifest.get("collections") else 1)
        or filehash(source / "ledger.sqlite") != manifest["sqlite"]
    ):
        raise ValueError("Invalid backup database")
    root = private_dir(dest)
    # Write fence BEFORE copying anything. Failures never leave a startable service directory.
    with open(root / "RESTORE-FENCED", "x") as f:
        f.write(expected_manifest)
        f.flush()
        os.fsync(f.fileno())
    fsync_dir(root)
    with (
        regular(source / "ledger.sqlite") as f,
        open(root / "ledger.sqlite", "xb") as out,
    ):
        shutil.copyfileobj(f, out)
        out.flush()
        os.fsync(out.fileno())
    if filehash(root / "ledger.sqlite") != manifest["sqlite"]:
        raise ValueError("Database changed during restore")
    db = sqlite3.connect(root / "ledger.sqlite")
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] >= 15:
            from office_archive_schema import check

            check(db)
        collections = inventory(db)
        keys = sorted(referenced_blobs(db))
        row = db.execute("SELECT coalesce(max(id),0) FROM changes").fetchone()[0]
        if (
            collections != manifest.get("collections", [])
            or keys != manifest["objects"]
            or row != manifest["checkpoint"]
            or db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        ):
            raise ValueError("Snapshot and manifest disagree")
        limit = object_limit(db)
    finally:
        db.close()
    transfer(source, collections, root)
    store = Objects(root)
    store.limit = limit
    for key in manifest["objects"]:
        store.path(key)  # Validate the digest before constructing a source path.
        if filehash(source / "objects" / key) != key:
            raise ValueError("Invalid backup object")
        with regular(source / "objects" / key) as f:
            if store.install(f)[0] != key:
                raise ValueError("Object changed during restore")
    fsync_dir(root)
    return manifest["checkpoint"]


def release_restore(dest, current_backup, trusted_current_pin):
    """Offline operator explicitly supplies a separately trusted *current* backup pin."""
    dest, current = Path(dest), Path(current_backup)
    fence = dest / "RESTORE-FENCED"
    if (
        not fence.is_file()
        or filehash(current / "manifest.json") != trusted_current_pin
    ):
        raise ValueError("Current authority checkpoint unavailable")
    with regular(current / "manifest.json") as f:
        m = json.load(f)
    if (
        filehash(current / "ledger.sqlite") != m["sqlite"]
        or filehash(dest / "ledger.sqlite") != m["sqlite"]
    ):
        raise ValueError("Older/different authority snapshot remains fenced")
    for obj in m["objects"]:
        if filehash(dest / "objects" / obj) != obj:
            raise ValueError("Damaged restore")
    from office_collection_store import transfer

    transfer(dest, m.get("collections", []))
    fence.unlink()
    fsync_dir(dest)
