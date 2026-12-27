"""Selected Office input only. No mailbox, send, filesystem or formula evaluation."""

import base64
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from io import StringIO
import re

from office_files import sha
from office_intake import _basename
from office_form_parts import MAX_BYTES, Review, need, inspect, cell, node
from office_form_grid import _sheets, value, rich
from office_forms import checksum, ZONE


def selection(item):
    need(type(item) is dict and set(item) == {"name", "body"})
    name = _basename(item["name"])
    body = item["body"]
    need(type(body) is str and len(body) <= ((MAX_BYTES + 2) // 3) * 4)
    try:
        data = base64.b64decode(body, validate=True)
    except ValueError as exc:
        raise Review() from exc
    need(0 < len(data) <= MAX_BYTES and body == base64.b64encode(data).decode())
    return name, data, name.rsplit(".", 1)[-1].lower()


def _message(data):
    need(
        0 < len(data) <= MAX_BYTES
        and not re.search(rb"\x00", data[:512])
        and len(data.splitlines()) <= 20000
        and len(re.findall(rb"(?im)^content-type:", data)) <= 48
    )
    try:
        msg = BytesParser(policy=policy.default).parsebytes(data)
        parts = list(msg.walk())
        need(
            len(parts) <= 48
            and not any(
                x.defects or x.get_content_type() == "message/rfc822" for x in parts
            )
        )
        subject = str(msg.get("Subject", "")).strip()
        need(
            len(subject) <= 240
            and subject.isprintable()
            and not any(c in subject for c in ("\r", "\n"))
        )
        part = msg.get_body(preferencelist=("plain",))
        text = part.get_content() if part else ""
        files = []
        for n, child in enumerate(msg.iter_attachments(), 1):
            need(n <= 16 and not child.is_multipart())
            raw = child.get_payload(decode=True)
            need(type(raw) is bytes and len(raw) <= MAX_BYTES)
            files.append(
                (
                    dict(
                        ref=n,
                        name=_basename(child.get_filename() or f"attachment-{n}"),
                        size=len(raw),
                        digest=sha(raw),
                    ),
                    raw,
                )
            )
        return dict(
            subject=subject,
            text=text[:6000],
            partial=len(text) > 6000 or not bool(text),
            attachments=[m for m, _ in files],
        ), files
    except (
        ValueError,
        LookupError,
        RecursionError,
        TypeError,
        AttributeError,
        IndexError,
        UnicodeError,
    ) as exc:
        raise Review() from exc


def mail(data):
    view, _ = _message(data)
    return dict(
        view,
        status="private_mail",
        source="selected_eml",
        digest=sha(data),
        authoritative=False,
        remoteDraft=False,
        sent=False,
    )


def attachment(data, ref, digest):
    _, files = _message(data)
    need(type(ref) is int and 1 <= ref <= len(files))
    item, raw = files[ref - 1]
    need(item["digest"] == digest, "revalidate")
    return item["name"], raw, item["name"].rsplit(".", 1)[-1].lower()


def _line(text):
    chunks = []
    for char in text:
        if not chunks or len((chunks[-1] + char).encode()) > 74:
            chunks.append("")
        chunks[-1] += char
    return "\r\n ".join(chunks)


def local_draft(subject, content, when, now):
    need(
        type(subject) is str
        and 1 <= len(subject.strip()) <= 160
        and subject.isprintable()
    )
    need(
        type(content) is str
        and 1 <= len(content.strip()) <= 4000
        and "\0" not in content
    )
    if when is None:
        msg = EmailMessage(policy=policy.SMTP)
        msg["Subject"] = subject
        msg["X-Unsent"] = "1"
        msg.set_content(content, charset="utf-8")
        data = msg.as_bytes()
        name = "回复草稿.eml"
    else:
        need(
            type(when) is str
            and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", when)
        )
        try:
            start = (
                datetime.fromisoformat(when)
                .replace(tzinfo=ZONE)
                .astimezone(timezone.utc)
            )
        except (ValueError, OverflowError) as exc:
            raise Review() from exc
        need(2000 <= start.year <= 2200)

        def stamp(dt):
            return dt.strftime("%Y%m%dT%H%M%SZ")

        def field(x):
            return (
                x.replace("\\", "\\\\")
                .replace(";", "\\;")
                .replace(",", "\\,")
                .replace("\r", "")
                .replace("\n", "\\n")
            )

        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Hestia//Private//ZH",
            "BEGIN:VEVENT",
            "UID:" + checksum([subject, content, when])[:32] + "@hestia.invalid",
            "DTSTAMP:" + stamp(datetime.fromtimestamp(now, tz=timezone.utc)),
            "DTSTART:" + stamp(start),
            "DTEND:" + stamp(start + timedelta(minutes=30)),
            "SUMMARY:" + field(subject),
            "DESCRIPTION:" + field(content),
            "STATUS:TENTATIVE",
            "CLASS:PRIVATE",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
        data = ("\r\n".join(_line(x) for x in lines) + "\r\n").encode()
        name = "日历草稿.ics"
    return dict(
        status="private_artifact",
        name=name,
        digest=sha(data),
        size=len(data),
        body=base64.b64encode(data).decode(),
        sent=False,
        remoteDraft=False,
    )


def _grid(data):
    book = inspect(data)
    need(book.kind == "xlsx")
    sheets = _sheets(book)
    need(len(sheets) == 1)
    sheet, (path, hidden) = next(iter(sheets.items()))
    need(not hidden)
    shared = book.xml.get("xl/sharedStrings.xml")
    strings = [] if shared is None else [rich(x) for x in shared.findall(node("si"))]
    area = book.xml[path]
    need(
        not any(
            n.get("hidden") in ("1", "true") or n.tag in {node("mergeCell"), node("f")}
            for n in area.iter()
        )
    )
    staged = {}
    width = 0
    count = 0
    for entry in area.iter(node("c")):
        row, col = cell(entry.get("r", ""))
        count += 1
        need(
            col <= 32
            and row <= 1001
            and count <= 5000
            and entry.get("t", "n") in {"inlineStr", "s", "n"}
        )
        need(col not in staged.setdefault(row, {}))
        staged[row][col] = value(entry, strings)
        width = max(width, col)
    return sheet, [
        (i, [line.get(c, "") for c in range(1, width + 1)])
        for i, line in sorted(staged.items())
    ]


def _read(data, ext):
    try:
        if ext == "xlsx":
            return _grid(data)
        need(ext == "csv" and data.count(b"\n") <= 1200 and data.count(b",") <= 12000)
        reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        lines = []
        for row in reader:
            need(len(lines) < 1001 and len(row) <= 32)
            lines.append((reader.line_num, row))
        return "", lines
    except (
        IndexError,
        KeyError,
        UnicodeError,
        ValueError,
        TypeError,
        csv.Error,
    ) as exc:
        raise Review() from exc


def combine(items, measure, unit, unique):
    """Literal values only. Exact duplicates retain all source locations before optional de-dup."""
    need(type(items) is list and 1 <= len(items) <= 8 and type(unique) is bool)
    need(
        type(measure) is str
        and type(unit) is str
        and (not measure or unit and measure != unit),
        "ask_unit",
    )
    headers = None
    groups = {}
    sources = []
    total = 0
    num = 0
    for source, item in enumerate(items, 1):
        name, raw, ext = selection(item)
        total += len(raw)
        need(total <= MAX_BYTES)
        sheet, lines = _read(raw, ext)
        need(lines and lines[0][0] == 1 and bool(lines[0][1]))
        fields = lines[0][1]
        need(
            len(set(fields)) == len(fields)
            and all(
                x and x.strip() == x and len(x) <= 60 and x.isprintable()
                for x in fields
            )
        )
        need(headers is None or fields == headers, "columns_changed")
        headers = fields
        if measure:
            need(measure in headers and unit in headers, "ask_unit")
        sources.append(
            dict(name=name, sheet=sheet, digest=sha(raw), count=len(lines) - 1)
        )
        for n, values in lines[1:]:
            need(
                len(values) == len(headers)
                and all(x.isprintable() and len(x) <= 256 for x in values)
            )
            num += 1
            need(num <= 1000 and num * len(headers) <= 5000)
            groups.setdefault(tuple(values), []).append([source, n])
    need(num > 0)
    totals = {}
    records = []
    for values, refs in groups.items():
        if measure:
            amount = values[headers.index(measure)]
            symbol = values[headers.index(unit)]
            need(symbol and len(symbol) <= 32 and symbol == symbol.strip(), "ask_unit")
            need(
                re.fullmatch(r"-?(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,6})?", amount),
                "ask_quantity",
            )
            totals[symbol] = totals.get(symbol, Decimal(0)) + Decimal(amount) * (
                1 if unique else len(refs)
            )
        if len(records) < 60:
            records.append(dict(values=list(values), locations=refs))
    return dict(
        status="private_analysis",
        sources=sources,
        header=headers,
        rows=records,
        totalRows=num,
        duplicates=num - len(groups),
        partial=len(groups) > len(records),
        unique=unique,
        totals=[dict(unit=u, value=format(t, "f")) for u, t in totals.items()],
        authoritative=False,
    )
