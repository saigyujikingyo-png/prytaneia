"""Offline, generated-only exercise for the trusted local inference adapter.

Call exercise(local_infer) from the operator's locked model harness. The native
PDF smoke test can also run alone with python3 -B -m unittest qa_document_planner.
No file parameters, network, model loader, business authority or delivery path.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from office_collection_context import investigate_pair
from office_collection_evidence import inspect
from office_document_worker import pages
from office_files import sha
from qa_collection_evidence import spec


def originals():
    left = spec(**{"shelf life": None, "保质期限": "18个月", "储存条件": "阴凉干燥处"})
    right = spec(language="en", storage="Store in a cool, dry place.",
                 **{"shelf life": "12 months", "translation of": "r1"})
    return [("one.txt", left), ("two.txt", right)]


def exercise(local_infer):
    from test_collection_review import Review

    case = Review()
    try:
        case.setUp()
        case.receive(originals())
        case.freeze()
        case.clean(0)
        case.clean(1)
        refs = [(n, item["last"]) for n, item in enumerate(case.page()["entries"])]
        return [
            investigate_pair(
                case.app, "qa", case.cut, *refs, question, local_infer,
                as_of="2027-03-09",
            )
            for question in ("两份文件所列的保质期限相同吗？", "两种语言写的储存条件有实质差别吗？")
        ]
    finally:
        case.doCleanups()


def mixed_pdf(width=268, height=245):
    """A real raster XObject with a separate selectable page number."""
    data = "A5" * 64 + ">"
    stream = (f"q {width} 0 0 {height} 12 40 cm /Image1 Do Q\n"
              "BT /F1 12 Tf 147 12 Td (7) Tj ET\n")
    parts = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources "
        "<< /Font << /F1 3 0 R >> /XObject << /Image1 6 0 R >> >> /Contents 5 0 R >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}endstream",
        "<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 8 "
        f"/ColorSpace /DeviceGray /Length {len(data)} /Filter /ASCIIHexDecode >>"
        f"\nstream\n{data}\nendstream",
    ]
    body = "%PDF-1.4\n"
    offsets = []
    for n, part in enumerate(parts, 1):
        offsets.append(len(body))
        body += f"{n} 0 obj\n{part}\nendobj\n"
    xref = len(body)
    body += f"xref\n0 {len(parts)+1}\n0000000000 65535 f \n"
    body += "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    return (body + f"trailer\n<< /Size {len(parts)+1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()


class Native(TestCase):
    def test_real_poppler_and_isolated_worker(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "generated.pdf"
            path.write_bytes(mixed_pdf())
            self.assertEqual(pages(path), [dict(page=1, text="7", mixed_scan=True)])
            path.write_bytes(mixed_pdf(12, 8))
            self.assertEqual(pages(path), [dict(page=1, text="7")])
        raw = mixed_pdf()
        result = inspect(None, "synthetic-project", "scan.pdf", sha(raw), len(raw), [raw])
        self.assertTrue(result["quarantined"])
        self.assertEqual(result["flags"], ["mixed_scan", "no_ocr"])
        self.assertEqual(result["locations"], {})
