"""No network or company sources. Run separately on a Linux document host.

The existing document worker and field checker use separate sandboxes.
All files below are generated in memory. The checker receives extracted
observations only. Even a successful citation remains subject to review.
"""

import hashlib
import json
from pathlib import Path
import subprocess
from unittest import TestCase
from xml.sax.saxutils import escape

from office_context import model_view, resolve, window
import qa_collection_evidence as samples
import qa_read_bytes as parser


def workbook(*, flip=False, conflict=False, different=False, ambiguous=False):
    sheet = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rows = [
        ["名称", "型号", "粒度", "包装规格", "批号", "水分限值", "水分实测"],
        ["样品", "A", "30目", "20 kg/桶", "00163", "≤1.0%", "0.7%"],
        ["样品", "B", "100目", "10 kg/桶", "163", "≤1.0%", "0.5%"],
    ]
    if ambiguous:
        # Multiple recognized authority headers have different values per row.
        rows[0][3] = "包装"
    if different:
        del rows[1]
    if conflict:
        rows.append(["样品", "A", "30目", "20 kg/桶", "00163", "≤1.0%", "0.8%"])
    xml = []
    for n, row in enumerate(rows, 1):
        if flip:
            row[4], row[6] = row[6], row[4]
        cells = "".join(
            f'<c r="{column}{n}" t="inlineStr"><is><t>{escape(text)}</t></is></c>'
            for column, text in zip("ABCDEFG", row, strict=True)
        )
        xml.append(f'<row r="{n}">{cells}</row>')
    return samples.package(
        {
            "xl/workbook.xml": (
                f'<workbook xmlns="{sheet}" xmlns:r="{rel}"><sheets>'
                '<sheet name="Sample" sheetId="1" r:id="r1"/></sheets></workbook>'
            ),
            "xl/_rels/workbook.xml.rels": (
                '<Relationships xmlns="http://schemas.openxmlformats.org/'
                'package/2006/relationships">'
                f'<Relationship Id="r1" Type="{rel}/worksheet" '
                'Target="worksheets/sheet7.xml"/></Relationships>'
            ),
            "xl/worksheets/sheet7.xml": (
                f'<worksheet xmlns="{sheet}"><sheetData>'
                + "".join(xml)
                + "</sheetData></worksheet>"
            ),
        }
    )


def collect(name, blob):
    """Only complete, short, plain locations from a single known fixture."""
    report = parser.TestReading().inspect(name, blob)
    digest = hashlib.sha256(blob).hexdigest()
    index = {}
    cells = {}
    cursor = 0
    for page in range(1, 9):
        packet = window(report, start=cursor)
        visible = model_view(packet)
        if (
            packet["digest"] != digest
            or visible["authoritative"]
            or visible["status"] != "uncertain"
            or not visible["untrusted"]
            or set(visible["flags"])
            - {"uncertain", "incomplete_scope", "visual_review"}
        ):
            raise ValueError("source requires review")
        for raw, shown in zip(packet["untrusted"], visible["untrusted"], strict=True):
            at = shown["at"]
            if (
                shown["kind"] not in ("text", "cell")
                or raw["more"]
                or raw["offset"]
                or shown["text"] != raw["text"]
                or at in cells
            ):
                raise ValueError("partial or ambiguous observation")
            cells[at] = shown["text"]
            index[at] = packet, visible, shown["ref"]
        if packet["next"] is None:
            return cells, index, page
        if packet["next"] <= cursor:
            raise ValueError("no progress")
        cursor = packet["next"]
    raise ValueError("incomplete read")


class FileToCitation(TestCase):
    def project(self, name, blob, question, *, pages=1):
        cells, index, count = collect(name, blob)
        self.assertEqual(count, pages)
        request = dict(id="synthetic", question=question, cells=cells)
        process = subprocess.run(
            ["bash", str(Path(__file__).with_name("run.sh")), "--stdin"],
            input=json.dumps(request).encode() + b"\n",
            stdout=subprocess.PIPE,
            timeout=20,
            check=True,
        )
        result = json.loads(process.stdout)
        self.assertEqual(result["id"], request["id"])
        self.assertEqual(result["effects"], [])
        self.assertEqual(result["refs"], sorted(set(result["refs"])))
        for at in result["refs"]:
            packet, visible, ref = index[at]
            (quote,) = resolve(packet, visible, {"refs": [ref]})
            self.assertEqual(quote["at"], at)
            self.assertEqual(quote["text"], cells[at])
            self.assertEqual(quote["digest"], hashlib.sha256(blob).hexdigest())
            self.assertTrue(quote["review"])
        return result["state"], result["value"], result["refs"]

    def test_exact_lot_column_and_units(self):
        q = "批号 00163 的水分实测值是多少？"
        for flip, refs in [
            (False, ["S1!E2", "S1!G1", "S1!G2"]),
            (True, ["S1!E1", "S1!E2", "S1!G2"]),
        ]:
            with self.subTest(flip=flip):
                self.assertEqual(
                    self.project("coa.xlsx", workbook(flip=flip), q),
                    ("quoted", "0.7%", refs),
                )
        self.assertEqual(
            self.project("coa.xlsx", workbook(different=True), q), ("missing", None, [])
        )
        self.assertEqual(
            self.project("coa.xlsx", workbook(conflict=True), q, pages=2),
            ("review", None, ["S1!E2", "S1!E4", "S1!G1", "S1!G2", "S1!G4"]),
        )
        content = "水分实测,批号,水分限值\n0.65%,00163,≤1.0%\n0.55%,163,≤1.0%\n"
        self.assertEqual(
            self.project("coa.csv", content.encode(), q),
            ("quoted", "0.65%", ["R1C1", "R2C1", "R2C2"]),
        )

    def test_dispatch_estimate_and_receipt(self):
        first = ("Sample notice", "Dispatched 2031-05-08")
        second = samples.pdf(*first, "Expected arrival 2031-05-11")
        q = "预计到厂日期是什么？"
        self.assertEqual(
            self.project("notice.pdf", samples.pdf(*first), q), ("missing", None, [])
        )
        self.assertEqual(
            self.project("notice.pdf", second, q), ("quoted", "2031-05-11", ["P3"])
        )
        self.assertEqual(
            self.project("notice.pdf", second, "是否有实收日期？"),
            ("missing", None, []),
        )
        self.assertEqual(
            self.project("notice.md", "预计到厂 2031-05-08，待确认。".encode(), q),
            ("review", None, ["L1"]),
        )

    def test_never_quote_incomplete_input(self):
        for name, blob in [
            ("formula.xlsx", samples.book()),
            ("authority.xlsx", workbook(ambiguous=True)),
            ("incomplete.pdf", samples.pdf("")),
            ("long.txt", b"A" * 722),
            ("clipped.md", b"".join(b"F" * 100 + b"\n" for _ in range(17))),
            ("overflow.txt", b"row\n" * 215),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                collect(name, blob)
