"""Packaged CPU parser entry point. Launched only by office_documents.Sandbox.

No dependency or user path is imported into the Office process. The only
input in the mount namespace is a read-only copy at a fixed filename.
"""

import hashlib
import json
import math
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


class Review(Exception):
    pass


def check(condition, code):
    if not condition:
        raise Review(code)


def read_part(archive, name):
    data = archive.read(name)
    check(
        len(data) <= 12 << 20
        and b"\x00" not in data
        and not re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", data, re.I),
        "unsafe_xml",
    )
    return data


def _printer_settings(archive, name):
    """Accept the standard inert printer settings part of a slide deck only."""
    if not re.fullmatch(r"ppt/printerSettings/printerSettings[1-9]\d*\.bin", name):
        return False
    types = ET.fromstring(read_part(archive, "[Content_Types].xml"))
    mime = (
        "application/vnd.openxmlformats-officedocument.presentationml.printerSettings"
    )
    declared = [
        t.get("ContentType")
        for t in types
        if t.get("Extension") == "bin" or t.get("PartName") == "/" + name
    ]
    rels = ET.fromstring(read_part(archive, "ppt/_rels/presentation.xml.rels"))
    linked = [t.get("Type") for t in rels if t.get("Target") == name[4:]]
    return declared == [mime] and linked == [
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings"
    ]


def package(archive):
    seen = set()
    total = 0
    check(0 < len(archive.infolist()) <= 2000, "archive_limit")
    for info in archive.infolist():
        name = info.filename
        norm = name.casefold()
        check(
            norm not in seen
            and "\\" not in norm
            and not norm.startswith("/")
            and ".." not in norm.split("/")
            and ":" not in norm
            and not info.flag_bits & 1,
            "unsafe_member",
        )
        seen.add(norm)
        total += info.file_size
        check(
            total <= 128 << 20
            and info.file_size <= 32 << 20
            and info.file_size <= max(1 << 20, 200 * info.compress_size),
            "archive_limit",
        )
        check(
            not any(
                x in norm
                for x in (
                    "vba",
                    "macros",
                    "activex",
                    "externallinks/",
                    "embeddings/",
                    "scripts/",
                    "basic/",
                    "connections.xml",
                    "querytables/",
                    "oleobject",
                )
            )
            and not norm.endswith((".exe", ".dll", ".js", ".vbs"))
            and (not norm.endswith(".bin") or _printer_settings(archive, name)),
            "active_content",
        )
        if norm.endswith((".xml", ".rels")):
            xml = read_part(archive, name)
            check(
                not re.search(
                    rb"macroenabled|vbaProject|DDEAUTO|DDELINK|javascript:|script:event-listener|<script:module|script:language=",
                    xml,
                    re.I,
                ),
                "active_content",
            )
            if norm.endswith(".rels"):
                for rel in ET.fromstring(xml):
                    link = rel.get("Target", "")
                    check(
                        rel.get("TargetMode", "Internal") == "Internal"
                        and ":" not in link
                        and not link.startswith("//")
                        and "\\" not in link,
                        "external_link",
                    )
            if norm in ("content.xml", "styles.xml"):
                for node in ET.fromstring(xml).iter():
                    for attr, v in node.attrib.items():
                        if attr.endswith("}href"):
                            check(
                                not v.startswith(("/", "\\", "..")) and ":" not in v,
                                "external_link",
                            )
                        check(not attr.endswith("}formula"), "formula")
    check(archive.testzip() is None, "zip_crc")


S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def spreadsheet(archive, report):
    """Limit automatic comparison to the exact original A1:H2 schema."""
    flags = report["flags"]
    book = ET.fromstring(read_part(archive, "xl/workbook.xml"))
    sheets = book.findall(f"{S}sheets/{S}sheet")
    if len(sheets) != 1 or sheets[0].get("state", "visible") != "visible":
        flags.append("sheet_count_or_hidden")
    check(sheets, "missing_sheet")
    rels = ET.fromstring(read_part(archive, "xl/_rels/workbook.xml.rels"))
    key = sheets[0].get(
        "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    )
    candidates = [
        n.get("Target")
        for n in rels
        if key and n.get("Id") == key and n.get("Type", "").endswith("/worksheet")
    ]
    check(len(candidates) == 1 and candidates[0], "missing_sheet")
    target = posixpath.normpath(posixpath.join("xl", candidates[0])).lstrip("/")
    check(target.startswith("xl/worksheets/"), "missing_sheet")
    xml = ET.fromstring(read_part(archive, target))
    if xml.find(S + "mergeCells") is not None:
        flags.append("merged_cells")
    if any(node.get("hidden", "0") not in ("0", "false") for node in xml.iter()):
        flags.append("hidden_cells")
    strings = []
    if "xl/sharedStrings.xml" in archive.namelist():
        ss = ET.fromstring(read_part(archive, "xl/sharedStrings.xml"))
        strings = [
            "".join(e.text or "" for e in node.iter(S + "t"))
            for node in ss.findall(S + "si")
        ]
    styles = []
    if "xl/styles.xml" in archive.namelist():
        styles = [
            n.get("numFmtId", "0")
            for n in ET.fromstring(read_part(archive, "xl/styles.xml")).findall(
                f"{S}cellXfs/{S}xf"
            )
        ]
    cells = {}
    expected = {f"{c}{r}" for c in "ABCDEFGH" for r in (1, 2)}
    for row in xml.iter(S + "row"):
        for col in row.findall(S + "c"):
            addr = col.get("r", "")
            check(
                re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", addr) and addr not in cells,
                "ambiguous_coordinates",
            )
            if addr[1:] != row.get("r"):
                flags.append("row_coordinate")
            kind = col.get("t", "n")
            value = col.findtext(S + "v", "")
            if col.find(S + "f") is not None:
                kind = "formula"
                flags.append("formula")
            elif kind == "s":
                check(value.isdigit() and int(value) < len(strings), "missing_string")
                value = strings[int(value)]
            elif kind == "inlineStr":
                value = "".join(x.text or "" for x in col.iter(S + "t"))
            if addr in ("D2", "G2"):
                if kind != "n":
                    flags.append("expected_number")
                style = col.get("s", "0")
                if (
                    not style.isdigit()
                    or (styles and int(style) >= len(styles))
                    or (styles and styles[int(style)] != "0")
                    or (not styles and style != "0")
                ):
                    flags.append("formatted_number")
            elif kind not in ("s", "inlineStr"):
                flags.append("expected_text")
            if len(value) > 512 or not value.isprintable():
                raise Review("cell_limit")
            cells[addr] = {"type": kind, "raw": value}
            check(len(cells) <= 512, "cell_limit")
    report["cells"] = cells
    if set(cells) != expected:
        flags.append("layout")
    else:
        report["table"] = [
            [cells[c + str(r)]["raw"] for c in "ABCDEFGH"] for r in (1, 2)
        ]
    # Cached values are evidence, not a reason to execute any formula.
    return "formula" not in flags and len(sheets) == 1


def _run(args, *, text=False):
    p = subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if text else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=60,
    )
    if text:
        check(len(p.stdout) <= 1 << 20, "output_limit")
        return p.stdout.decode("utf-8")


def docling(source):
    from docling.document_converter import DocumentConverter
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.document import ConversionStatus

    kind = InputFormat(source.suffix[1:])
    doc = DocumentConverter(allowed_formats=[kind]).convert(source)
    check(doc.status == ConversionStatus.SUCCESS, "docling_incomplete")
    result = {"text": doc.document.export_to_text()[:12000]}
    if kind == InputFormat.XLSX and len(doc.document.tables) == 1:
        data = doc.document.tables[0].data
        result["cells"] = [
            [c.start_row_offset_idx, c.start_col_offset_idx, c.text]
            for c in data.table_cells[:512]
        ]
    Path("doc.json").write_text(json.dumps(result, ensure_ascii=False))


def ocr(sources):
    from paddleocr import PaddleOCR

    engine = PaddleOCR(
        device="cpu",
        cpu_threads=2,
        enable_mkldnn=False,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        text_detection_model_name="PP-OCRv5_mobile_det",
        text_recognition_model_name="PP-OCRv5_mobile_rec",
        text_detection_model_dir="/models/PP-OCRv5_mobile_det",
        text_recognition_model_dir="/models/PP-OCRv5_mobile_rec",
    )
    results = []
    for name in sources:
        r = engine.predict(name)[0]
        spans = []
        for text, score, box in zip(
            r["rec_texts"], r["rec_scores"], r["rec_boxes"], strict=True
        ):
            check(
                len(spans) < 160 and len(text) <= 512 and 0 <= score <= 1, "ocr_limit"
            )
            spans.append(
                {"text": text, "confidence": float(score), "box": [int(i) for i in box]}
            )
        results.append(spans)
    Path("ocr.json").write_text(
        json.dumps(results, ensure_ascii=False, allow_nan=False)
    )


def raster(pdf, index):
    name = "page" + str(index)
    _run(
        [
            "pdftoppm",
            "-scale-to",
            "1800",
            "-f",
            str(index),
            "-l",
            str(index),
            "-singlefile",
            "-png",
            str(pdf),
            name,
        ]
    )
    return name + ".png"


def _image_pages(pdf, info, page_text):
    """Estimate placed image area in points, not compressed bytes or raw pixels."""
    sizes = {
        int(n): float(w) * float(h)
        for n, w, h in re.findall(
            r"^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+) pts", info, re.M
        )
    }
    listing = _run(["pdfimages", "-list", str(pdf)], text=True).splitlines()
    check(len(listing) >= 2 and listing[0].split()[:3] == ["page", "num", "type"],
          "image_layout_unknown")
    areas = {}
    for line in listing[2:]:
        columns = line.split()
        check(len(columns) >= 14, "image_layout_unknown")
        if columns[2] in ("mask", "smask"):
            continue  # opacity masks are not additional placed images
        check(columns[2] in ("image", "stencil"), "image_layout_unknown")
        page = int(columns[0])
        check(1 <= page <= len(page_text) and sizes.get(page, 0) > 0,
              "image_layout_unknown")
        w, h = int(columns[3]), int(columns[4])
        x, y = float(columns[-4]), float(columns[-3])
        check(min(w, h, x, y) > 0 and all(map(math.isfinite, (x, y, sizes[page]))),
              "image_layout_unknown")
        area = (72 * w / x) * (72 * h / y)
        areas[page] = areas.get(page, 0) + area / sizes[page]
    # A digital page number, repeated heading or caption is not a text layer
    # for the scanned body. Include tiled scans and dominant background scans.
    return {
        n for n, ratio in areas.items()
        if ratio >= 0.75 or (ratio >= 0.20 and len("".join(page_text[n-1].split())) <= 160)
    }


def pages(pdf):
    info = _run(["pdfinfo", "-f", "1", "-l", "24", str(pdf)], text=True)
    count = int(re.search(r"^Pages:\s+(\d+)", info, re.M)[1])
    check(1 <= count <= 24, "page_limit")
    check(not re.search(r"^(?:Encrypted|JavaScript):\s+yes", info, re.M), "active_pdf")
    page_text = _run(
        ["pdftotext", "-layout", "-enc", "UTF-8", str(pdf), "-"], text=True
    ).split("\f")
    if page_text and not page_text[-1].strip():
        page_text.pop()
    check(
        len(page_text) == count and sum(len(t) for t in page_text) <= 60000,
        "page_text_limit",
    )
    images = _image_pages(pdf, info, page_text)
    results = []
    for i, text in enumerate(page_text, 1):
        page = dict(page=i, text=text.strip())
        if i in images and page["text"]:
            page["mixed_scan"] = True
        results.append(page)
    return results


def _read_scans(source, report):
    scans = [p for p in report["pages"] if not p["text"] or p.get("mixed_scan")]
    if not scans:
        return
    flags = report["flags"]
    if any(p.get("mixed_scan") for p in scans):
        flags.append("mixed_scan")
    check(len(scans) <= 4, "scan_limit")
    if not Path("/ocr/bin/python").exists():
        flags.append("no_ocr")
        return
    images = (
        [raster(source, p["page"]) for p in scans]
        if source.suffix == ".pdf" else [str(source)]
    )
    results = _aux("ocr", images)
    for page, spans in zip(scans, results, strict=True):
        recognized = "".join("".join(s["text"].split()) for s in spans)
        check(recognized and recognized not in "".join(page["text"].split()), "incomplete_scan")
        page["ocr"] = spans
    report["engines"].append("paddleocr")
    flags.append("ocr_only")


def _aux(name, inputs):
    _run(["/" + name + "/bin/python", "-IB", "/worker.py", name, *inputs])
    path = Path(name + ".json")
    check(path.stat().st_size <= 256 << 10, "output_limit")
    return json.loads(path.read_text())


def inspect(suffix, report):
    check(
        suffix
        in (".xlsx", ".docx", ".pptx", ".odt", ".ods", ".png", ".jpg", ".jpeg", ".pdf"),
        "unsupported_format",
    )
    source = Path("/original" + suffix)
    flags = report["flags"]
    engines = report["engines"]
    if suffix in (".png", ".jpeg", ".jpg"):
        report["pages"] = [dict(page=1, text="")]
    else:
        if suffix != ".pdf":
            with ZipFile(source) as z:
                package(z)
                if suffix == ".xlsx":
                    engines.append("ooxml")
                    if not spreadsheet(z, report):
                        return
            if Path("/doc/bin/python").exists():
                report["docling"] = _aux("doc", [str(source)])
                engines.append("docling")
            else:
                flags.append("no_docling")
            _run(
                [
                    "/usr/bin/libreoffice",
                    "-env:UserInstallation=file:///tmp/profile",
                    "--headless",
                    "--norestore",
                    "--nologo",
                    "--nodefault",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    "/tmp",
                    str(source),
                ]
            )
            engines.append("libreoffice")
            source = Path("/tmp/original.pdf")
            report["render_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
        check(source.open("rb").read(5) == b"%PDF-", "invalid_pdf")
        report["pages"] = pages(source)
        engines.append("poppler")
    _read_scans(source, report)


def main():
    if sys.argv[1] == "doc":
        docling(Path(sys.argv[2]))
        return
    if sys.argv[1] == "ocr":
        ocr(sys.argv[2:])
        return
    report = {"flags": [], "engines": []}
    try:
        inspect(sys.argv[1], report)
    except Review as exc:
        report["flags"].append(str(exc))
    except subprocess.TimeoutExpired:
        report["flags"].append("engine_timeout")
    except (subprocess.CalledProcessError, FileNotFoundError):
        report["flags"].append("engine_failure")
    except (
        BadZipFile,
        ET.ParseError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        RuntimeError,
        OverflowError,
    ):
        report["flags"].append("invalid_document")
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
