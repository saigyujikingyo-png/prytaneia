"""One explicit kind of shared Office evidence. No OCR, private files or agents.

Only the controlled library publisher can register an official source. The
source is a small, typed handoff, one per company, business line and side.
An index can locate a document but cannot establish its facts or grant access.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re

from office_erp import _validate_value
from office_evidence import Evidence, LIMIT
from office_library import project_role
from office_resume import ZONE

SALES = "销售"
STORE = "仓库"
DATES = {SALES: "承诺发货日", STORE: "最早可发日"}
BASE = {"事项编号", "环节", "货品编码", "数量", "单位", "有效至"}
FIELDS = BASE | set(DATES.values())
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


HANDOFF = Evidence("delivery", "handoff", parse)
register = HANDOFF.register


def comparable(left, right):
    return (
        left["ref"] == right["ref"]
        and left["sku"] == right["sku"]
        and left["unit"] == right["unit"]
        and Decimal(left["quantity"]) == Decimal(right["quantity"])
        and left["date"] is not None
        and right["date"] is not None
    )


def pairs(a, actor, project):
    """A hidden counterpart cannot affect even the one-sided question."""
    grouped = {}
    field = "author" if project_role(a, actor, project) == "editor" else "publisher"
    for entry in HANDOFF.candidates(a, actor, project):
        grouped.setdefault(entry[2]["ref"], []).append(entry)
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
            note = HANDOFF.read(a, actor, d, row, index)
            if note and note["until"] <= a.now():
                item["expired"] = note["through"]
                note = None
            item["note"] = note
            sides[item["side"]] = item
        if len(sides) != len(entries) or any(name not in DATES for name in sides):
            continue
        result.append((ref, [sides[k] for k in DATES if k in sides]))
    return result
