"""Linux acceptance for generated inputs. Uses real, network-isolated document workers."""

import io
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from office_context import model_view, resolve, window
from office_collection_evidence import inspect
from office_storage import Objects
import qa_collection_evidence as fixtures


class TestReading(TestCase):
    def inspect(self, name, data):
        with (
            TemporaryDirectory() as t,
            patch("socket.socket", side_effect=AssertionError("network")),
        ):
            store = Objects(Path(t))
            digest, size = store.install(io.BytesIO(data))
            with store.verified(digest, size) as blocks:
                return inspect(
                    SimpleNamespace(collection_store=lambda _: store),
                    "lib-prk",
                    name,
                    digest,
                    size,
                    blocks,
                )

    def test_real_parsers(self):
        for name, data, loc in [
            ("sheet.xlsx", fixtures.book(), "S1!A2"),
            ("sheet.csv", b"A,B\n0012,kg", "R2C1"),
            ("table.tsv", b"A\tB\n0012\tkg", "R2C1"),
            ("memo.txt", b"Read me", "L1"),
            ("memo.md", b"# Title", "L1"),
            ("memo.docx", fixtures.document(), "T1R1C2"),
            ("slide.pptx", fixtures.deck(), "S1P1"),
            ("printed.pdf", fixtures.pdf("Title: test", "Shelf life: 30 months"), "P2"),
        ]:
            with self.subTest(name=name):
                doc = self.inspect(name, data)
                packet = window(doc)
                self.assertIn(loc, [s["at"] for s in packet["untrusted"]])
                self.assertFalse(packet["authoritative"])
                view = model_view(packet)
                self.assertNotIn(doc["digest"], json.dumps(view))
                self.assertNotIn(name, json.dumps(view))

    def test_read_sheet(self):
        doc = self.inspect("table.xlsx", fixtures.book())
        packet = window(doc, find="0012")
        blocks = packet["untrusted"]
        self.assertEqual([x["at"] for x in blocks], ["S1!A1", "S1!B1", "S1!A2", "S1!B2"])
        self.assertEqual([x["text"] for x in blocks], ["产品编号", "保质期", "0012", ""])
        self.assertEqual(blocks[-1]["kind"], "formula")
        view = model_view(packet)
        for pick in ([True], [0], [-1], [99], [3, 3], [4], ["2"]):
            with self.assertRaises(ValueError):
                resolve(packet, view, dict(refs=pick))
        self.assertEqual(resolve(packet, view, dict(refs=[3]))[0]["text"], "0012")
        self.assertFalse(window(doc, find="6+6")["matched"])

    def test_isolated(self):
        for name, data in (
            ("blank.pdf", fixtures.pdf("")),
            ("macro.xlsx", fixtures.book(active=True)),
            ("external.xlsx", fixtures.book(external=True)),
            ("dup.xlsx", fixtures.book(duplicate=True)),
            ("huge.md", b"!" * 131073),
        ):
            doc = self.inspect(name, data)
            with self.assertRaises(ValueError):
                window(doc)
