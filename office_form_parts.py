"""Bounded, non-executing reader for the forms pilot. Unsupported parts stay with the owner.

Preserve the original bytes of every package part outside the approved slots.
No filesystem names are taken from the archive, and no link is dereferenced.
"""

from dataclasses import dataclass
from io import BytesIO
import posixpath
import re
import stat
import struct
from xml.parsers import expat
from xml.etree import ElementTree as ET
import zipfile
import zlib

SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_XML = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
MAX_BYTES = 1 << 20
MAX_RAW = 8 << 20
MAX_PART = 3 << 20
MAX_CELLS = 5000
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,5})")
SAFE_PART = re.compile(
    r"(?:\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:core|app|custom)\.xml|"
    r"(?:xl|word)/(?:theme/theme[0-9]+\.xml|media/[a-zA-Z0-9._-]+\.(?:png|jpg|jpeg)|"
    r"(?:[a-zA-Z]+/)?_rels/[a-zA-Z0-9._-]+\.(?:xml|vml)\.rels)|"
    r"xl/(?:workbook|worksheets/sheet[0-9]+|drawings/drawing[0-9]+|styles|sharedStrings|"
    r"comments[0-9]+|comments/comment[0-9]+)\.xml|xl/drawings/commentsDrawing[0-9]+\.vml|"
    r"word/(?:document|styles|stylesWithEffects|settings|webSettings|fontTable|numbering|"
    r"footnotes|endnotes|comments|header[0-9]+|footer[0-9]+)\.xml)"
)
SUPPORTED_LINK = {
    "officeDocument",
    "worksheet",
    "styles",
    "theme",
    "sharedStrings",
    "drawing",
    "image",
    "comments",
    "vmlDrawing",
    "core-properties",
    "extended-properties",
    "custom-properties",
    "settings",
    "webSettings",
    "fontTable",
    "numbering",
    "header",
    "footer",
    "endnotes",
    "footnotes",
    "stylesWithEffects",
}


class Review(ValueError):
    """Closed set of employee-facing outcomes. Never include the original XML."""

    def __init__(self, code="manual_review"):
        super().__init__(code)
        self.code = code


def need(condition, code="manual_review"):
    if not condition:
        raise Review(code)


def cell(address):
    match = CELL.fullmatch(address) if type(address) is str else None
    need(match)
    letter, n = match.groups()
    col = 0
    for ch in letter:
        col = col * 26 + ord(ch) - 64
    need(col <= 16384)
    return int(n), col


def local(name):
    return name.rsplit("}", 1)[-1]


def node(tag, ns=SHEET):
    return "{" + ns + "}" + tag


def bounded_xml(raw):
    # XML 1.0 UTF-8 only. Never expand a DTD or process an instruction.
    text = raw.decode("utf-8-sig")
    need(
        "\x00" not in text
        and "<!" not in text
        and "<?" not in re.sub(r"^\s*<\?xml\s+[^?]*\?>", "", text)
    )
    declaration = re.match(r"^\s*<\?xml\s+([^?]*)\?>", text)
    if declaration and "encoding" in declaration[1]:
        need(re.search(r"""encoding\s*=\s*['"]utf-?8['"]""", declaration[1], re.I))
    parser = expat.ParserCreate(namespace_separator="}")
    depth = count = 0

    def enter(tag, attrs):
        nonlocal depth, count
        depth += 1
        count += 1
        need(depth <= 72 and count <= 45000 and len(attrs) <= 128)
        name = local(tag)
        need(
            name
            not in {
                "oleObject",
                "object",
                "objectPr",
                "control",
                "controls",
                "connection",
                "externalReference",
                "hyperlink",
                "hyperlinks",
                "webPublishItems",
                "embeddedObject",
                "externalData",
                "altChunk",
                "ins",
                "del",
                "instrText",
                "fldChar",
                "fldSimple",
                "dataBinding",
                "subDoc",
                "attachedTemplate",
                "sheetProtection",
                "workbookProtection",
                "documentProtection",
                "formula",
                "formula1",
                "formula2",
                "dynamicFilter",
                "calcChain",
                "autoFilter",
                "dataValidation",
                "pivotTable",
                "definedNamesUnsupported",
                "script",
                "AlternateContent",
            }
        )

    def leave(_):
        nonlocal depth
        depth -= 1

    parser.StartElementHandler, parser.EndElementHandler = enter, leave
    parser.Parse(raw, True)
    return ET.fromstring(raw)


def spans(raw, ns, target):
    # Expat byte offsets also work for non-ASCII sheet names. Only called on
    # XML already accepted by bounded_xml. Namespace prefixes are immaterial.
    p = expat.ParserCreate(namespace_separator="}")
    start = None
    found = []

    def enter(tag, _):
        nonlocal start
        if tag == ns + "}" + target:
            need(start is None)
            start = p.CurrentByteIndex

    def leave(tag):
        nonlocal start
        if tag == ns + "}" + target:
            end = p.CurrentByteIndex
            if raw[end - 2 : end] != b"/>" or raw.find(b">", start, end) != end - 1:
                need(raw[end : end + 2] == b"</")
                end = raw.index(b">", end) + 1
            need(start is not None and start < end)
            found.append((start, end))
            start = None

    p.StartElementHandler, p.EndElementHandler = enter, leave
    p.Parse(raw, True)
    return found


def patch(raw, replacements):
    pieces, last = [], 0
    for (start, end), value in sorted(replacements.items()):
        need(last <= start < end <= len(raw))
        pieces.extend((raw[last:start], value))
        last = end
    return b"".join(pieces) + raw[last:]


def open_tag(raw):
    m = re.match(
        rb"""(<(?:[A-Za-z_][\w.-]*:)?[A-Za-z_][\w.-]*)(?:\s+[\w.:~-]+\s*=\s*(?:"[^">]*"|'[^'>]*'))*\s*/?>""",
        raw,
    )
    need(m is not None)
    head = m.group(0)
    tag = m[1][1:]
    need(head.endswith(b"/>") or raw.endswith(b"</" + tag + b">"))
    return head, tag


def _picture(name, data):
    if name.endswith(".png"):
        need(
            len(data) >= 45
            and data.startswith(b"\x89PNG\r\n\x1a\n")
            and data[12:16] == b"IHDR"
        )
        w, h = struct.unpack(">II", data[16:24])
        need(
            w
            and h
            and w * h <= 16000000
            and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")
        )
    else:
        need(data[:3] == b"\xff\xd8\xff" and data.endswith(b"\xff\xd9"))


def _parts(raw, *, allowed=SAFE_PART):
    need(
        type(raw) is bytes
        and 0 < len(raw) <= MAX_BYTES
        and raw.startswith(b"PK\x03\x04")
    )
    need(raw[-22:-18] == b"PK\x05\x06" and raw[-2:] == b"\0\0")
    data, seen, total = {}, set(), 0
    with zipfile.ZipFile(BytesIO(raw)) as z:
        need(0 < len(z.infolist()) <= 160)
        for part in z.infolist():
            name = part.filename
            need(
                part.orig_filename == name
                and name.casefold() not in seen
                and allowed.fullmatch(name)
            )
            seen.add(name.casefold())
            need(
                not (part.flag_bits & (1 | 64))
                and not stat.S_ISLNK(part.external_attr >> 16)
            )
            need(part.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
            total += part.file_size
            need(0 < part.file_size <= MAX_PART and total <= MAX_RAW)
            need(part.file_size <= 262144 + 160 * part.compress_size)
            data[name] = z.read(part)
            need(not part.comment and len(data[name]) == part.file_size)
    return data


def _rels(name, tree, parts, *, allowed=SUPPORTED_LINK):
    need(tree.tag == node("Relationships", REL_XML))
    base = "" if name == "_rels/.rels" else name.split("/_rels/", 1)[0]
    result = {}
    for rel in tree:
        need(rel.tag == node("Relationship", REL_XML))
        target = rel.attrib["Target"]
        scheme = rel.attrib["Type"]
        kind = scheme.split("/")[-1]
        need(
            kind in allowed
            and scheme.startswith(
                (
                    REL + "/",
                    "http://schemas.openxmlformats.org/package/2006/relationships/metadata/",
                    "http://schemas.microsoft.com/office/2007/relationships/",
                )
            )
        )
        need(
            rel.get("TargetMode", "Internal") == "Internal"
            and re.fullmatch(
                r"(?:/|\.\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", target
            )
        )
        target = posixpath.normpath(posixpath.join(base, target)).lstrip("/")
        key = rel.attrib["Id"]
        need(target in parts and key and key not in result)
        result[key] = (kind, target)
    return result


@dataclass
class Package:
    kind: str
    parts: dict
    xml: dict
    rels: dict
    warnings: tuple

    def rebuild(self, updates):
        need(updates.keys() <= self.parts.keys())
        stream = BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in self.parts.items():
                part = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
                part.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(part, updates.get(name, data))
        value = stream.getvalue()
        need(0 < len(value) <= MAX_BYTES, "manual_review")
        return value


def inspect(raw):
    try:
        parts = _parts(raw)
        common = {"[Content_Types].xml", "_rels/.rels"}
        need(common <= parts.keys())
        xml, links, warnings = {}, {}, set()
        for name, data in parts.items():
            if "/media/" in name:
                _picture(name, data)
                warnings.add("image")
                continue
            tree = xml[name] = bounded_xml(data)
            if name.endswith(".rels"):
                links[name] = _rels(name, tree, parts)
            if name.startswith("docProps/"):
                warnings.add("properties")
            if "comment" in name.lower():
                warnings.add("comments")
            if name.endswith(".vml"):
                need(
                    all(
                        n.get("ObjectType") == "Note"
                        for n in tree.iter()
                        if local(n.tag) == "ClientData"
                    )
                )
                need(not re.search(rb"\b(?:href|src|onload)\s*=", data, re.I))
            if re.search("header|footer", name) or any(
                local(n.tag)
                in {"headerFooter", "vanish", "webHidden", "oddHeader", "oddFooter"}
                for n in tree.iter()
            ):
                warnings.add("header_footer")
        root = xml["[Content_Types].xml"]
        need(root.tag == node("Types", TYPES))
        main = [
            file for k, file in links["_rels/.rels"].values() if k == "officeDocument"
        ]
        need(main in (["xl/workbook.xml"], ["word/document.xml"]))
        kind = "xlsx" if main[0].startswith("xl/") else "docx"
        need(
            not any(
                name.startswith("word/" if kind == "xlsx" else "xl/") for name in parts
            )
        )
        wanted = (
            "spreadsheetml.sheet" if kind == "xlsx" else "wordprocessingml.document"
        ) + ".main+xml"
        primary = []
        keys = set()
        for x in root:
            c = x.attrib["ContentType"]
            need(
                not re.search(
                    "macro|vba|oleobject|activex|external|signature|javascript", c, re.I
                )
            )
            key = x.get("PartName", x.get("Extension", "")).lower()
            need(key and key not in keys)
            keys.add(key)
            if c.endswith(".main+xml"):
                primary.append((x.get("PartName"), c))
        need(
            primary
            == [
                (
                    "/" + main[0],
                    "application/vnd.openxmlformats-officedocument." + wanted,
                )
            ]
        )
        return Package(kind, parts, xml, links, tuple(sorted(warnings)))
    except Review:
        raise
    except (
        AttributeError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        IndexError,
        ET.ParseError,
        expat.ExpatError,
        RuntimeError,
        OSError,
        NotImplementedError,
        zlib.error,
        zipfile.BadZipFile,
        EOFError,
        struct.error,
    ) as exc:
        raise Review() from exc
