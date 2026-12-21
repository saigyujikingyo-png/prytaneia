"""Read-only WeCom wire adapters. Transport identity belongs to the trusted host.

Directory pages use WeDrive file_list. CLI list is a recent-view feed and can
never authorize file intake. No provider URL, path or credential is followed.
"""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from typing import Callable

from central import encode, ident, integer
from office_files import fail, scalar, sha
from office_intake import _basename, approved_folder, selected_file
from office_storage import DIGEST, MAX_FILE

PAGE = 100
CHUNK = 4 << 20


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _invalid(value):
    raise ValueError("invalid JSON number")


def read_json(raw, limit=1 << 20):
    """One bounded UTF-8 object per call. Reject partial or concatenated replies."""
    try:
        if type(raw) is not bytes or not 0 < len(raw) <= limit:
            raise ValueError
        result = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid
        )
        if type(result) is not dict:
            raise ValueError
        # Reject exponent overflow too (json.loads("1e999") produces infinity).
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        return result
    except (RecursionError, ValueError, OverflowError):
        fail(502, "Invalid connector envelope")


def _opaque(value, limit=256):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= limit
        or not value.isprintable()
        or value.strip() != value
    ):
        fail(502, "Invalid provider identifier")
    return value


def digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        fail(400, "Expected a SHA-256 digest")
    return value


@dataclass(frozen=True)
class Folder:
    employee: str
    company: str
    document: str
    purpose: str
    userid: str
    space: str
    folder: str
    generation: int
    mode: str = "directory"

    def validate(self):
        for value in self.employee, self.company, self.document, self.purpose:
            ident(value)
        for value in self.userid, self.space, self.folder:
            _opaque(value)
        integer(self.generation, 1)
        if self.mode not in ("directory", "recent"):
            fail(400, "Unknown drive feed")

    def channel(self):
        return sha(
            encode(
                {k: v for k, v in asdict(self).items() if k != "generation"}
            ).encode()
        )


@dataclass(frozen=True)
class Request:
    folder: Folder
    ticket: str
    operation: str
    arguments: str

    @property
    def fingerprint(self):
        return sha(encode(asdict(self)).encode())


@dataclass(frozen=True)
class Reply:
    # Host correlation, outside the provider body. Never set by an HTTP caller.
    fingerprint: str
    body: bytes
    exit_code: int = 0
    check_source: Callable[[], None] | None = None

    def checked(self, request):
        if self.fingerprint != request.fingerprint:
            fail(409, "Reply from another grant or read")
        if type(self.exit_code) is not int or self.exit_code != 0:
            raise ConnectionError("Provider did not finish this read")
        if type(self.body) is not bytes:
            fail(502, "Invalid provider body")
        return self.body


def page_request(folder, ticket, cursor):
    if folder.mode == "directory":
        args = dict(
            userid=folder.userid,
            spaceid=folder.space,
            fatherid=folder.folder,
            sort_type=1,
            start=int(cursor),
            limit=PAGE,
        )
        return Request(folder, ticket, "wedrive/file_list", encode(args))
    return Request(
        folder, ticket, "disk files list", encode(dict(cursor=cursor, limit=PAGE))
    )


@dataclass(frozen=True)
class Entry:
    remote: str
    name: str
    kind: str
    size: int
    revision: str
    removed: bool = False


def _entry(row, folder):
    if type(row) is not dict:
        fail(502, "Invalid drive row")
    if folder.mode == "directory":
        if row.get("spaceid") != folder.space or row.get("fatherid") != folder.folder:
            fail(409, "Wrong directory")
        remote = _opaque(row.get("fileid"))
        status = integer(row.get("file_status"), 1)
        if status == 2:
            return Entry(remote, "", "removed", 0, "", True)
        if status != 1:
            fail(502, "Unknown file status")
        code = integer(row.get("file_type"), 1)
        kind = {1: "folder", 2: "file"}.get(code, "online")
        modified = integer(row.get("mtime"))
        # 'sha' from this API is an opaque revision hint, never our byte pin.
        tag = row.get("sha", "")
        if tag != "":
            _opaque(tag)
    else:
        if row.get("space_id") != folder.space or row.get("folder_id") != folder.folder:
            return None
        remote = _opaque(row.get("id"))
        code = _opaque(row.get("type"))
        kind = code if code in ("file", "folder") else "online"
        modified = _opaque(row.get("update_time"))
        tag = ""
    name = scalar(row.get("file_name"), 255)
    if not name.isprintable():
        fail(502, "Invalid provider name")
    size = integer(row.get("file_size")) if kind == "file" else 0
    revision = sha(encode([remote, name, code, size, modified, tag]).encode())
    return Entry(remote, name, kind, size, revision)


def parse_page(request, reply):
    data = read_json(reply.checked(request))
    folder = request.folder
    if folder.mode == "directory":
        if type(data.get("errcode")) is not int or data["errcode"] != 0:
            fail(502, "Unsuccessful drive page")
        result = data.get("file_list")
        rows = result.get("item") if isinstance(result, dict) else None
    else:
        if "error" in data:
            fail(502, "Unsuccessful recent list")
        rows = data.get("files")
    more = data.get("has_more")
    if (
        type(more) is not bool
        or not isinstance(rows, list)
        or len(rows) > PAGE
        or (more and not rows)
    ):
        fail(502, "Unproven end of page")
    next_cursor = None
    if more:
        if folder.mode == "directory":
            start = json.loads(request.arguments)["start"]
            new = integer(data.get("next_start"), 1)
            if new != start + len(rows) or new > 2**32 - 1:
                fail(502, "Non-contiguous file list")
            next_cursor = str(new)
        else:
            next_cursor = _opaque(data.get("next_cursor"), 2048)
    entries = [entry for row in rows if (entry := _entry(row, folder)) is not None]
    if len({row.remote for row in entries}) != len(entries):
        fail(409, "Repeated drive entry")
    return next_cursor, entries


@dataclass(frozen=True)
class Original:
    """Independent intake manifest from a trusted transfer or approved export."""

    remote: str
    revision: str
    size: int
    sha256: str

    def validate(self):
        _opaque(self.remote)
        digest(self.revision)
        digest(self.sha256)
        if integer(self.size, 1) > MAX_FILE:
            fail(413, "File limit exceeded")


def read_request(folder, ticket, original, offset):
    return Request(
        folder,
        ticket,
        "read_staged",
        encode(
            dict(
                original=asdict(original),
                offset=offset,
                length=min(CHUNK, original.size - offset),
            )
        ),
    )


class Download:
    """Slice a completed CLI download in an operator-approved private directory.

    The operator supplies the exact path independently. Never open a filename
    merely because the provider or a model printed it. No provider Range API
    is assumed. The entire local copy is hashed again before admission.
    """

    def __init__(self, store, folder, original, root, name, receipt, *, exit_code):
        folder.validate()
        original.validate()
        self.root = Path(root).absolute()
        self.name = _basename(name)
        if type(exit_code) is not int or exit_code != 0:
            raise ConnectionError("Download incomplete")
        data = read_json(receipt, 8192)
        if (
            folder.mode != "directory"
            or integer(data.get("size")) != original.size
            or data.get("file_path") not in (name, str(self.root / name))
            or "file_content" in data
            or "error" in data
        ):
            fail(409, "Mismatched local download")
        self.store = store
        self.folder = folder
        self.original = original

    def __call__(self, request):
        if request.operation != "read_staged" or request.folder != self.folder:
            fail(409, "Wrong download scope")
        data = json.loads(request.arguments)
        if data.get("original") != asdict(self.original):
            fail(409, "Different original")
        offset, length = integer(data["offset"]), integer(data["length"], 1)
        if offset % CHUNK or length != min(CHUNK, self.original.size - offset):
            fail(409, "Invalid staged transfer range")
        with (
            approved_folder(self.store, self.root) as directory,
            selected_file(directory, self.name) as f,
        ):
            if os.fstat(f.fileno()).st_size != self.original.size:
                fail(409, "Source length changed")
            f.seek(offset)
            block = f.read(length)
        return Reply(request.fingerprint, block)
