"""Offline transfer of explicitly selected files to one private workspace."""

import hashlib
import json
import os
import shutil
import stat
import unicodedata
from contextlib import ExitStack, contextmanager
from pathlib import Path

from central import Rejected, encode, ident, integer
from office_files import fail, scalar, sha
from office_storage import (
    BLOCK,
    DIGEST,
    MAX_FILE,
    MAX_INLINE,
    MAX_STORE,
    object_limit,
    regular,
)

BATCH_FILES = 100
TTL = 86400
OP = "workspace.import"
RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{kind}{i}" for kind in ("COM", "LPT") for i in "123456789¹²³"
}


def _basename(name):
    scalar(name)
    if (
        name != name.strip()
        or name.startswith(".")
        or name.endswith(".")
        or any(
            c in '<>:"/\\|?*'
            or unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
            for c in name
        )
        or name.split(".")[0].rstrip().upper() in RESERVED
        or len(name.encode()) > 255
    ):
        fail(400, "Expected a portable single file name")
    return name


def _names(names):
    if not isinstance(names, list) or not 1 <= len(names) <= BATCH_FILES:
        fail(400, "Expected 1 to 100 selected files")
    unique = {unicodedata.normalize("NFC", _basename(n)).casefold() for n in names}
    if len(unique) != len(names):
        fail(400, "Ambiguous or duplicate file names")


@contextmanager
def approved_folder(store, path):
    """Pin the directory descriptor. Never enumerate the source or create a missing directory."""
    path = Path(path).absolute()
    if ".." in path.parts or store.root.is_relative_to(path):
        fail(400, "Use a separate intake folder")
    service = store.root.stat()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            parent, fd = fd, os.open(part, flags, dir_fd=fd)
            os.close(parent)
            if os.path.samestat(service, os.fstat(fd)):
                fail(400, "Use a separate intake folder")
        if os.fstat(fd).st_mode & 0o077:
            fail(400, "Private intake folder required")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def selected_file(folder, name):
    fd = os.open(
        _basename(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
    )
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            fail(400, "Expected a single regular file")
        if info.st_size > MAX_FILE:
            fail(413, "Import limit exceeded")
        yield f
        end = os.fstat(fd)
        if end.st_ctime_ns != info.st_ctime_ns or end.st_size != info.st_size:
            fail(409, "Selected file changed during read")


def fingerprint(folder, name):
    digest, size = hashlib.sha256(), 0
    with selected_file(folder, name) as f:
        while part := f.read(BLOCK):
            size += len(part)
            if size > MAX_FILE:
                fail(413, "Import limit exceeded")
            digest.update(part)
    return {"format": 1, "file": name, "size": size, "sha256": digest.hexdigest()}


def capacity(office):
    """Privileged aggregate only. Never expose cross-user storage information over HTTP."""
    store = office.store
    with store.lock, office.cv:
        used = store.used(refresh=True)
        return {
            "object_limit_bytes": store.limit,
            "object_bytes": used,
            "object_free_bytes": max(0, store.limit - used),
            "ledger_bytes": (store.root / "ledger.sqlite").stat().st_size,
            "ledger_sidecar_bytes": sum(
                p.lstat().st_size for p in store.root.glob("ledger.sqlite-*")
            ),
            "staging_bytes": sum(p.lstat().st_size for p in store.staging.iterdir()),
            "filesystem_free_bytes": shutil.disk_usage(store.root).free,
        }


def set_capacity(office, expected, limit, nonce):
    """Resize the object quota without rewriting old versions or granting any document access."""
    integer(expected, MAX_STORE)
    integer(limit, MAX_STORE)
    store = office.store
    with store.lock, office.cv:

        def save():
            if expected != store.limit:
                fail(409, "Object capacity changed")
            if limit < store.used(refresh=True):
                fail(409, "Limit below current usage")
            office.db.execute(
                "INSERT OR REPLACE INTO settings VALUES ('object_limit_bytes', ?)",
                (str(limit),),
            )
            office.event("object-capacity", str(limit), "local-operator")
            return {"previous_bytes": expected, "limit_bytes": limit}

        try:
            with office.tx():
                return office.remember(
                    "local-operator", "capacity.set", nonce, [expected, limit], save
                )
        finally:
            # Even a lost result after commit must leave the live writer enforcing its ledger.
            store.limit = object_limit(office.db)


def _principal(office, actor):
    if office.one("SELECT 1 FROM persons WHERE id=?", (ident(actor),)) is None:
        fail()


def _identity(info):
    return sha(encode([info.st_dev, info.st_ino]).encode())


def _plan(office, actor, folder, files):
    return {
        "format": "prytaneia.intake.v1",
        "owner": actor,
        "ttl_seconds": TTL,
        "ledger": _identity((office.store.root / "ledger.sqlite").stat()),
        "folder": _identity(os.fstat(folder)),
        "files": files,
    }


def _pin(plan):
    return sha(encode(plan).encode())


def preview(office, actor, approved_root, names):
    """No source content, file names or workspace items are written to the ledger."""
    _names(names)
    with office.cv:
        _principal(office, actor)
    with approved_folder(office.store, approved_root) as folder:
        files = [fingerprint(folder, name) for name in names]
        plan = _plan(office, actor, folder, files)
    logical = sum(f["size"] for f in files)
    inline = sum(f["size"] for f in files if f["size"] <= MAX_INLINE)
    duplicates, first = [], {}
    for index, f in enumerate(files):
        earlier = first.setdefault(f["sha256"], index)
        if earlier != index:
            duplicates.append([earlier, index])
    with office.store.lock, office.cv:
        # Count distinct large contents, including existing objects awaiting GC.
        additional = 0
        for digest, idx in first.items():
            size = files[idx]["size"]
            if size <= MAX_INLINE:
                continue
            if os.path.lexists(office.store.path(digest)):
                with office.store.verified(digest, size):
                    pass
            else:
                additional += size
        available = office._workspace_available(actor)
        storage = capacity(office)
    blockers = []
    if logical > available:
        blockers.append("workspace")
    if additional > storage["object_free_bytes"]:
        blockers.append("objects")
    if logical + inline > storage["filesystem_free_bytes"]:
        blockers.append("filesystem")
    return {
        "plan": plan,
        "pin": _pin(plan),
        "estimate": {
            "files": len(files),
            "logical_bytes": logical,
            "inline_bytes": inline,
            "additional_object_bytes": additional,
            "reused_object_bytes": logical - inline - additional,
            "duplicates": duplicates,
            "workspace_free_bytes": available,
            **storage,
            "blockers": blockers,
        },
    }


def _check(office, actor, nonce, pin):
    if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
        fail(400, "Invalid intake pin")
    _principal(office, actor)
    return office._receipt(actor, OP, nonce, [pin])[1]


def _validate_files(files):
    if not isinstance(files, list) or not 1 <= len(files) <= BATCH_FILES:
        fail(400, "Invalid file list")
    for row in files:
        if (
            not isinstance(row, dict)
            or set(row) != {"format", "file", "size", "sha256"}
            or type(row["format"]) is not int
            or row["format"] != 1
            or integer(row["size"]) > MAX_FILE
            or not isinstance(row["sha256"], str)
            or not DIGEST.fullmatch(row["sha256"])
        ):
            fail(400, "Invalid file manifest")
    _names([r["file"] for r in files])


def apply_import(office, actor, approved_root, plan, pin, nonce):
    """Stage before locking. One receipt and all private items commit together."""
    # Keep a private copy during the potentially slow reads.
    plan = json.loads(encode(plan))
    if not isinstance(plan, dict) or actor != plan.get("owner") or pin != _pin(plan):
        fail(409, "Intake plan does not match its owner or approved pin")
    files = plan.get("files")
    _validate_files(files)
    logical = sum(r["size"] for r in files)
    with office.cv:
        previous = _check(office, actor, nonce, pin)
        if previous:
            return previous
        office._check_workspace(actor, logical)
    with ExitStack() as staged:
        objects = []
        with approved_folder(office.store, approved_root) as folder:
            if pin != _pin(_plan(office, actor, folder, files)):
                fail(409, "Folder or ledger does not match the intake plan")
            for row in files:
                with selected_file(folder, row["file"]) as f:
                    if os.fstat(f.fileno()).st_size != row["size"]:
                        fail(409, "Intake size changed")
                    blob = staged.enter_context(office.store.stage(f))
                if blob.size != row["size"] or blob.digest != row["sha256"]:
                    fail(409, "Intake content changed")
                objects.append(blob)
        with office.store.lock, ExitStack() as installed:
            with office.cv:
                previous = _check(office, actor, nonce, pin)
                if previous:
                    return previous
            linked = set()
            for blob in objects:
                if blob.size > MAX_INLINE and blob.digest not in linked:
                    installed.enter_context(office._link_staged(blob))
                    with office.store.verified(blob.digest, blob.size):
                        pass
                    linked.add(blob.digest)

            def save():
                office._check_workspace(actor, logical)
                expires = office.now() + TTL
                office._valid_until(expires)
                items = []
                for row, blob in zip(files, objects, strict=True):
                    data = None
                    if blob.size <= MAX_INLINE:
                        with regular(blob.path) as f:
                            data = f.read(blob.size + 1)
                        if len(data) != blob.size or sha(data) != blob.digest:
                            fail(503, "Workspace staging changed")
                    items.append(
                        office._insert_workspace(
                            actor,
                            row["file"],
                            data,
                            blob.digest,
                            blob.size,
                            expires,
                            imported=True,
                        )
                    )
                return {
                    "pin": pin,
                    "items": items,
                    "expires": expires,
                    "owner": actor,
                    "origin": "local-operator",
                }

            with office.tx():
                return office.remember(actor, OP, nonce, [pin], save)


def import_status(office, actor, pin, nonce):
    """Separate the historical receipt from today's visible, exact submission links."""
    with office.cv:
        receipt = _check(office, actor, nonce, pin)
        if receipt is None:
            return {"state": "no_receipt"}
        items = {}
        now = office.now()
        for i in receipt["items"]:
            row = office.one(
                "SELECT expires FROM workspaces WHERE owner=? AND id=?", (actor, i)
            )
            items["workspace:" + i] = {
                "item": i,
                "private": "absent"
                if row is None
                else "active"
                if row[0] > now
                else "expired",
                "visible_matches": [],
                "visible_drafts": [],
                "visible_publications": [],
            }
        # Only a confirmed, employee-selected comparison is evidence.
        # Old matches do not certify today's head. Ignore unrelated receipts.
        seen = set()
        for (reply,) in office.db.execute(
            "SELECT reply FROM receipts WHERE actor=? AND op='space.drafts.create' ORDER BY rowid",
            (actor,),
        ):
            for choice in json.loads(reply)["entries"]:
                source = "workspace:" + choice["item"]
                if source not in items or choice["action"] != "skip_identical":
                    continue
                doc, version = choice["doc"], choice["parent"]
                if (source, doc, version) in seen:
                    continue
                try:
                    office.need(actor, doc, "read")
                    office.version(actor, doc, version, download=True)
                except Rejected:
                    continue
                current = (
                    office.one("SELECT head FROM docs WHERE id=?", (doc,))[0] == version
                )
                items[source]["visible_matches"].append(
                    {"doc": doc, "version": version, "current": current}
                )
                seen.add((source, doc, version))
        # A matching hash or name is insufficient. Only the service may set
        # workspace: origins. The formal version must cite this exact draft.
        marks = ",".join("?" for _ in items)
        rows = office.db.execute(
            f"""
            SELECT d.source,d.doc,d.id,p.id,x.head
            FROM versions d JOIN docs x ON d.doc=x.id
            LEFT JOIN versions p ON p.doc=d.doc AND p.source=d.id AND p.kind='published'
            WHERE d.author=? AND d.kind='draft' AND d.source IN ({marks})
            ORDER BY d.rowid, p.rowid""",
            (actor, *items),
        )
        for source, doc, draft, publication, head in rows:
            try:
                office.version(actor, doc, publication or draft)
            except Rejected:
                continue
            if publication:
                items[source]["visible_publications"].append(
                    {"doc": doc, "version": publication, "current": head == publication}
                )
            else:
                items[source]["visible_drafts"].append({"doc": doc, "draft": draft})
        return {
            "state": "committed",
            "pin": pin,
            "expires": receipt["expires"],
            "progress": list(items.values()),
        }
