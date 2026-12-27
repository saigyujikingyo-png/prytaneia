"""Independent read-back. No write adapter, no model, no cached Office session."""

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
from xml.etree import ElementTree as ET

from office_form_parts import Review, inspect, node, WORD


def require(flag):
    if not flag:
        raise Review("block_output")


def mask_worksheet(root, fields):
    # Only the type, v and inline text of the approved cells may differ.
    copied = {}
    for row in root.find(node("sheetData")):
        for cell in row:
            at = cell.get("r")
            if at not in fields:
                continue
            require(at not in copied and cell.tag == node("c"))
            key = fields[at]
            typ = cell.get("t", "n")
            pieces = list(cell)
            if key in ("customer", "date"):
                cell.attrib.pop("t", None)
            require(all(n.tag in (node("f"), node("v"), node("is")) for n in pieces))
            require(len({x.tag for x in pieces}) == len(pieces))
            for item in pieces:
                if item.tag == node("f"):
                    require(key == "amount")
                else:
                    cell.remove(item)
            copied[at] = (typ, pieces)
    require(set(copied) == set(fields))
    return copied


def _grid(before, after, meta, values):
    path = meta["path"]
    original = before.xml[path]
    reopened = after.xml[path]
    fields = {v: k for k, v in meta["cells"].items()}
    mask_worksheet(original, fields)
    actual = mask_worksheet(reopened, fields)
    require(ET.tostring(original) == ET.tostring(reopened))
    numbers = {}
    for at, (kind, pieces) in actual.items():
        key = fields[at]
        needed = values[key]
        if key == "amount":
            require(
                len(pieces) == 2
                and pieces[0].tag == node("f")
                and pieces[0].text == meta["formula"]
            )
        else:
            require(len(pieces) == 1)
        content = pieces[-1]
        require(not content.attrib)
        if kind == "inlineStr":
            require(key in {"customer", "date"} and content.tag == node("is"))
            require(
                len(content) == 1
                and content[0].tag == node("t")
                and not len(content[0])
            )
            require(content[0].text == needed)
        else:
            require(content.tag == node("v") and not len(content))
            s = content.text
            if kind == "s":
                require(key in ("customer", "date") and s.isdecimal())
                table = after.xml["xl/sharedStrings.xml"]
                require(
                    "".join(x.text or "" for x in table[int(s)].iter(node("t")))
                    == needed
                )
            elif kind in ("str", "d"):
                require(key in ("customer", "date") and s == needed)
            else:
                require(kind == "n" and key != "customer")
                number = Decimal(s)
                if key == "date":
                    require(
                        number == (date.fromisoformat(needed) - date(1899, 12, 30)).days
                    )
                else:
                    require(number == Decimal(needed))
                    numbers[key] = number
    recomputed = (numbers["quantity"] * numbers["unit_price"]).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    require(
        recomputed == numbers["amount"]
        and format(recomputed, ".2f") == values["amount"]
    )
    return {path}


def _word(before, after, meta, values):
    touched = {slot["path"] for slot in meta["slots"].values()}
    for path in touched:
        original, copy = before.xml[path], after.xml[path]
        old = list(original.iter(node("t", WORD)))
        current = list(copy.iter(node("t", WORD)))
        require(len(old) == len(current))
        for key, slot in meta["slots"].items():
            if path != slot["path"]:
                continue
            indices = slot["indices"]
            require("".join(current[i].text or "" for i in indices) == values[key])
            for i in indices:
                xml_space = "{http://www.w3.org/XML/1998/namespace}space"
                frag = current[i].text or ""
                if xml_space not in old[i].attrib and frag != frag.strip():
                    require(current[i].attrib.pop(xml_space, None) == "preserve")
                current[i].text = old[i].text
        require(ET.tostring(original) == ET.tostring(copy))
    return touched


def verify(original, draft, profile, values):
    try:
        before, after = inspect(original), inspect(draft)
        require(sha256(original).hexdigest() == profile["digest"])
        require(
            before.kind == after.kind == profile["kind"]
            and before.parts.keys() == after.parts.keys()
        )
        changed = (_word if before.kind == "docx" else _grid)(
            before, after, profile["meta"], values
        )
        for name in before.parts.keys() - changed:
            require(before.parts[name] == after.parts[name])
        return dict(
            digest=sha256(draft).hexdigest(),
            bytes=len(draft),
            checkedParts=len(after.parts),
            layout="fixed_parts_equal",
            formula="verified" if after.kind == "xlsx" else "literal",
        )
    except (
        Review,
        ValueError,
        IndexError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        InvalidOperation,
    ) as exc:
        raise Review("block_output") from exc
