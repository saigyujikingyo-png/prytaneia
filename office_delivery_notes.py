"""One explicit kind of shared Office evidence. No OCR, private files or agents.

Only the controlled library publisher can register an official source. The
source is a small, typed handoff, one per company, business line and side.
An index can locate a document but cannot establish its facts or grant access.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
import re

from central import Rejected
from office_erp import _validate_value
from office_files import fail, sha
from office_library import _document, _meta, _receipt, digest
from office_resume import ZONE

SALES = "销售"
STORE = "仓库"
DATES = {SALES: "承诺发货日", STORE: "最早可发日"}
BASE = {"事项编号", "环节", "货品编码", "数量", "单位", "有效至"}
FIELDS = BASE | set(DATES.values())
LIMIT = 2048
CAP = 160


def end_of(day):
    _validate_value("date", day)
    return int(
        datetime.combine(
            date.fromisoformat(day) + timedelta(days=1), time(), ZONE
        ).timestamp()
    )


def parse(raw):
    """A display label cannot set a role. Reject extra fields and duplicate keys."""
    if not raw or len(raw) > LIMIT:
        raise ValueError
    lines = raw.decode("utf-8-sig").replace("\r\n", "\n").removesuffix("\n").split("\n")
    if len(lines) != 7:
        raise ValueError
    fields = {}
    for line in lines:
        if not line.isprintable():
            raise ValueError
        pair = re.split("[：:]", line, maxsplit=1)
        if len(pair) != 2:
            raise ValueError
        name, value = (s.strip(" ") for s in pair)
        if not value or name in fields or name not in FIELDS:
            raise ValueError
        fields[name] = value
    side = fields.get("环节")
    if side not in DATES or set(fields) != BASE | {DATES[side]}:
        raise ValueError
    for name in ("事项编号", "货品编码"):
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", fields[name]):
            raise ValueError
    due = fields[DATES[side]]
    if due == "待核实":
        due = None
    else:
        _validate_value("date", due)
    _validate_value("quantity", fields["数量"])
    if not Decimal(fields["数量"]) or fields["单位"] not in {
        "kg",
        "g",
        "t",
        "L",
        "件",
        "桶",
        "袋",
        "箱",
    }:
        raise ValueError
    return dict(
        ref=fields["事项编号"],
        side=side,
        sku=fields["货品编码"],
        quantity=fields["数量"],
        unit=fields["单位"],
        date=due,
        through=fields["有效至"],
        until=end_of(fields["有效至"]),
    )


def _decode(data):
    try:
        return parse(data)
    except (ValueError, OverflowError, OSError):
        fail(400, "Check the delivery note fields")


def inspect_submission(a, actor, parts):
    """Reject unusable files at preview. Never look up a hidden document by ref."""
    keys = set()
    notes = []
    for row, body in parts:
        if row["size"] > LIMIT or not row["name"].lower().endswith((".txt", ".md")):
            fail(400, "Expected a short delivery note")
        if isinstance(body, bytes):
            note = _decode(body)
        else:
            with a.store.verified(row["digest"], row["size"]) as blocks:
                note = _decode(b"".join(blocks))
        key = note["ref"], note["side"]
        if key in keys:
            fail(409, "One note per business line and side")
        keys.add(key)
        if row["action"] != "identical":
            if note["until"] <= a.now():
                fail(409, "Expired handoff")
            a._valid_until(note["until"])
            if row["doc"]:
                d, _ = _document(a, actor, row["doc"])
                fixed = _receipt(a, "@library", "handoff.identity", d["id"])
                if fixed and fixed != _route(d["project"], *key):
                    fail(409, "Keep the original line and side")
        notes.append(note)
    return notes


def _extract(a, actor, doc, version):
    v = a.version(actor, doc, version)
    if v["bytes"] > LIMIT or not _meta(a, actor, v)["name"].lower().endswith(
        (".txt", ".md")
    ):
        fail(400, "Expected a short delivery note")
    data = a.read(actor, doc, version, max_bytes=LIMIT)
    if sha(data) != v["blob"]:
        fail(503)
    return _decode(data)


def _route(company, ref, side):
    return digest(["delivery.route/1", company, ref, side])


def check(a, actor, d, version):
    note = _extract(a, actor, d["id"], version)
    route = _route(d["project"], note["ref"], note["side"])
    registered = _receipt(a, "@library", "handoff.route", route)
    fixed = _receipt(a, "@library", "handoff.identity", d["id"])
    if (registered and registered != d["id"]) or (fixed and fixed != route):
        fail(409, "Use the original document for this line and side")
    if note["until"] <= a.now():
        fail(409, "Expired handoff")
    a._valid_until(note["until"])
    return note


def comparable(left, right):
    return (
        left["ref"] == right["ref"]
        and left["sku"] == right["sku"]
        and left["unit"] == right["unit"]
        and Decimal(left["quantity"]) == Decimal(right["quantity"])
        and left["date"] is not None
        and right["date"] is not None
    )


def register(a, actor, plan):
    """Runs in Files.publish's transaction, before advancing the head."""
    info = plan["entries"][0]
    company, doc, version = info["company"], info["doc"], info["version"]
    note = plan["delivery"]
    route = _route(company, note["ref"], note["side"])
    a.remember("@library", "handoff.route", route, doc, lambda: doc)
    a.remember("@library", "handoff.identity", doc, route, lambda: route)
    index = dict(
        doc=doc,
        side=note["side"],
        ref=note["ref"],
        until=note["until"],
        signature=digest(note),
        author=info["author"],
    )
    a.remember("@library", "handoff.index", version, index, lambda: index)
    a.event("handoff-issued", version, actor)


def _live(a, actor, d, row, index):
    try:
        if (
            index["doc"] != d["id"]
            or index["author"] != row["author"]
            or index["until"] <= a.now()
        ):
            return None
        note = _extract(a, actor, d["id"], d["head"])
        route = _route(d["project"], note["ref"], note["side"])
        if (
            digest(note) != index["signature"]
            or note["until"] != index["until"]
            or note["side"] != index["side"]
            or note["ref"] != index["ref"]
            or _receipt(a, "@library", "handoff.identity", d["id"]) != route
            or _receipt(a, "@library", "handoff.route", route) != d["id"]
        ):
            return None
        return note
    except (OSError, ValueError, Rejected):
        return None


def pairs(a, actor, project):
    """Return only documents discoverable and readable by this viewer.

    Group *after* permission filtering. In particular an inaccessible side
    cannot even affect the viewer's 'one visible note' question.
    """
    query = """
        SELECT d.id, v.source, v.author AS publisher, o.author, r.reply
        FROM docs d JOIN versions v ON v.id=d.head AND v.doc=d.id AND v.kind='published'
        JOIN versions o ON o.id=v.source AND o.doc=d.id AND o.kind='draft'
        JOIN receipts r ON r.actor='@library' AND r.op='handoff.index' AND r.nonce=v.source
        WHERE d.project=? ORDER BY v.rowid DESC
    """
    grouped = {}
    role = None
    for row in a.db.execute(query, (project,)):
        try:
            d, role = _document(a, actor, row["id"])
            if role not in ("reviewer", "editor"):
                continue
            a.need(actor, d["id"], "history", "edit" if role == "editor" else "publish")
        except Rejected:
            continue
        index = json.loads(row["reply"])
        item = dict(
            doc=d["id"],
            version=d["head"],
            author=row["author"],
            publisher=row["publisher"],
            title=d["title"],
            side=index["side"],
            epoch=d["epoch"],
        )
        grouped.setdefault(index["ref"], []).append((d, row, index, item))
    # The size warning must not reveal even the volume of cases assigned
    # exclusively to other people. Never compare a partially scanned group.
    field = "author" if role == "editor" else "publisher"
    mine = [
        (ref, rows)
        for ref, rows in grouped.items()
        if any(row[field] == actor for _, row, _, _ in rows)
    ]
    if len(mine) > CAP:
        return None
    result = []
    for ref, entries in mine:
        sides = {}
        for d, row, index, item in entries:
            item["note"] = _live(a, actor, d, row, index)
            sides[item["side"]] = item
        if len(sides) != len(entries) or any(name not in DATES for name in sides):
            continue
        result.append((ref, [sides[k] for k in DATES if k in sides]))
    return result
