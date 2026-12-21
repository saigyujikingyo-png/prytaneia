"""Run isolated native document readers on locally generated public examples."""

import hashlib
from importlib import metadata
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile
import argparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from office_documents import Sandbox, HEADER, inspect_original
from office_files import sha
from qa_backend import require
from qa_pipeline_inputs import VALUES


def fixtures(root):
    """Run in the optional Docling environment only. No real input paths."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.pagebreak import Break
    from docx import Document
    from pptx import Presentation
    from PIL import Image, ImageDraw, ImageFont

    for example in (
        "order",
        "merged",
        "textnumber",
        "split",
        "hidden",
        "link",
        "formatted",
        "formula",
    ):
        book = Workbook()
        sheet = book.active
        sheet.append(HEADER)
        values = list(VALUES)
        values[3] = 42
        values[6] = 420
        sheet.append(values)
        for i in range(1, 9):
            sheet.column_dimensions[get_column_letter(i)].width = 12 if i == 6 else 9
            for j in (1, 2):
                sheet.cell(j, i).font = Font(name="Noto Sans CJK SC", size=9)
        if example == "merged":
            sheet.merge_cells("A2:B2")
        if example == "textnumber":
            sheet["D2"] = "42"
        if example == "split":
            sheet.row_breaks.append(Break(id=1))
        if example == "hidden":
            sheet.row_dimensions[2].hidden = True
        if example == "link":
            sheet["A2"].hyperlink = "https://example.invalid/closed"
        if example == "formatted":
            sheet["D2"].number_format = "0%"
        if example == "formula":
            sheet["D2"] = "=40+3"
        book.save(root / (example + ".xlsx"))
    with ZipFile(root / "formula.xlsx") as z, ZipFile(root / "stale.xlsx", "x") as out:
        for name in z.namelist():
            data = z.read(name)
            if name == "xl/worksheets/sheet1.xml":
                require(b"<f>40+3</f><v></v>" in data, "formula fixture format")
                data = data.replace(b"<v></v>", b"<v>42</v>")
            out.writestr(name, data)
    with ZipFile(root / "order.xlsx") as z, ZipFile(root / "macro.xlsx", "x") as out:
        for name in z.namelist():
            out.writestr(name, z.read(name))
        out.writestr("xl/vbaProject.bin", b"inert marker")
    with ZipFile(root / "limit.xlsx", "x") as z:
        z.writestr("xl/sharedStrings.xml", b"0" * (2 << 20), compress_type=8)
    doc = Document()
    doc.add_heading("报价 Order 001257 納期", level=1)
    doc.add_paragraph("SKU P-01   42 kg")
    doc.add_page_break()
    doc.add_paragraph("第2页  Delivery 2030-01-02")
    doc.save(root / "quote.docx")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "报价 Order 001257"
    deck.save(root / "brief.pptx")
    font = ImageFont.truetype(
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", size=56, index=2
    )
    image = Image.new("RGB", (1200, 460), "white")
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(
        ["订单 001257    Order", "数量  42 kg     納期", "2030-01-02"]
    ):
        draw.text((100, 50 + i * 115), line, fill="black", font=font)
    image.save(root / "scan.png")
    image.save(root / "scan.pdf", "PDF", resolution=160)
    image.save(root / "scan.jpg", quality=95)
    print(
        json.dumps(
            {
                k: metadata.version(k)
                for k in (
                    "docling-slim",
                    "docling-core",
                    "openpyxl",
                    "python-docx",
                    "python-pptx",
                    "pillow",
                )
            }
        )
    )


def create(root, doc):
    result = subprocess.check_output(
        [
            str(doc / "bin/python"),
            "-IB",
            str(Path(__file__).resolve()),
            "fixtures",
            str(root),
        ],
        cwd=root,
        timeout=40,
    )
    env = {
        "HOME": str(root),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "SAL_USE_VCLPLUGIN": "svp",
        "GSETTINGS_BACKEND": "memory",
        "SAL_DISABLE_OPENCL": "1",
        "CUDA_VISIBLE_DEVICES": "",
    }
    for fmt, source in (
        ("pdf", "quote.docx"),
        ("ods", "order.xlsx"),
        ("odt", "quote.docx"),
    ):
        subprocess.run(
            [
                "libreoffice",
                "-env:UserInstallation=" + (root / "profile").as_uri(),
                "--headless",
                "--nologo",
                "--norestore",
                "--convert-to",
                fmt,
                source,
            ],
            check=True,
            cwd=root,
            env=env,
            stdout=subprocess.DEVNULL,
            timeout=30,
        )
    return json.loads(result)


def run(root, doc, ocr, models):
    profile = Sandbox(doc=doc, ocr=ocr, models=models)
    versions = create(root, doc)
    versions.update(
        json.loads(
            subprocess.check_output(
                [
                    str(ocr / "bin/python"),
                    "-IB",
                    "-c",
                    "import json,importlib.metadata as m;print(json.dumps({k:m.version(k) for k in ('paddleocr','paddlepaddle','paddlex')}))",
                ]
            )
        )
    )
    versions["libreoffice"] = subprocess.check_output(
        ["libreoffice", "--version"], text=True
    ).strip()
    versions["poppler"] = subprocess.check_output(
        ["pdftotext", "-v"], stderr=subprocess.STDOUT, text=True
    ).splitlines()[0]
    versions["bubblewrap"] = subprocess.check_output(
        ["bwrap", "--version"], text=True
    ).strip()
    results = {}
    rows = {}
    for source in sorted(root.iterdir()):
        if not source.is_file() or source.suffix not in (
            ".xlsx",
            ".docx",
            ".pptx",
            ".pdf",
            ".ods",
            ".odt",
            ".png",
            ".jpg",
        ):
            continue
        data = source.read_bytes()
        before = time.monotonic_ns()
        r = inspect_original(profile, source.name, sha(data), len(data), [data])
        require(sha(source.read_bytes()) == r["original_sha256"], "original changed")
        pages = r.get("pages", [])
        ocr_text = [s["text"] for p in pages for s in p.get("ocr", [])]
        row = dict(
            engines=r.get("engines", []),
            flags=r["flags"],
            disposition=r["disposition"],
            pages=len(pages),
            original_sha256=r["original_sha256"],
            bytes=len(data),
            worker_ms=round((time.monotonic_ns() - before) / 1e6, 3),
        )
        if ocr_text:
            row["recognized"] = ocr_text
        if "cells" in r:
            row["quantity"] = r["cells"].get("D2")
        print(source.name, json.dumps(row, ensure_ascii=False), flush=True)
        results[source.name] = row
        rows[source.name] = r
    require(len(results) == 19, "incomplete format matrix")
    require(
        [k for k, r in rows.items() if r["disposition"] == "candidate"]
        == ["order.xlsx"],
        "unexpected usable row",
    )
    require(
        tuple(rows["order.xlsx"]["order"].values()) == VALUES, "wrong original fields"
    )
    require(
        rows["stale.xlsx"]["cells"]["D2"] == dict(type="formula", raw="42"),
        "cached example",
    )
    for name, flag in (
        ("merged", "merged_cells"),
        ("textnumber", "expected_number"),
        ("formatted", "formatted_number"),
        ("hidden", "hidden_cells"),
        ("split", "print_disagreement"),
        ("link", "external_link"),
        ("macro", "active_content"),
        ("limit", "archive_limit"),
        ("stale", "formula"),
    ):
        require(flag in results[name + ".xlsx"]["flags"], "missing guard " + name)
    for name in ("macro", "link", "stale", "limit"):
        require(
            "libreoffice" not in results[name + ".xlsx"]["engines"],
            "unsafe presentation",
        )
    for name in ("brief.pptx", "order.ods", "quote.docx", "quote.odt", "order.xlsx"):
        require(
            {"libreoffice", "docling", "poppler"} <= set(results[name]["engines"]),
            name + " engines",
        )
    for name in ("quote.pdf", "quote.docx"):
        a, b = rows[name]["pages"]
        require("001257" in a["text"] and "2030-01-02" in b["text"], "bad page link")
    for name in ("scan.pdf", "scan.png", "scan.jpg"):
        require(
            "paddleocr" in results[name]["engines"] and results[name].get("recognized"),
            name + " OCR",
        )
    return dict(
        versions=versions,
        synthetic=True,
        host="Linux CPU",
        network_in_worker=False,
        documents=results,
        authoritative_updates=0,
        source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "fixtures":
        fixtures(Path(sys.argv[2]))
    else:
        p = argparse.ArgumentParser(description=__doc__)
        for key in ("doc", "ocr", "models", "out"):
            p.add_argument("--" + key, required=True, type=Path)
        opts = p.parse_args()
        with tempfile.TemporaryDirectory() as d:
            data = run(
                Path(d).resolve(),
                opts.doc.resolve(),
                opts.ocr.resolve(),
                opts.models.resolve(),
            )
        with opts.out.open("x") as f:
            json.dump(data, f, ensure_ascii=False, sort_keys=True, indent=2)
            f.write("\n")
