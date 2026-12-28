"""Static format gate. No execution, extraction to disk, URLs, models or OCR."""

import codecs
import io
import re
import stat
import struct
import zipfile
import zlib

_MAIN = {"xlsx": "xl/workbook.xml", "docx": "word/document.xml", "pptx": "ppt/presentation.xml"}
_TAG = {"xlsx": b"workbook", "docx": b"document", "pptx": b"presentation"}
_ACTIVE = re.compile(rb"macroenabled|vbaproject|ddeauto|ddelink|javascript:|<!\s*(?:doctype|entity)|"
                     rb"targetmode\s*=\s*['\"]external|activex|oleobject", re.I)
_PDF = re.compile(rb"/(?:JavaScript|JS|Launch|OpenAction|EmbeddedFile|RichMedia|Encrypt|XFA)\b", re.I)


def _package(kind, raw):
    # Cap the central directory before constructing even one ZipInfo object.
    if not raw.startswith(b"PK\x03\x04") or raw[-22:-18] != b"PK\x05\x06":
        return False
    disk, start, count, total, length, offset, comment = struct.unpack("<4H2IH", raw[-18:])
    if (disk or start or count != total or not 1 <= count <= 2000 or length > 1 << 20
            or offset + length + 22 != len(raw) or comment):
        return False
    seen, expanded = set(), 0
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if len(z.infolist()) != count:
            return False
        for part in z.infolist():
            name = part.filename.casefold()
            expanded += part.file_size
            if (name in seen or part.filename != part.orig_filename
                    or name.startswith("/") or ".." in name.split("/") or ":" in name
                    or "\\" in name or part.flag_bits & (1 | 64) or stat.S_ISLNK(part.external_attr >> 16)
                    or part.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or expanded > 128 << 20 or part.file_size > 24 << 20
                    or part.file_size > max(1 << 20, part.compress_size * 200)
                    or any(x in name for x in ("vba", "macro", "activex", "externallinks/",
                           "embeddings/", "oleobject", "scripts/", "connections.xml", "querytables/"))
                    or name.endswith((".bin", ".exe", ".dll", ".vbs", ".js"))):
                return False
            seen.add(name)
            data = z.read(part)
            if name.endswith((".xml", ".rels")):
                if b"\0" in data or _ACTIVE.search(data) or not data.removeprefix(
                    codecs.BOM_UTF8
                ).lstrip().startswith(b"<"):
                    return False
                if name == "[content_types].xml" and _MAIN[kind].encode() not in data.lower():
                    return False
                if name == _MAIN[kind] and not re.search(
                    rb"<(?:[A-Za-z_][\w.-]*:)?" + _TAG[kind] + rb"\b", data
                ):
                    return False
        return {"[content_types].xml", "_rels/.rels", _MAIN[kind]} <= seen


def acceptable(name, size, blocks):
    """Conservative receipt screening only. Review revalidates before processing."""
    kind = name.rsplit(".", 1)[-1].lower()
    if kind in _MAIN:
        if size > 32 << 20:
            return False
        try:
            return _package(kind, b"".join(blocks))
        except (ValueError, RuntimeError, KeyError, EOFError, struct.error, zipfile.BadZipFile, zlib.error):
            return False
    if kind in ("txt", "md", "csv", "tsv"):
        reader = codecs.getincrementaldecoder("utf-8")()
        first = True
        try:
            for block in blocks:
                if first and block.startswith((b"%PDF-", b"PK\x03\x04", b"\x7fELF")):
                    return False
                first = False
                if b"\x00" in block:
                    return False
                reader.decode(block)
            reader.decode(b"", final=True)
            return True
        except UnicodeDecodeError:
            return False
    header, tail = b"", b""
    for block in blocks:
        if not header:
            header = block[:32]
        if kind == "pdf" and _PDF.search(tail[-32:] + block):
            return False
        tail = (tail + block)[-1024:]
    if kind == "pdf":
        return bool(re.match(rb"%PDF-[12]\.\d", header)) and b"%%EOF" in tail
    if kind in ("jpg", "jpeg"):
        return size >= 5 and header.startswith(b"\xff\xd8\xff") and tail.endswith(b"\xff\xd9")
    if kind == "png" and size >= 45:
        width, height = struct.unpack(">II", header[16:24])
        return (header.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
                and 0 < width * height <= 16000000
                and tail.endswith(b"\0\0\0\0IEND\xaeB\x60\x82"))
    return False
