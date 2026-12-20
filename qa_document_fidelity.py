"""Generated-only fidelity test. No path, document or formula supplied by a caller."""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from xml.etree import ElementTree
from zipfile import ZipFile

from central import Rejected
from office_authority import Offline, Office
import office_merge
from qa_backend import require

# Three versions print the same quantity. Only the third contains a formula.
TABLE = """<?xml version="1.0" encoding="UTF-8"?>
<office:document office:mimetype="application/vnd.oasis.opendocument.spreadsheet"
 xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" office:version="1.3"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
 xmlns:of="urn:oasis:names:tc:opendocument:xmlns:of:1.2">
 <office:automatic-styles>
  <style:style style:name="center" style:family="table-cell">
   <style:paragraph-properties fo:text-align="center"/>
  </style:style>
 </office:automatic-styles>
 <office:body><office:spreadsheet><table:table table:name="Order">
  <table:table-column table:number-columns-repeated="2"/>
  <table:table-row>
   <table:table-cell office:value-type="string"><text:p>单号</text:p></table:table-cell>
   <table:table-cell office:value-type="string"><text:p>001257</text:p></table:table-cell>
  </table:table-row>
  <table:table-row>
   <table:table-cell office:value-type="string"><text:p>数量</text:p></table:table-cell>
   <table:table-cell table:style-name="center" {attrs}><text:p>42</text:p></table:table-cell>
  </table:table-row>
 </table:table></office:spreadsheet></office:body>
</office:document>"""
CASES = {
    "text": 'office:value-type="string"',
    "numeric": 'office:value-type="float" office:value="42"',
    "formula": 'office:value-type="float" office:value="42" table:formula="of:=40+2"',
}
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def cells(book):
    """Inspect only the known generated test sheet and its two synthetic fields."""
    with ZipFile(book) as z:
        sheet = ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml"))
        strings = ElementTree.fromstring(z.read("xl/sharedStrings.xml"))

    def check(name):
        cell = sheet.find(f".//{NS}c[@r='{name}']")
        value = cell.findtext(NS + "v")
        if cell.get("t") == "s":
            value = "".join(strings[int(value)].itertext())
            kind = "text"
        elif cell.get("t", "n") == "n":
            kind = "numeric"
        else:
            raise ValueError("Unexpected fixture type")
        if cell.find(NS + "f") is not None:
            require(cell.findtext(NS + "f") == "40+2", "formula changed")
            kind = "formula"
        return kind, value

    require(check("B1") == ("text", "001257"), "leading zeros lost")
    return check("B2")


def verify_boundary(root):
    """Same displayed values must never qualify as a structured merge."""
    a = Office(root / "service", Offline(), workers=0)
    try:
        a.seed(["owner"], {"project": ["owner"]})
        doc = a.create("owner", "project", "fixture", "create")["doc"]

        def submit(name, parent):
            data = (root / (name + ".xlsx")).read_bytes()
            return a.draft("owner", doc, io.BytesIO(data), parent, name, name)["draft"]

        def publish(name, parent):
            draft = submit(name, parent)
            a.review("owner", doc, draft, name)
            return a.publish("owner", doc, draft, parent, name)["version"]

        base = publish("numeric", None)
        draft = submit("text", base)
        current = publish("formula", base)
        checkpoint = a.checkpoint()
        try:
            office_merge.preview(a, "owner", doc, draft)
        except Rejected as exc:
            require(
                exc.status == 409 and "structured record" in str(exc), "wrong refusal"
            )
        else:
            raise RuntimeError("Spreadsheet qualified for automatic comparison")
        require(
            a.checkpoint() == checkpoint and a.version("owner", doc)["id"] == current,
            "head changed",
        )
        return "rejected_without_changes"
    finally:
        a.stop()


def run(root):
    # Use a fresh headless LibreOffice instance. Its user profile must never
    # resolve to the operator's live instance. This is not a hostile-file sandbox.
    env = {
        "HOME": str(root),
        "PATH": os.environ["PATH"],
        "LANG": "C.UTF-8",
        "TMPDIR": str(root),
        "TEMP": str(root),
        "TMP": str(root),
        "SAL_USE_VCLPLUGIN": "svp",
        "SAL_DISABLE_OPENCL": "1",
        "CUDA_VISIBLE_DEVICES": "",
    }

    def execute(args):
        return subprocess.run(
            args, cwd=root, env=env, capture_output=True, timeout=45, check=True
        )

    calc = [
        "libreoffice",
        "-env:UserInstallation=" + (root / "profile").as_uri(),
        "--headless",
        "--norestore",
        "--nologo",
        "--nodefault",
    ]
    version = execute([*calc, "--version"]).stdout.decode().strip()
    poppler = execute(["pdftotext", "-v"]).stderr.decode().splitlines()[0]
    for name, attrs in CASES.items():
        (root / (name + ".fods")).write_text(
            TABLE.format(attrs=attrs), encoding="utf-8"
        )
    for source, target in (("fods", "xlsx"), ("xlsx", "pdf")):
        execute(
            [
                *calc,
                "--convert-to",
                target,
                "--outdir",
                str(root),
                *(n + "." + source for n in CASES),
            ]
        )
    results = {}
    for name in CASES:
        kind, value = cells(root / (name + ".xlsx"))
        require(kind == name and value == "42", "unexpected original cell")
        pdf = execute(["pdftotext", "-enc", "UTF-8", name + ".pdf", "-"]).stdout
        words = pdf.decode().split()
        require(
            all(words.count(s) == 1 for s in ("单号", "数量", "001257", "42")),
            "text extraction lost fields",
        )
        image = execute(
            ["pdftoppm", "-gray", "-singlefile", "-r", "96", name + ".pdf"]
        ).stdout
        require(image.startswith(b"P5\n") and len(image) > 100000, "no page")
        results[name] = dict(
            xlsx_kind=kind,
            value=value,
            pdf_text_sha256=hashlib.sha256(pdf).hexdigest(),
            page_gray96_sha256=hashlib.sha256(image).hexdigest(),
        )
    hashes = {x["pdf_text_sha256"] for x in results.values()}
    require(len(hashes) == 1, "PDF text streams differ on this host")
    return dict(
        office_git=verify_boundary(root),
        scope="three generated spreadsheets only",
        libreoffice=version,
        poppler=poppler,
        rows=results,
        distinct_extractions=len(hashes),
        distinct_first_pages=len({x["page_gray96_sha256"] for x in results.values()}),
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        print(json.dumps(run(Path(root).resolve()), indent=2, sort_keys=True))
