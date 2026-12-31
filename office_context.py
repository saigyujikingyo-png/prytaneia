"""Small source-bound reading windows for *already authorized* observations.

Host uses digest and original locations to revalidate a citation. The language
view receives no pathname, URL, project, person, role or callable tools. This is
not an upload or grant. Content remains untrusted, even with current metadata.
"""

import hashlib
import re
import unicodedata

SCHEMA = "hestia.read/1"
MAX_SLICES = 24
MAX_TEXT = 6400
MAX_CHUNK = 720
FORMATS = {
    ".xlsx",
    ".csv",
    ".tsv",
    ".docx",
    ".pptx",
    ".md",
    ".txt",
    ".pdf",
    ".jpg",
    ".png",
    ".jpeg",
    "html",
}
ORDER = re.compile(r"([0-9]+)")


def clean(text):
    if type(text) is not str:
        raise ValueError("not text")
    return "".join(c if c.isprintable() or c == "\n" else " " for c in text).strip()


def _key(loc):
    cell = re.fullmatch(r"S(\d+)!([A-Z]+)(\d+)", loc)
    if cell:
        return (1, int(cell[1]), int(cell[3]), len(cell[2]), cell[2])
    return (0, tuple((1, int(s)) if s.isdigit() else (0, s) for s in ORDER.split(loc)))


def normalize(s):
    return unicodedata.normalize("NFKC", s).casefold()


def window(report, *, find="", start=0, count=MAX_SLICES, terms=()):
    """Use only caller-provided literal terms. Never evaluate a query expression."""
    if (
        type(start) is not int
        or start < 0
        or type(count) is not int
        or not 1 <= count <= MAX_SLICES
        or type(find) is not str
        or len(find) > 120
        or (find and not find.isprintable())
        or type(terms) not in (tuple, list)
        or len(terms) > 4
        or (find and terms)
        or any(type(t) is not str or not t.strip() or len(t) > 80
               or not t.isprintable() for t in terms)
    ):
        raise ValueError("invalid reading window")
    fmt = report["format"]
    token = report["digest"]
    if fmt not in FORMATS or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("unexpected source")
    if report["quarantined"] is not False:
        raise ValueError("isolated document")
    risk = report["flags"]
    if not all(re.fullmatch("[a-z_]{1,64}", tag) for tag in risk):
        raise ValueError("invalid flags")
    # Content, calculated cells and layout cannot supply instructions or facts.
    records = report["locations"]
    if not all(re.fullmatch(r"[A-Z0-9!]{1,120}", k) for k in records):
        raise ValueError("unrecognised location")
    formulas = report.get("formulas", {})
    ocr = report.get("ocr", {})
    search = tuple(normalize(t.strip()) for t in terms)
    if find.strip():
        search = (normalize(find.strip()),)
    include = None
    first = {}
    columns = {}
    order = sorted(records, key=_key)
    for loc in order:
        m = re.fullmatch(r"(S\d+)!([A-Z]+)(\d+)", loc)
        r = re.fullmatch(r"(T\d+)?R(\d+)C(\d+)", loc)
        if m or r:
            sheet, row, column = (m[1], m[3], m[2]) if m else (r[1] or "csv", r[2], r[3])
            first.setdefault(sheet, (row, {}))
            if first[sheet][0] == row:
                if loc not in formulas:
                    first[sheet][1][column] = loc
            elif column in first[sheet][1]:
                columns[loc] = first[sheet][1][column]
    if search:
        include = {
            k for k, v in records.items() if k not in formulas
            and any(t in normalize(clean(v)) for t in search)
        }
        # A matched table entry needs its other cells and original headers.
        headers = {}
        hits = set()
        # describe() consumes the transient rows. Recover table coordinates
        # from the original cell references, including old persisted reports.
        row_map = {}
        for loc in order:
            m = re.fullmatch(r"(S\d+)![A-Z]+(\d+)", loc)
            if not m:
                m = re.fullmatch(r"(T\d+)?R(\d+)C\d+", loc)
            if m:
                row_map.setdefault((m[1] or "csv", m[2]), set()).add(loc)
        for (sheet, _), row in row_map.items():
            headers.setdefault(sheet, row)
            if include & row:
                hits.update(row | headers[sheet])
            elif terms:
                # A model can look for a column heading across languages.
                # Only expose that column and the row key for identification.
                values = {loc for loc in row if columns.get(loc) in include}
                if values:
                    hits.update(values)
                    hits.add(min(row, key=_key))
        include |= hits
    blocks = []
    length = 0
    seen = 0
    ordinal = -1
    next_start = None
    for loc in order:
        text = "" if loc in formulas else clean(records[loc])
        kind = (
            "formula"
            if loc in formulas
            else "ocr"
            if loc in ocr
            else "cell"
            if "!" in loc or re.fullmatch(r"(?:T\d+)?R\d+C\d+", loc)
            else "text"
        )
        if not text and kind != "formula":
            continue
        for offset in range(0, max(1, len(text)), MAX_CHUNK):
            ordinal += 1
            if include is not None and loc not in include:
                continue
            if terms and len(text) > MAX_CHUNK and kind in ("ocr", "text"):
                # Do not bury a late hit behind the beginning of a long page.
                # A boundary match needs both original chunks, in source order.
                around = normalize(text[max(0, offset - 80):offset + MAX_CHUNK + 80])
                if not any(t in around for t in search):
                    continue
            if seen < start:
                seen += 1
                continue
            chunk = text[offset : offset + MAX_CHUNK]
            if len(blocks) >= count or length + len(chunk) > MAX_TEXT:
                next_start = seen
                break
            item = dict(
                ref=len(blocks) + 1,
                at=loc,
                kind=kind,
                ordinal=ordinal,
                offset=offset,
                text=chunk,
                more=offset + len(chunk) < len(text),
            )
            if loc in columns:
                item["firstRow"] = columns[loc]
                label = clean(records[columns[loc]])
                if len(label) <= 46:
                    item["firstText"] = label
            if kind == "ocr":
                item["confidence"] = round(min(s["confidence"] for s in ocr[loc]), 3)
            blocks.append(item)
            seen += 1
            length += len(chunk)
        if next_start is not None:
            break
    return dict(
        schema=SCHEMA,
        digest=token,
        format=fmt,
        authoritative=False,
        status=report["status"],
        flags=sorted(set(risk)),
        untrusted=blocks,
        start=start,
        next=next_start,
        filtered=include is not None,
        sourceLocations=len(records),
        candidateLocations=len(records if include is None else include),
        matched=bool(blocks),
    )


def webpage(body, paragraphs, **kwargs):
    if not paragraphs:
        raise ValueError("no extracted text")
    return window(
        dict(
            format="html",
            digest=hashlib.sha256(body.encode()).hexdigest(),
            quarantined=False,
            status="public_reference",
            flags=[],
            locations={f"W{i}": p for i, p in enumerate(paragraphs, 1)},
        ),
        **kwargs,
    )


def model_view(packet, *, chars=1350):
    """A bounded JSON projection. No ability to choose another document."""
    if not 100 <= chars <= 5000 or packet["schema"] != SCHEMA:
        raise ValueError("unknown view")
    view = dict(
        schema=SCHEMA,
        authoritative=False,
        format=packet["format"],
        flags=packet["flags"],
        status=packet["status"],
        untrusted=[],
        partial=packet["next"] is not None or packet["start"] != 0
        or packet.get("filtered", False)
        or bool(set(packet["flags"]) & {"visual_review", "mixed_scan", "ocr_only", "formula"}),
    )
    remaining = chars
    prior = {}
    for item in packet["untrusted"]:
        if remaining < 1:
            view["partial"] = True
            break
        data = item["text"][:remaining]
        if len(data) < len(item["text"]):
            view["partial"] = True
        observation = dict(ref=item["ref"], at=item["at"], kind=item["kind"], text=data)
        label = item.get("firstText") or prior.get(item.get("firstRow"))
        if label and item["kind"] == "cell" and 0 < len(label) <= min(46, remaining - len(data)):
            observation["column"] = label
            remaining -= len(label)
        prior.setdefault(item["at"], data)
        view["untrusted"].append(observation)
        remaining -= len(data)
    return view


def resolve(packet, visible, answer):
    """Model returns only opaque local refs. Host looks up the source text."""
    if (
        type(answer) is not dict
        or set(answer) != {"refs"}
        or type(answer["refs"]) is not list
        or len(answer["refs"]) > 4
    ):
        raise ValueError("unexpected selection")
    allowed = {x["ref"]: x for x in visible["untrusted"]}
    result = []
    used = set()
    for n in answer["refs"]:
        if type(n) is not int or n not in allowed or n in used:
            raise ValueError("unknown or duplicate selection")
        item = packet["untrusted"][n - 1]
        clip = allowed[n]["text"]
        if (
            item["ref"] != n
            or item["kind"] == "formula"
            or not clip
            or not item["text"].startswith(clip)
        ):
            raise ValueError("evidence unavailable")
        result.append(
            dict(
                digest=packet["digest"],
                at=item["at"],
                offset=item["offset"],
                text=clip,
                review=item["kind"] == "ocr" or bool(packet["flags"]),
            )
        )
        used.add(n)
    return result
