"""Evidence and workload boundaries independent of the optional native tools."""

from copy import deepcopy
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from zipfile import ZipFile

from central import Rejected
from office_documents import HEADER, Sandbox, _models, _sandbox, inspect_original
from office_document_worker import package, Review
from office_files import sha
from qa_pipeline_inputs import VALUES, CSV


def valid():
    table = [list(HEADER), list(VALUES)]
    grid = [[i, j, v] for i, row in enumerate(table) for j, v in enumerate(row)]
    return dict(
        flags=[],
        engines=["ooxml", "docling", "libreoffice", "poppler"],
        cells={
            "ABCDEFGH"[j] + str(i + 1): {
                "type": "n" if i and j in (3, 6) else "s",
                "raw": v,
            }
            for i, j, v in grid
        },
        render_sha256="a" * 64,
        table=table,
        docling=dict(cells=grid),
        pages=[dict(page=1, text="\n".join(" ".join(row) for row in table))],
    )


class Evidence(unittest.TestCase):
    def inspect(self, raw):
        # Simulate a damaged parser result, never an actual file-format verdict.
        port = SimpleNamespace(inspect=lambda _: deepcopy(raw))
        return inspect_original(port, "row.xlsx", sha(CSV), len(CSV), [CSV])

    def test_evidence_not_self_attestation(self):
        record = valid()
        self.assertEqual(self.inspect(record)["disposition"], "candidate")
        for missing in (
            "pages",
            "engines",
            "table",
            "cells",
            "render_sha256",
            "docling",
        ):
            row = deepcopy(record)
            row.pop(missing)
            row["corroborated"] = True
            with self.subTest(missing=missing):
                self.assertIsNone(self.inspect(row)["order"])
        for flag in (
            "engine_timeout",
            "merged_cells",
            "formula",
            "hidden_cells",
            "unsafe_member",
        ):
            self.assertIsNone(self.inspect(record | {"flags": [flag]})["order"])

    def test_independent_coordinate_text_and_type(self):
        for mutate in (
            lambda r: r["cells"]["G2"].update(type="formula"),
            lambda r: r["cells"]["A2"].update(raw="1257"),
            lambda r: r["cells"].update(X99=dict(raw="0", type="n")),
            lambda r: r["docling"]["cells"][0].__setitem__(0, False),
            lambda r: r["docling"]["cells"][0].pop(),
            lambda r: r["docling"]["cells"][1].__setitem__(2, "sku"),
            lambda r: r["pages"][0].update(page=2),
            lambda r: r["pages"][0].update(
                text=r["pages"][0]["text"].replace("kg", "g")
            ),
            lambda r: r["pages"].append(dict(page=2, text="")),
            lambda r: r["engines"].pop(),
            lambda r: r.update(render_sha256="x" * 64),
        ):
            row = valid()
            mutate(row)
            self.assertIsNone(self.inspect(row)["order"])

    def test_changed_input_and_bad_envelope(self):
        def mutate(p):
            p.write_bytes(b"outside")
            return valid()

        self.assertRaises(
            Rejected,
            inspect_original,
            SimpleNamespace(inspect=mutate),
            "x.xlsx",
            sha(CSV),
            len(CSV),
            [CSV],
        )
        for raw in (None, [], {}, {"flags": [1]}):
            self.assertRaises(Rejected, self.inspect, raw)

    def test_model_pins_and_mounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / "PP-OCRv5_mobile_det"
            d.mkdir()
            (d / "inference.json").write_bytes(b"unverified")
            self.assertRaises(Rejected, list, _models(root))
            args = _sandbox(root / "sample.docx", None, None, None)
            for flag in (
                "--clearenv",
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
            ):
                self.assertIn(flag, args)
            self.assertNotIn("--bind", args)
            self.assertNotIn("/home", args)
            self.assertNotIn("/etc", args)
            self.assertNotIn("--share-net", args)
            self.assertEqual(Sandbox().timeout, 120)

    def test_only_matching_printer_settings_and_relationship(self):
        mime = "application/vnd.openxmlformats-officedocument.presentationml.printerSettings"
        rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings"
        name = "printerSettings/printerSettings1.bin"

        def examine(kind=mime, link=rel, path=name, extra=None):
            data = BytesIO()
            with ZipFile(data, "w") as z:
                z.writestr("ppt/" + path, b"inert")
                z.writestr(
                    "[Content_Types].xml",
                    f'<Types><Default Extension="bin" ContentType="{kind}"/></Types>',
                )
                z.writestr(
                    "ppt/_rels/presentation.xml.rels",
                    f'<Relationships><Relationship Type="{link}" Target="{path}"/></Relationships>',
                )
                if extra:
                    z.writestr(*extra)
            with ZipFile(data) as z:
                package(z)

        examine()
        for change in (
            dict(kind="other"),
            dict(link="other"),
            dict(path="other.bin"),
            dict(extra=("ppt/other.bin", b"inert")),
            dict(extra=("ppt/sample.xml", b"<!DOCTYPE t><t/>")),
            dict(extra=("ppt/SAMPLE.xml", b"<script:module/>")),
            dict(
                extra=(
                    "ppt/_rels/r.rels",
                    b'<Relationships><R TargetMode="External" Target="example.invalid"/></Relationships>',
                )
            ),
        ):
            with self.subTest(change=change):
                self.assertRaises(Review, examine, **change)


if __name__ == "__main__":
    unittest.main()
