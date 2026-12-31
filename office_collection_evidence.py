"""Local evidence for already admitted, currently authorized Desk originals.

The host owns authorization, audit and durable checkpoints. It must recheck the
same grant and original before committing this result or returning any excerpt.
No publication, model request, network client or employee-supplied path here.
"""

from contextlib import ExitStack
import csv
import hashlib
import io
from pathlib import Path
import re
import subprocess
import tempfile

from central import encode, ident, integer
from office_collection_evidence_groups import (
    PARSER_VERSION as PARSER_VERSION,
    POLICY_VERSION as POLICY_VERSION,
    compare as compare,
    describe,
    group as group,
)
from office_documents import Sandbox, _sandbox
from office_files import fail
from office_storage import DIGEST, MAX_FILE, filehash
from office_wedrive import read_json

MAX_REPORT = 500 << 10
OFFICE = {".docx", ".xlsx", ".pptx"}
VISUAL = {
    ".pdf": b"%PDF-",
    ".png": b"\x89PNG\r\n\x1a\n",
    ".jpg": b"\xff\xd8\xff",
    ".jpeg": b"\xff\xd8\xff",
}
TEXT = {".txt", ".md", ".csv", ".tsv"}
REVIEW_FLAGS = {
    "formula",
    "formatted_number",
    "merged_cells",
    "hidden_cells",
    "visual_review",
    "ocr_only",
    "mixed_scan",
}


def _profile(a):
    profile = getattr(a, "collection_sandbox", None)
    if profile is None:
        return Sandbox()
    if type(profile) is not Sandbox or bool(profile.ocr) != bool(profile.models):
        fail(503, "Invalid inspection profile")
    return profile


def _parser(profile):
    return PARSER_VERSION + ("-paddleocr-v5" if profile.ocr else "-no-ocr")


def parser_version(a):
    return _parser(_profile(a))


def _office(source):
    # Keep the existing resource limits and read-only worker package. Only add a
    # fixed, local XML entrypoint. No document byte selects a command or mount.
    args = _sandbox(source, None, None, None)
    if args[-5:] != ["--", "/usr/bin/python3", "-ISB", "/worker.py", source.suffix]:
        fail(503, "Unsupported sandbox profile")
    entry = Path(__file__).with_name("office_collection_evidence_worker.py").resolve()
    args[-5:-5] = ["--ro-bind", str(entry), "/collection.py"]
    args[-2] = "/collection.py"
    with tempfile.TemporaryFile() as out:
        proc = subprocess.run(
            args,
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            timeout=30,
        )
        if proc.returncode:
            fail(503, "Isolated collection worker unavailable")
        out.seek(0)
        raw = out.read(MAX_REPORT + 1)
    if len(raw) > MAX_REPORT:
        return {"flags": ["preview_limit"]}
    return read_json(raw, MAX_REPORT)


def _text(source):
    try:
        body = source.read_bytes().decode("utf-8-sig")
        if any(not c.isprintable() and c not in "\t\n\r" for c in body):
            return {"flags": ["invalid_text"]}
        if source.suffix in (".txt", ".md"):
            lines = body.splitlines()
            if len(lines) > 2000 or any(len(t) > 4096 for t in lines):
                return {"flags": ["preview_limit"]}
            return dict(
                locations={f"L{i}": t for i, t in enumerate(lines, 1) if t.strip()},
                flags=[],
            )
        records = csv.reader(
            io.StringIO(body, newline=""),
            strict=True,
            delimiter="," if source.suffix == ".csv" else "\t",
        )
        rows, locations, formulas = [], {}, {}
        for i, row in enumerate(records, 1):
            if i > 1000 or len(row) > 100 or len(row) + len(locations) > 4000:
                return {"flags": ["table_limit"]}
            cells = {}
            for j, value in enumerate(row, 1):
                if len(value) > 1024 or not value.isprintable():
                    return {"flags": ["table_limit"]}
                key = f"R{i}C{j}"
                cells[str(j)] = key
                locations[key] = value
                if value.lstrip().startswith(("=", "+", "-", "@")) and not re.fullmatch(
                    r"[+-]\d+(?:\.\d+)?", value
                ):
                    formulas[key] = {"expression": value, "cached": None}
            if cells:
                rows.append(["csv", cells])
        return dict(
            locations=locations,
            rows=rows,
            formulas=formulas,
            flags=["formula"] if formulas else [],
        )
    except (UnicodeError, csv.Error):
        return {"flags": ["invalid_text"]}


def _visual(source, profile):
    result = profile.inspect(source)
    flags = result.get("flags")
    if type(flags) is not list or not all(type(f) is str for f in flags):
        fail(502, "Invalid inspection flags")
    if set(flags) & {"engine_failure", "engine_timeout"}:
        fail(503, "Inspection engine unavailable")
    if set(flags) - REVIEW_FLAGS:
        return {"flags": flags}
    locations, ocr = {}, {}
    pages = result.get("pages")
    if type(pages) is not list or not 1 <= len(pages) <= 24:
        fail(502, "Invalid page evidence")
    for n, page in enumerate(pages, 1):
        if (
            type(page) is not dict
            or type(page.get("page")) is not int
            or page["page"] != n
            or type(page.get("text")) is not str
            or type(page.get("mixed_scan", False)) is not bool
        ):
            fail(502, "Invalid page evidence")
        key = f"P{n}"
        if page.get("mixed_scan"):
            if "mixed_scan" not in flags or not page["text"].strip():
                fail(502, "Missing scan evidence")
            # Keep the selectable text and OCR separate. A footer is not proof
            # of body coverage. The body still needs ordinary OCR validation.
            locations[key + "TEXT"] = page["text"]
        elif page["text"].strip():
            if "ocr" in page:
                fail(502, "Unmarked scan evidence")
            locations[key] = page["text"]
            continue
        spans = page.get("ocr")
        if (
            not profile.ocr
            or type(spans) is not list
            or not spans
            or "paddleocr" not in result.get("engines", [])
        ):
            return {"flags": sorted(set(flags) | {"no_ocr"})}
        if len(spans) > 160:
            fail(502, "Invalid OCR evidence")
        for span in spans:
            if (
                type(span) is not dict
                or type(span.get("text")) is not str
                or len(span["text"]) > 512
                or type(span.get("confidence")) not in (int, float)
                or not 0 <= span["confidence"] <= 1
                or type(span.get("box")) is not list
                or len(span["box"]) != 4
                or any(type(x) is not int for x in span["box"])
            ):
                fail(502, "Invalid OCR evidence")
        locations[key] = "\n".join(span["text"] for span in spans)
        if not locations[key].strip():
            return {"flags": sorted(set(flags) | {"no_ocr"})}
        if page.get("mixed_scan"):
            copied = "".join(c for c in page["text"] if c.isalnum()).casefold()
            recognized = "".join(c for c in locations[key] if c.isalnum()).casefold()
            if not recognized or recognized in copied:
                return {"flags": sorted(set(flags) | {"incomplete_scan"})}
        ocr[key] = spans
    if ("mixed_scan" in flags) != any(p.get("mixed_scan", False) for p in pages):
        fail(502, "Inconsistent scan evidence")
    return dict(
        locations=locations,
        ocr=ocr,
        flags=sorted(set(flags) | ({"ocr_only"} if ocr else set())),
    )


def _parse(source, profile):
    suffix = source.suffix
    with source.open("rb") as stream:
        head = stream.read(12)
    if suffix in TEXT:
        if head.startswith((b"PK\x03\x04", *VISUAL.values())):
            return {"flags": ["format_mismatch"]}
        return _text(source)
    if suffix in OFFICE and head.startswith(b"PK\x03\x04"):
        return _office(source)
    if suffix in VISUAL and head.startswith(VISUAL[suffix]):
        return _visual(source, profile)
    return {"flags": ["format_mismatch"]}


def _report(meta, raw):
    # A worker may provide observations only. It cannot override the original,
    # scope, parser version or disposition, even with a malformed response.
    allowed = {"locations", "flags", "rows", "formulas", "sheets", "ocr"}
    if type(raw) is not dict or not set(raw) <= allowed:
        fail(502, "Unexpected inspection fields")
    flags = raw.get("flags")
    locations = raw.get("locations", {})
    if (
        type(flags) is not list
        or not all(type(f) is str and re.fullmatch("[a-z_]{1,64}", f) for f in flags)
        or type(locations) is not dict
        or not all(
            type(k) is str and re.fullmatch("[A-Z0-9!]{1,120}", k) and type(v) is str
            for k, v in locations.items()
        )
    ):
        fail(502, "Invalid collection evidence")
    if set(flags) - REVIEW_FLAGS:
        return dict(
            meta,
            flags=sorted(set(flags)),
            quarantined=True,
            locations={},
            status="uncertain",
        )
    if not any(value.strip() for value in locations.values()):
        return dict(
            meta,
            flags=["empty_evidence"],
            quarantined=True,
            locations={},
            status="uncertain",
        )
    rows = raw.get("rows", [])
    formulas = raw.get("formulas", {})
    sheets = raw.get("sheets", {})
    if (
        type(rows) is not list
        or any(
            type(row) is not list
            or len(row) != 2
            or type(row[0]) is not str
            or type(row[1]) is not dict
            or not all(
                type(k) is str and type(loc) is str and loc in locations
                for k, loc in row[1].items()
            )
            for row in rows
        )
        or type(formulas) is not dict
        or bool(formulas) != ("formula" in flags)
        or any(
            k not in locations
            or type(v) is not dict
            or set(v) != {"expression", "cached"}
            or type(v["expression"]) is not str
            or not (v["cached"] is None or type(v["cached"]) is str)
            for k, v in formulas.items()
        )
        or type(sheets) is not dict
        or any(
            type(k) is not str
            or not re.fullmatch("S[1-9][0-9]?", k)
            or type(v) is not str
            or len(v) > 31
            or not v.isprintable()
            for k, v in sheets.items()
        )
        or (
            meta["format"] == ".xlsx"
            and any(
                k.partition("!")[0] not in sheets
                or not re.fullmatch(r"S[1-9][0-9]?![A-Z]{1,3}[1-9][0-9]{0,6}", k)
                for k in locations
            )
        )
    ):
        fail(502, "Invalid table evidence")
    result = describe(dict(meta, **raw, quarantined=False))
    if len(encode(result).encode()) > MAX_REPORT:
        return dict(
            meta,
            flags=["preview_limit"],
            quarantined=True,
            locations={},
            status="uncertain",
        )
    return result


def inspect(a, project, name, digest, size, blocks):
    """Inspect a stream once. The filename contributes only a checked suffix."""
    if (
        type(name) is not str
        or type(digest) is not str
        or not DIGEST.fullmatch(digest)
        or integer(size, 1) > MAX_FILE
    ):
        fail(400, "Invalid collection source")
    ext = Path(name).suffix.lower()
    supported = ext in OFFICE or ext in VISUAL or ext in TEXT
    bounded = supported and not (
        (ext in TEXT and size > 128 << 10) or (ext in OFFICE and size > 32 << 20)
    )
    profile = _profile(a)
    meta = dict(
        project=ident(project),
        digest=digest,
        size=size,
        format=ext if supported else ".other",
        parser=_parser(profile),
        policy=POLICY_VERSION,
    )
    with ExitStack() as stack:
        if bounded:
            if a is None:
                root = stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="collection-evidence-")
                )
                source = Path(root).resolve() / ("evidence" + ext)
            else:
                source = stack.enter_context(a.collection_store(project).scratch(ext))
        h, n = hashlib.sha256(), 0
        with ExitStack() as transfer:
            out = transfer.enter_context(source.open("xb")) if bounded else None
            for block in blocks:
                n += len(block)
                if n > size:
                    fail(409, "Inspection size mismatch")
                h.update(block)
                if out is not None:
                    out.write(block)
        if (n, h.hexdigest()) != (size, digest):
            fail(409, "Inspection source mismatch")
        if not bounded:
            return _report(
                meta,
                {"flags": ["preview_limit" if supported else "unsupported_format"]},
            )
        try:
            raw = _parse(source, profile)
        except (TimeoutError, subprocess.TimeoutExpired):
            fail(503, "Inspection timed out")
        if filehash(source) != digest:
            fail(409, "Inspection source changed")
        return _report(meta, raw)
