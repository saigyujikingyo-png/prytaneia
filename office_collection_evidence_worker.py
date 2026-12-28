"""Static OOXML evidence only, executed inside office_documents._sandbox.

The shared worker validates the package, links, compression and XML parts.
Never open a spreadsheet application, follow links or evaluate any expression.
"""

import importlib.util
import json
from pathlib import Path
import posixpath
import re
import sys
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SLIDE = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
DRAW = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def extract(archive, suffix, worker):
    worker.package(archive)
    check = worker.check
    locations, formulas, sheets, rows, flags = {}, {}, {}, [], set()
    length = 0

    def xml(part):
        return ET.fromstring(worker.read_part(archive, part))

    def put(key, text):
        nonlocal length
        length += len(text)
        check(
            len(text) <= 4096 and length <= 60000 and len(locations) < 2000,
            "cell_limit",
        )
        check(key not in locations, "ambiguous_coordinates")
        locations[key] = text
        return key

    def parts(root, selector, kind, folder):
        # Use the actual relationship order, never guess a sheet from its filename.
        foldername, filename = root.split("/")
        rels = xml(foldername + "/_rels/" + filename + ".rels")
        nodes = xml(root).findall(selector)
        check(1 <= len(nodes) <= 32, "part_limit")
        seen = set()
        for i, node in enumerate(nodes, 1):
            key = node.get(REL)
            links = [r for r in rels if key and r.get("Id") == key]
            check(
                len(links) == 1 and links[0].get("Type", "").endswith("/" + kind),
                "wrong_part",
            )
            part = posixpath.normpath(
                posixpath.join(foldername, links[0].get("Target", ""))
            ).lstrip("/")
            check(
                part.startswith(foldername + "/" + folder + "/") and part not in seen,
                "wrong_part",
            )
            seen.add(part)
            yield i, node, xml(part)

    def text(node, ns):
        return "".join(t.text or "" for t in node.iter(ns + "t"))

    if suffix == ".xlsx":
        s = worker.S
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = [
                text(it, s) for it in xml("xl/sharedStrings.xml").findall(s + "si")
            ]
        for n, sheet, data in parts(
            "xl/workbook.xml", s + "sheets/" + s + "sheet", "worksheet", "worksheets"
        ):
            name = sheet.get("name", "")
            check(
                0 < len(name) <= 31
                and name.isprintable()
                and name.casefold() not in {t.casefold() for t in sheets.values()},
                "sheet_name",
            )
            prefix = f"S{n}"
            sheets[prefix] = name
            check(
                data.tag == s + "worksheet" and len(data.findall(s + "sheetData")) == 1,
                "wrong_part",
            )
            if sheet.get("state", "visible") != "visible" or any(
                it.get("hidden", "0") not in ("0", "false") for it in data.iter()
            ):
                flags.add("hidden_cells")
            if data.find(s + "mergeCells") is not None:
                flags.add("merged_cells")
            for row in data.find(s + "sheetData").findall(s + "row"):
                cells = {}
                for cell in row.findall(s + "c"):
                    addr = cell.get("r", "")
                    m = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", addr)
                    check(
                        m and m[2] == row.get("r") and int(m[2]) <= 1048576,
                        "ambiguous_coordinates",
                    )
                    col = m[1]
                    check(len(col) < 3 or col <= "XFD", "ambiguous_coordinates")
                    token = prefix + "!" + addr
                    kind, value = cell.get("t", "n"), cell.findtext(s + "v", "")
                    f = cell.find(s + "f")
                    if f is not None:
                        # Empty text can be a shared formula reference. Never fill it in.
                        check(len(value) <= 512 and len(formulas) < 256, "cell_limit")
                        formulas[token] = {"expression": f.text or "", "cached": value}
                        value = "=" + (f.text or "")
                        flags.add("formula")
                    elif kind == "s":
                        check(
                            value.isascii()
                            and value.isdigit()
                            and int(value) < len(shared),
                            "missing_string",
                        )
                        value = shared[int(value)]
                    elif kind == "inlineStr":
                        value = text(cell, s)
                    elif kind not in ("n", "str", "d"):
                        flags.add("visual_review")
                    if kind == "n" and cell.get("s", "0") != "0":
                        flags.add("formatted_number")
                    cells[col] = put(token, value)
                if cells:
                    rows.append([prefix, cells])
    elif suffix == ".docx":
        body = xml("word/document.xml").find(WORD + "body")
        check(body is not None, "wrong_part")
        check(
            not any(
                t.tag in {WORD + key for key in ("instrText", "fldSimple", "altChunk")}
                for t in body.iter()
            ),
            "active_content",
        )
        for i, para in enumerate(body.findall(WORD + "p"), 1):
            put(f"D{i}", text(para, WORD))
        for i, table in enumerate(body.findall(WORD + "tbl"), 1):
            for r, row in enumerate(table.findall(WORD + "tr"), 1):
                cells = {
                    str(c): put(f"T{i}R{r}C{c}", text(cell, WORD))
                    for c, cell in enumerate(row.findall(WORD + "tc"), 1)
                }
                if cells:
                    rows.append([f"T{i}", cells])
        flags.add("visual_review")
    else:
        check(suffix == ".pptx", "unsupported_format")
        for n, _, slide in parts(
            "ppt/presentation.xml",
            SLIDE + "sldIdLst/" + SLIDE + "sldId",
            "slide",
            "slides",
        ):
            for p, para in enumerate(slide.iter(DRAW + "p"), 1):
                put(f"S{n}P{p}", text(para, DRAW))
        flags.add("visual_review")
    return dict(
        locations=locations,
        rows=rows,
        sheets=sheets,
        formulas=formulas,
        flags=sorted(flags),
    )


def main():
    spec = importlib.util.spec_from_file_location("worker", "/worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    suffix = sys.argv[1]
    try:
        with ZipFile(Path("/original" + suffix)) as source:
            return extract(source, suffix, worker)
    except worker.Review as exc:
        return {"flags": [str(exc)]}
    except (
        BadZipFile,
        ET.ParseError,
        ValueError,
        KeyError,
        RuntimeError,
        OverflowError,
        OSError,
    ):
        return {"flags": ["invalid_document"]}


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, separators=(",", ":")))
