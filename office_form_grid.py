"""Address selection belongs to the employee, never the intent decoder."""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re
import unicodedata
from xml.sax.saxutils import escape

from office_form_parts import (
    MAX_CELLS,
    REL,
    SHEET,
    Review,
    cell,
    need,
    node,
    local,
    open_tag,
    patch,
    spans,
)

KEYS = ("customer", "date", "quantity", "unit_price", "amount")
LABELS = dict(
    customer=(
        "客户",
        "客户名称",
        "单位名称",
        "收货单位",
        "购货方",
        "客户名",
        "customer",
    ),
    date=("制单日期", "日期", "业务日期", "填表日期", "date"),
    quantity=(
        "数量",
        "需求数量",
        "采购数量",
        "quantity",
        "数量kg",
        "数量（kg）",
        "数量(kg)",
    ),
    unit_price=("单价", "单价（元）", "未税单价", "单价(元)", "unit price"),
    amount=("金额", "合计金额", "金额（元）", "总价", "金额(元)", "amount"),
)
ISO_BASE = date(1899, 12, 30)
N = node


def rich(n):
    return "".join(x.text or "" for x in n.iter(N("t")))


def numeric(text):
    need(re.fullmatch(r"-?\d{1,16}(?:\.\d{1,12})?", text))
    try:
        return Decimal(text)
    except InvalidOperation as e:
        raise Review() from e


def value(n, shared):
    typ = n.get("t", "n")
    text = n.findtext(N("v"), "")
    if typ == "inlineStr":
        return rich(n)
    if typ == "s":
        need(text.isascii() and text.isdecimal() and 0 <= int(text) < len(shared))
        return shared[int(text)]
    return text


def _sheets(pkg):
    book = pkg.xml["xl/workbook.xml"]
    relationships = pkg.rels["xl/_rels/workbook.xml.rels"]
    need(
        book.tag == N("workbook")
        and len(book.findall(N("sheets"))) == 1
        and len(book.findall(N("workbookPr"))) <= 1
    )
    if (prop := book.find(N("workbookPr"))) is not None:
        need(prop.get("date1904", "0") in ("0", "false"))
    sheets = {}
    paths = set()
    for x in book.find(N("sheets")):
        title = x.attrib["name"]
        need(x.tag == N("sheet") and 1 <= len(title) <= 31 and title.isprintable())
        kind, path = relationships[x.attrib[N("id", REL)]]
        need(
            kind == "worksheet"
            and path.startswith("xl/worksheets/")
            and path not in paths
        )
        need(title.casefold() not in {n.casefold() for n in sheets} and len(paths) < 16)
        sheets[title] = (path, x.get("state", "visible") != "visible")
        paths.add(path)
    need(
        paths
        == {p for p in pkg.parts if re.fullmatch("xl/worksheets/sheet[0-9]+.xml", p)}
    )
    need(any(not hidden for _, hidden in sheets.values()))
    for item in book.iter(N("definedName")):
        need(item.get("name") in ("_xlnm.Print_Area", "_xlnm.Print_Titles"))
        parts = (item.text or "").split(",")
        need(len(parts) <= 6)
        for part in parts:
            source, sep, area = part.rpartition("!")
            need(sep and source.strip("'").replace("''", "'") in sheets)
            need(
                re.fullmatch(
                    r"\$[A-Z]{0,3}\$?[0-9]{0,6}:\$[A-Z]{0,3}\$?[0-9]{0,6}", area
                )
            )
    return sheets


def _styles(pkg):
    s = pkg.xml.get("xl/styles.xml")
    if s is None:
        return [("0", "")]
    codes = {x.attrib["numFmtId"]: x.attrib["formatCode"] for x in s.iter(N("numFmt"))}
    formats = []
    for x in s.find(N("cellXfs")):
        num = x.get("numFmtId", "0")
        formats.append((num, codes.get(num, "")))
    need(formats)
    return formats


def _address(n, col):
    letter = ""
    while col:
        col, part = divmod(col - 1, 26)
        letter = chr(65 + part) + letter
    return letter + str(n)


def _rect(pair):
    a, b = map(cell, pair.split(":"))
    need(a[0] <= b[0] and a[1] <= b[1])
    return a, b


def _anchors(addr, vals):
    r, c = cell(addr)
    hints = []
    for r0, c0 in ((r, c - 1), (r - 1, c), (r - 2, c), (r, c - 2)):
        if r0 <= 0 or c0 <= 0:
            continue
        ref = _address(r0, c0)
        v = vals.get(ref, "").strip().rstrip(":：")
        if v and len(v) <= 50 and v.isprintable() and not re.fullmatch(r"[-\d.]+", v):
            hints.append((ref, v))
    return sorted(
        hints,
        key=lambda h: not any(h[1].lower() in labels for labels in LABELS.values()),
    )


def _formulas(entries):
    # No hidden calculations, dependencies on other sheets or volatile input.
    # A single explicit, locally reproducible amount is the narrow pilot.
    found = {}
    for name, entry in entries.items():
        for addr, n in entry["cells"].items():
            form = n.find(N("f"))
            if form is None:
                continue
            need(not form.attrib and not entry["hidden"] and not found)
            expression = re.sub(r"\s+", "", form.text or "").upper()
            m = re.fullmatch(
                r"ROUND\(\$?([A-Z]{1,3})\$?(\d+)\*\$?([A-Z]{1,3})\$?(\d+),2\)",
                expression,
            )
            need(m)
            a, b = m[1] + m[2], m[3] + m[4]
            need(len({addr, a, b}) == 3 and all(x in entry["cells"] for x in (a, b)))
            need(cell(a)[0] == cell(b)[0] == cell(addr)[0])
            found[name] = _amount_columns(entry, addr, a, b)
    need(found)
    return found


def _entries(pkg):
    sheets = _sheets(pkg)
    shared = (
        tuple(rich(n) for n in pkg.xml["xl/sharedStrings.xml"])
        if "xl/sharedStrings.xml" in pkg.parts
        else ()
    )
    formats = _styles(pkg)
    entries = {}
    tags = set(pkg.warnings)
    if shared:
        tags.add("strings")
    for title, (path, hidden) in sheets.items():
        doc = pkg.xml[path]
        need(doc.tag == N("worksheet") and len(doc.findall(N("sheetData"))) == 1)
        need(len(list(doc.iter(N("col")))) <= 512)
        need(
            len(list(doc.iter(N("f"))))
            == len(
                doc.findall(
                    N("sheetData") + "/" + N("row") + "/" + N("c") + "/" + N("f")
                )
            )
        )
        if hidden:
            tags.add("hidden_sheet")
        blocked = set()
        if any(x.get("hidden", "0") not in ("false", "0") for x in doc.iter(N("col"))):
            tags.add("hidden_columns")
        for c in doc.iter(N("col")):
            if c.get("hidden", "0") in ("false", "0") and float(c.get("width", 1)) > 0:
                continue
            a, b = int(c.attrib["min"]), int(c.attrib["max"])
            need(1 <= a <= b <= 16384)
            blocked.update(range(a, b + 1))
        fields, vals = {}, {}
        dims = []
        prior = 0
        for row in doc.find(N("sheetData")):
            need(row.tag == N("row") and len(row) <= MAX_CELLS)
            number = int(row.attrib["r"])
            need(prior < number <= 1048576)
            prior = number
            col = 0
            stop = (
                row.get("hidden", "0") not in ("0", "false")
                or float(row.get("ht", 1)) <= 0
            )
            if stop:
                tags.add("hidden_rows")
            for n in row:
                need(n.tag == N("c"))
                address = n.attrib["r"]
                r, c = cell(address)
                need(col < c)
                col = c
                need(len(n.findall(N("f"))) <= 1)
                need(r == number and len(fields) < MAX_CELLS and address not in fields)
                need(0 <= int(n.get("s", "0")) < len(formats))
                fields[address] = n
                vals[address] = value(n, shared)
                if stop or c in blocked:
                    dims.append(address)
        need(len(list(doc.iter(N("c")))) == len(fields))
        merged = []
        for x in doc.iter(N("mergeCell")):
            need(len(merged) < 256)
            merged.append(_rect(x.attrib["ref"]))
        entries[title] = dict(
            path=path,
            hidden=hidden,
            cells=fields,
            values=vals,
            blocked=set(dims),
            merged=merged,
        )
    return entries, formats, sorted(tags)


def _can_write(entry, ref):
    if ref in entry["blocked"]:
        return False
    r, c = cell(ref)
    return all(
        not (a <= r <= x and b <= c <= y) or (a, b) == (r, c)
        for (a, b), (x, y) in entry["merged"]
    )


def _label(text):
    return unicodedata.normalize("NFKC", text).strip().rstrip(":").casefold()


def _amount_columns(entry, total, left, right):
    """Multiplication has no operand roles. Require visible, local column evidence."""
    row = cell(total)[0]
    need(row > 1, "remap_required")
    values = entry["values"]
    columns = {}
    has_mass = False
    mass = {"kg", "千克", "公斤"}
    money = {"cny", "元", "人民币元"}
    permitted = {
        "quantity": mass,
        "unit_price": money | {f"{c}/{u}" for c in money for u in mass},
        "amount": money,
    }
    for address, value_text in values.items():
        r, c = cell(address)
        if r != row - 1:
            continue
        heading = _label(value_text)
        target = _address(row, c)
        if heading in {"单位", "计量单位", "unit", "币种", "currency"}:
            quantity_unit = heading not in {"币种", "currency"}
            need(
                _can_write(entry, address) and _can_write(entry, target)
                and _label(values.get(target, "")) in (mass if quantity_unit else money),
                "ask_unit",
            )
            has_mass |= quantity_unit
            continue
        if target not in (total, left, right):
            continue
        need(
            _can_write(entry, address) and _can_write(entry, target)
            and entry["cells"][target].get("t", "n") == "n",
            "remap_required",
        )
        # The narrow template has one header row. A spanning heading cannot
        # unambiguously label an operand, even at its top-left anchor.
        need(
            not any(y >= c >= b and a <= row and x >= r
                    for (a, b), (x, y) in entry["merged"]),
            "remap_required",
        )
        match = re.fullmatch(r"(.+?)\s*\(([^()]*)\)", heading)
        name = match[1] if match else heading
        role = next((k for k in permitted if name in LABELS[k]), None)
        need(role and role not in columns, "remap_required")
        if match:
            unit = re.sub(r"\s+", "", match[2])
            need(unit in permitted[role], "ask_unit")
            if role == "quantity" or role == "unit_price" and "/" in unit:
                has_mass = True
        elif role == "quantity" and name.endswith("kg"):
            has_mass = True
        columns[role] = target
    need(
        columns.get("amount") == total
        and {columns.get("quantity"), columns.get("unit_price")} == {left, right},
        "remap_required",
    )
    need(has_mass, "ask_unit")
    return total, columns["quantity"], columns["unit_price"]


def discover(pkg):
    entries, _, flags = _entries(pkg)
    formulas = _formulas(entries)
    rows = []
    for title, (total, q, p) in formulas.items():
        entry = entries[title]
        vals = {k: v for k, v in entry["values"].items() if _can_write(entry, k)}
        suggestions = {"quantity": q, "unit_price": p, "amount": total}
        visible = []
        for ref, n in entry["cells"].items():
            if ref not in vals:
                continue
            hints = _anchors(ref, vals)
            if ref not in (total, q, p):
                for key in ("customer", "date"):
                    if (
                        hints
                        and hints[0][1].lower() in LABELS[key]
                        and key not in suggestions
                    ):
                        suggestions[key] = ref
            if len(visible) < 160:
                t = n.findtext(N("f"))
                visible.append(
                    dict(
                        at=ref,
                        value=("=" + t if t else vals[ref])[:85],
                        formula=t is not None,
                        anchor=hints[0][1] if hints else "",
                    )
                )
        rows.append(
            dict(
                sheet=title,
                suggested=suggestions,
                locations=visible,
                more=len(entry["cells"]) > len(visible),
            )
        )
    return dict(
        sheets=rows, flags=flags, hidden=sum(v["hidden"] for v in entries.values())
    )


def profile(pkg, choice):
    need(type(choice) is dict and set(choice) == {"sheet", "cells"}, "remap_required")
    name, coords = choice["sheet"], choice["cells"]
    need(
        type(name) is str
        and type(coords) is dict
        and set(coords) == set(KEYS)
        and all(type(v) is str for v in coords.values())
        and len(set(coords.values())) == 5,
        "remap_required",
    )
    entries, formats, flags = _entries(pkg)
    formulas = _formulas(entries)
    need(name in formulas, "remap_required")
    total, q, p = formulas[name]
    need(
        coords["amount"] == total
        and coords["quantity"] == q and coords["unit_price"] == p,
        "remap_required",
    )
    entry = entries[name]
    cells = entry["cells"]
    visible = {k: v for k, v in entry["values"].items() if _can_write(entry, k)}
    anchors, seen = {}, {}
    for key, addr in coords.items():
        need(addr in cells and _can_write(entry, addr), "remap_required")
        n = cells[addr]
        typ = n.get("t", "n")
        kids = [local(x.tag) for x in n]
        need(len(kids) == len(set(kids)) and set(kids) <= {"is", "v", "f"})
        need(("f" in kids) == (key == "amount"))
        need(all(x.tag == N(local(x.tag)) for x in n))
        need(all((not len(x) and not x.attrib) for x in n if local(x.tag) != "is"))
        need(("is" in kids) == (typ == "inlineStr"))
        if typ == "inlineStr":
            need(
                kids == ["is"]
                and len(n[0]) == 1
                and n[0][0].tag == N("t")
                and not len(n[0][0])
            )
        need(not any(k not in {"r", "t", "s"} for k in n.attrib))
        need(
            not any(True for _ in n.iter(N("r")))
        )  # don't silently discard rich formatting
        if key in ("unit_price", "quantity", "amount"):
            need(typ == "n", "remap_required")
        elif key == "date":
            need(typ in ("s", "inlineStr", "d", "n", "str"))
        else:
            need(
                typ in ("s", "inlineStr", "str")
                or (typ == "n" and not entry["values"][addr]),
                "remap_required",
            )
        num, fmt = formats[int(n.get("s", "0"))]
        datefmt = 14 <= int(num) <= 22 or bool(
            re.search("y+.*[md]|d+.*[my]", fmt.lower())
        )
        if key == "date" and typ == "n":
            need(datefmt, "remap_required")
        if (
            key == "date"
            and typ in ("inlineStr", "s", "str", "d")
            and entry["values"][addr]
        ):
            need(
                re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry["values"][addr]),
                "remap_required",
            )
            date.fromisoformat(entry["values"][addr])
        if key in ("quantity", "unit_price", "amount"):
            need(
                not datefmt
                and "%" not in fmt
                and (
                    int(num) in (0, 1, 2, 3, 4)
                    or int(num) >= 164
                    and bool(re.fullmatch(r"(?:#,##)?0(?:[.][0#]{1,6})?", fmt))
                ),
                "remap_required",
            )
        raw = entry["values"][addr]
        need(len(raw) <= 260)
        if typ == "n" and raw:
            number = numeric(raw)
            if key == "date":
                need(number == int(number) and 61 <= number < 2958466)
                raw = (ISO_BASE + timedelta(days=int(number))).isoformat()
        seen[key] = raw[:10] if key == "date" else raw
        if key in ("quantity", "unit_price", "amount"):
            row, col = cell(addr)
            header = _address(row - 1, col)
            anchors[key] = [header, entry["values"][header]]
            continue
        hints = _anchors(addr, visible)
        anchors[key] = list(hints[0]) if hints else [addr, ""]
        if hints and any(hints[0][1].lower() in values for values in LABELS.values()):
            need(hints[0][1].lower() in LABELS[key], "remap_required")
    need(
        all(anchors[k][0] not in coords.values() or not anchors[k][1] for k in KEYS),
        "remap_required",
    )
    return dict(
        sheet=name,
        path=entry["path"],
        cells=coords,
        labels=anchors,
        old=seen,
        flags=flags,
        formula=cells[total].findtext(N("f")),
        capacity=1,
        dateType=cells[coords["date"]].get("t", "n"),
        hidden=sum(v["hidden"] for v in entries.values()),
    )


def _tags(tag, child):
    return tag.rsplit(b":", 1)[0] + b":" + child if b":" in tag else child


def replacement(raw, key, v, date_type):
    head, tag = open_tag(raw)
    op = head.removesuffix(b"/>") + b">" if head.endswith(b"/>") else head
    end = b"</" + tag + b">"

    def wrap(name, content):
        label = _tags(tag, name)
        return b"<" + label + b">" + content + b"</" + label + b">"

    v = escape(v).encode()
    if key == "date" and date_type == "n":
        v = str((date.fromisoformat(v.decode()) - ISO_BASE).days).encode()
    if key == "customer" or key == "date" and date_type in ("str", "inlineStr", "s"):
        op = (
            re.sub(rb"""\s+t\s*=\s*(?:"[^"]*"|'[^']*')""", b"", op)[:-1]
            + b' t="inlineStr">'
        )
        return op + wrap(b"is", wrap(b"t", v)) + end
    if key == "amount":
        content = raw[len(head) : -len(end)]
        # Keep the formula verbatim. Only the cache may change.
        content = re.sub(
            rb"<(?:[A-Za-z_]\w*:)?v(?:\s*/>|>[^<]*</(?:[A-Za-z_]\w*:)?v>)", b"", content
        )
        need(b"ROUND" in content.upper())
        return op + content + wrap(b"v", v) + end
    return op + wrap(b"v", v) + end


def render(pkg, profile, values):
    path = profile["path"]
    raw = pkg.parts[path]
    targets = {v: k for k, v in profile["cells"].items()}
    edits = {}
    for n, span in zip(pkg.xml[path].iter(N("c")), spans(raw, SHEET, "c"), strict=True):
        if (key := targets.get(n.attrib["r"])) is not None:
            if (
                key in ("quantity", "unit_price")
                and profile["old"][key]
                and numeric(profile["old"][key]) == numeric(values[key])
            ):
                continue
            if key in ("date", "customer") and profile["old"][key] == values[key]:
                continue
            edits[span] = replacement(
                raw[span[0] : span[1]], key, values[key], profile["dateType"]
            )
    return pkg.rebuild({path: patch(raw, edits)})
