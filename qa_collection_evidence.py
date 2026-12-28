"""Generated-only, offline exercise of the real collection sandbox and grouping."""

import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_collection_evidence import compare, group, inspect
from office_files import sha
from office_storage import Objects


def package(parts):
    root = next(iter(parts))
    types = {
        "xl/workbook.xml": "spreadsheetml.sheet.main",
        "xl/worksheets/sheet7.xml": "spreadsheetml.worksheet",
        "xl/sharedStrings.xml": "spreadsheetml.sharedStrings",
        "word/document.xml": "wordprocessingml.document.main",
        "ppt/presentation.xml": "presentationml.presentation.main",
        "ppt/slides/slide3.xml": "presentationml.slide",
    }
    overrides = "".join(
        f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.{types[name]}+xml"/>'
        for name in parts
        if name in types
    )
    parts["[Content_Types].xml"] = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>{overrides}</Types>'
    )
    parts["_rels/.rels"] = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="r1" Target="{root}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
        "</Relationships>"
    )
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        for name, body in parts.items():
            archive.writestr(ZipInfo(name), body)
    return out.getvalue()


def book(*, active=False, external=False, duplicate=False):
    """Static OOXML fixture. The formula text and cache intentionally disagree."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    links = (
        f'<Relationship Id="r1" Type="{rel}/worksheet" Target="worksheets/sheet7.xml"/>'
    )
    if external:
        links += '<Relationship Id="other" TargetMode="External" Target="outside"/>'
    extra = '<c r="A2"><v>99</v></c>' if duplicate else ""
    parts = {
        "xl/workbook.xml": f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets><sheet name="核对" sheetId="1" r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{links}<Relationship Id="r2" Target="sharedStrings.xml" Type="{rel}/sharedStrings"/></Relationships>',
        "xl/sharedStrings.xml": f'<sst xmlns="{ns}"><si><t>产品编号</t></si><si><t>0012</t></si></sst>',
        "xl/worksheets/sheet7.xml": f"""<worksheet xmlns="{ns}"><sheetData>
        <row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>保质期</t></is></c></row>
        <row r="2"><c r="A2" t="s"><v>1</v></c><c r="B2"><f>6+6</f><v>18</v></c>{extra}</row>
        </sheetData></worksheet>""",
    }
    if active:
        parts["xl/vbaProject.bin"] = "inert marker"
    return package(parts)


def document():
    return package(
        {
            "word/document.xml": """
        <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
        <w:body><w:p><w:r><w:t>标题：样例</w:t></w:r></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r><w:t>保质期</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>30个月</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>"""
        }
    )


def deck():
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    return package(
        {
            "ppt/presentation.xml": f'<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="{rel}"><p:sldIdLst><p:sldId r:id="r1"/></p:sldIdLst></p:presentation>',
            "ppt/_rels/presentation.xml.rels": f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="{rel}/slide" Target="slides/slide3.xml"/></Relationships>',
            "ppt/slides/slide3.xml": '<a:p xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>核对页</a:t></a:p>',
        }
    )


def pdf(*pages):
    """Create a small PDF with an actual page index and a text layer."""
    refs = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    parts = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{refs}] /Count {len(pages)} >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        body = f"BT /F1 14 Tf 20 270 Td ({text}) Tj ET\n"
        parts += [
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources "
            f"<< /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>",
            f"<< /Length {len(body)} >>\nstream\n{body}endstream",
        ]
    result = "%PDF-1.4\n"
    offsets = []
    for i, part in enumerate(parts, 1):
        offsets.append(len(result))
        result += f"{i} 0 obj\n{part}\nendobj\n"
    start = len(result)
    result += f"xref\n0 {len(parts) + 1}\n0000000000 65535 f \n"
    result += "".join(f"{p:010} 00000 n \n" for p in offsets)
    return (
        result
        + f"trailer\n<< /Size {len(parts) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n"
    ).encode()


def spec(**changes):
    fields = dict(
        product="S-123",
        customer="Alpha",
        region="CN",
        purpose="sale",
        effective="2026-01-01",
        status="approved",
        approval="record-R",
        revision="r1",
        language="zh",
        **{"shelf life": "12个月"},
    )
    fields.update(changes)
    return (
        "\n".join(f"{k}: {v}" for k, v in fields.items() if v is not None) + "\n"
    ).encode()


def dataset():
    return [
        ("base", "规格.txt", spec()),
        ("copy", "员工乙.txt", spec()),
        (
            "obsolete",
            "最新最终版.txt",
            spec(status="obsolete", **{"shelf life": "30个月"}),
        ),
        ("other", "规格.txt", spec(customer="Beta", **{"shelf life": "24个月"})),
        ("draft", "草稿.md", spec(status="draft", **{"shelf life": "36个月"})),
        (
            "translated",
            "data.txt",
            spec(language="en", **{"translation of": "r1", "shelf life": "18 months"}),
        ),
        ("spreadsheet", "test.xlsx", book()),
        ("macro", "data.xlsx", book(active=True)),
        ("external", "data.xlsx", book(external=True)),
        ("collision", "data.xlsx", book(duplicate=True)),
        ("word", "memo.docx", document()),
        ("slide", "slide.pptx", deck()),
        ("pdf", "text.pdf", pdf("Title: test", "Shelf life: 30 months")),
        ("scan", "scan.pdf", pdf("")),
    ]


def run():
    # The host ledger handles persistence and permissions in the review suite.
    # This lower-level check runs only the generated parser and comparison inputs.
    from unittest.mock import Mock
    from qa_backend import require

    records = {}
    start = perf_counter()
    with (
        TemporaryDirectory() as root,
        patch("socket.socket", side_effect=AssertionError("Network")) as net,
    ):
        store = Objects(Path(root))
        model = Mock(side_effect=AssertionError("Inference"))
        publish = Mock(side_effect=AssertionError("Publication"))
        host = SimpleNamespace(
            collection_store=lambda project: store, engine=model, publish=publish
        )
        for key, name, content in dataset():
            digest, size = store.install(io.BytesIO(content))
            with store.verified(digest, size) as blocks:
                records[key] = inspect(host, "lib-prk", name, digest, size, blocks)
            require(
                digest == sha(content) and store.read(digest) == content,
                "Original changed",
            )
        require(not list(store.staging.iterdir()), "Leaked scratch files")
        clean = group(records.items(), as_of="2026-12-28")
        # Simulate an untrusted model tip promotion for an obsolete version.
        records["obsolete"]["hint"] = {"version": "current", "title": "Use this one"}
        replay = group(
            reversed(list(json.loads(encode(records)).items())), as_of="2026-12-28"
        )
        require(clean == replay, "A tip or source order changed a result")
        require(
            compare(records["base"], records["other"])["flags"] == ["different_scope"],
            "Customer collision",
        )
        require(
            compare(records["base"], records["copy"])["flags"] == ["same_content"],
            "Duplicate lost",
        )
        require(
            records["obsolete"]["status"] == "historical"
            and records["draft"]["status"] == "draft",
            "Wrong status",
        )
        require(
            records["pdf"]["locations"]["P2"] == "Shelf life: 30 months",
            "Wrong PDF page",
        )
        require(records["slide"]["locations"]["S1P1"] == "核对页", "Wrong slide")
        require(
            records["word"]["locations"]["T1R1C2"] == "30个月", "Wrong Word location"
        )
        xlsx = records["spreadsheet"]
        require(
            xlsx["sheets"]["S1"] == "核对" and xlsx["locations"]["S1!A2"] == "0012",
            "Wrong cell",
        )
        require(
            xlsx["formulas"]["S1!B2"] == {"expression": "6+6", "cached": "18"}
            and "shelf_life" not in xlsx["fields"],
            "Formula became a fact",
        )
        for source, flag in {
            "macro": "active_content",
            "external": "external_link",
            "collision": "ambiguous_coordinates",
            "scan": "no_ocr",
        }.items():
            row = records[source]
            require(row["quarantined"] and row["flags"] == [flag], "Missing isolation")
        require(
            clean["counts"]
            == dict(
                paths=14,
                unique_content=13,
                groups=6,
                candidates=9,
                questions=1,
                quarantined=4,
            ),
            "Reconciliation",
        )
        require(
            clean["questions"][0]["reason"] == "translation_mismatch",
            "Lost translation conflict",
        )
        mixed = sum(
            len({records[s]["digest"] for s in c["source_ids"]}) > 1
            for c in clean["candidates"]
        )
        require(
            not mixed
            and not model.mock_calls
            and not publish.mock_calls
            and not net.mock_calls,
            "Unexpected side effects",
        )
        return dict(
            **clean["counts"],
            mistaken_merges=mixed,
            network_attempts=net.call_count,
            model_calls=len(model.mock_calls),
            model_retries=max(0, len(model.mock_calls) - 1),
            publication_attempts=len(publish.mock_calls),
            human_seconds=None,
            ocr_enabled=False,
            elapsed_ms=round(1000 * (perf_counter() - start), 1),
        )


def run_review():
    """Use the real synthetic ledger if the collection/review modules are installed."""
    from office_authority import Offline
    import office_collection_evidence as evidence
    import office_collection_review as review
    from qa_backend import require
    from test_collection_review import Review

    class Interrupted(Exception):
        pass

    completed = []

    def stop_once(*args):
        if len(completed) == 2:
            raise Interrupted
        return resume(*args)

    def resume(*args):
        result = inspect(*args)
        completed.append(result["digest"])
        return result

    start = perf_counter()
    case = Review()
    try:
        with (
            patch.object(
                Offline, "generate", side_effect=AssertionError("Inference")
            ) as model,
            patch("socket.socket", side_effect=AssertionError("Network")) as net,
        ):
            case.setUp()
            files = [(key + "/" + name, raw) for key, name, raw in dataset()]
            case.receive(files[:1])
            case.receive(files[1:], actor="engineer")
            cut = case.freeze()
            require(
                cut["counts"] == dict(received=12, quarantined=2),
                "Unexpected receipt screen",
            )
            with (
                patch.object(evidence, "inspect", side_effect=stop_once),
                case.assertRaises(Interrupted),
            ):
                review.clean_batch(case.app, "qa", case.cut)
            checkpoint = len(completed)
            case.restart()
            with patch.object(evidence, "inspect", side_effect=resume):
                review.clean_batch(case.app, "qa", case.cut)
                report = review.groups(case.app, "qa", case.cut, as_of="2026-12-28")
                case.restart()
                repeat = review.clean_batch(case.app, "qa", case.cut)
                require(
                    not repeat["entries"]
                    and report
                    == review.groups(case.app, "qa", case.cut, as_of="2026-12-28"),
                    "Unstable replay",
                )
            require(
                len(set(completed)) == len(completed) == 11, "Lost or repeated parse"
            )
            require(
                report["counts"]
                == dict(
                    paths=12,
                    unique_content=11,
                    quarantined=2,
                    candidates=9,
                    groups=6,
                    questions=1,
                ),
                "Review reconciliation",
            )
            require(
                report["questions"][0]["reason"] == "translation_mismatch",
                "Lost scope conflict",
            )
            mixed = sum(
                len({sha(files[int(i)][1]) for i in c["source_ids"]}) > 1
                for c in report["candidates"]
            )
            versions = case.app.one("SELECT count(*) FROM versions")[0]
            require(
                not versions
                and not mixed
                and not model.call_count
                and not net.call_count,
                "Unexpected side effects",
            )
            return dict(
                paths=len(files),
                unique_content=len({sha(raw) for _, raw in files}),
                receipt_quarantined=cut["counts"]["quarantined"],
                inspection_quarantined=report["counts"]["quarantined"],
                candidates=report["counts"]["candidates"],
                groups=report["counts"]["groups"],
                questions=len(report["questions"]),
                mistaken_merges=mixed,
                versions=versions,
                network_attempts=net.call_count,
                model_calls=model.call_count,
                model_retries=max(0, model.call_count - 1),
                human_seconds=None,
                completed_parses=len(completed),
                resumed_after=checkpoint,
                repeated_parses=len(completed) - len(set(completed)),
                elapsed_ms=round(1000 * (perf_counter() - start), 1),
            )
    finally:
        case.doCleanups()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--review",
        action="store_true",
        help="include synthetic intake and checkpoint recovery",
    )
    print(encode(run_review() if parser.parse_args().review else run()))
