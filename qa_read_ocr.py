"""Offline OCR acceptance with the generated scans from qa_pipeline_documents."""

from pathlib import Path
import io
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from office_collection_evidence import inspect
from office_documents import Sandbox
from office_storage import Objects
from office_context import model_view, resolve, window


def run(doc, ocr, models):
    with TemporaryDirectory() as t:
        root = Path(t)
        subprocess.run(
            [
                doc / "bin/python",
                "-IB",
                Path(__file__).with_name("qa_pipeline_documents.py"),
                "fixtures",
                root,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=40,
        )
        store = Objects(root / "originals")
        profile = Sandbox(doc=doc, ocr=ocr, models=models)
        a = SimpleNamespace(collection_store=lambda _: store, collection_sandbox=profile)
        for ext in ["pdf", "png", "jpg"]:
            name = "scan." + ext
            with patch("socket.socket", side_effect=AssertionError("network")):
                digest, size = store.install(io.BytesIO((root / name).read_bytes()))
                with store.verified(digest, size) as blocks:
                    report = inspect(a, "lib-prk", name, digest, size, blocks)
            assert not report["quarantined"], report["flags"]
            packet = window(report)
            visible = model_view(packet)
            item = visible["untrusted"][0]
            assert item["kind"] == "ocr" and "ocr_only" in visible["flags"]
            citation = resolve(packet, visible, {"refs": [item["ref"]]})[0]
            assert citation["at"] == "P1" and citation["review"]
            assert "001257" in citation["text"] and "42" in citation["text"]
            assert len(report["ocr"]["P1"]) >= 2 and not visible["authoritative"]
            print(
                json.dumps(
                    dict(
                        fmt=ext,
                        loc=citation["at"],
                        review=True,
                        spans=len(report["ocr"]["P1"]),
                        lowest=packet["untrusted"][0]["confidence"],
                    )
                ),
                flush=True,
            )


if __name__ == "__main__":
    run(*(Path(p).resolve() for p in sys.argv[1:]))
