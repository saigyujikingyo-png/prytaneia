"""Project-private objects for incomplete and verified Desk deliveries.

Every source is charged at its full declared size. Reusing bytes never changes
a sender's quota decision, upload protocol or receipt. No workspace TTL applies.
"""
import hashlib
import os
from pathlib import Path
import stat

from central import Rejected
from office_collection_schema import CHUNK
from office_storage import BLOCK, DIGEST, MAX_FILE, MAX_STORE, Objects, fsync_dir, private_dir, regular

PROJECTS = ("lib-jb", "lib-prk")


class CollectionObjects(Objects):
    """Read receipts cheaply while detecting changed or missing originals."""

    def __init__(self, root, fault):
        super().__init__(root, fault)
        self._checked = {}

    def _identity(self, key, size):
        try:
            s = self.path(key).lstat()
        except OSError as exc:
            raise Rejected(503, "Original unavailable") from exc
        if not stat.S_ISREG(s.st_mode) or s.st_size != size:
            raise Rejected(503, "Original changed")
        return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

    def check(self, key, size, screen=None):
        # Never use this receipt cache to read content. Extraction, review,
        # copying and backups always check the bytes they actually consume.
        before = self._identity(key, size)
        if screen is None and self._checked.get(key) == before:
            return True
        with self.verified(key, size) as blocks:
            outcome = screen(blocks) if screen is not None else True
        if before != self._identity(key, size):
            raise Rejected(503, "Original changed during verification")
        if len(self._checked) >= 4096:
            self._checked.clear()
        self._checked[key] = before
        return outcome


def open_store(root, project, fault=lambda _: None):
    if project not in PROJECTS:
        raise ValueError("Unknown collection domain")
    parent = private_dir(Path(root) / "collections")
    store = CollectionObjects(parent / project, fault)
    # One complete assembly can briefly coexist with its committed chunks.
    store.limit = MAX_STORE + MAX_FILE
    fsync_dir(parent)
    fsync_dir(Path(root))
    return store


def references(db):
    if db.execute("PRAGMA user_version").fetchone()[0] < 17:
        return []
    rows = db.execute(
        """SELECT b.project,i.blob,i.size FROM collection_items i
           JOIN collection_batches b ON b.id=i.batch WHERE i.offset=i.size
           UNION SELECT b.project,p.blob,? FROM collection_parts p
           JOIN collection_batches b ON b.id=p.batch ORDER BY 1,2,3""", (CHUNK,)
    )
    result = []
    for project, key, size in rows:
        if (project not in PROJECTS or not DIGEST.fullmatch(key)
            or not 0 < size <= MAX_FILE or (result and result[-1][:2] == [project, key])):
            raise ValueError("Inconsistent collection reference")
        result.append([project, key, size])
    return result


def inventory(db):
    if db.execute("PRAGMA user_version").fetchone()[0] >= 17:
        from office_collection_schema import check
        from office_collection_review_schema import check as check_review

        check(db)
        check_review(db)
    return references(db)


def transfer(source, entries, dest=None):
    """Copy or recheck independently pinned objects, including partial deliveries."""
    stores = {}
    for project, key, size in entries:
        if project not in PROJECTS or not DIGEST.fullmatch(key) or not 0 < size <= MAX_FILE:
            raise ValueError("Invalid collection manifest")
        path = Path(source).absolute() / "collections" / project / "objects" / key
        if path.resolve() != path:
            raise ValueError("Unsafe collection path")
        with regular(path) as stream:
            if os.fstat(stream.fileno()).st_size != size:
                raise ValueError("Unexpected collection size")
            if dest is None:
                h = hashlib.sha256()
                while piece := stream.read(BLOCK):
                    h.update(piece)
                identity = h.hexdigest(), stream.tell()
            else:
                if project not in stores:
                    stores[project] = open_store(dest, project)
                identity = stores[project].install(stream)
            if identity != (key, size):
                raise ValueError("Damaged collection object")
