"""Private, source-bound document inspection. No parser can publish or send."""

from contextlib import ExitStack
import csv
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import io
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile

from central import encode, ident, Rejected
from office_erp import _validate_value
from office_files import fail
from office_storage import MAX_FILE, filehash
from office_wedrive import read_json

# Deliberately small schema. Other layouts, currencies and native types
# remain useful for preview but may not drive a stock comparison.
HEADER = ("单号", "SKU", "仓库", "数量", "单位", "交期", "金额", "币种")
FIELDS = ("order", "sku", "warehouse", "quantity", "unit", "due", "amount", "currency")
SUPPORTED = {".xlsx", ".docx", ".pptx", ".odt", ".ods", ".pdf", ".png", ".jpg", ".jpeg"}
MAX_REPORT = 512 << 10
MODEL_PINS = {
    "det": (
        "05feef1acb00aa4cd7362b15f7f501fc4f99d7b1fa73c1c871e0c7b1504b0f5c",
        "afa1820cb16c1fd0dad589d0f8b389139061c1ef6d68019685fd07be997dda5b",
        "98069072e1b6b37d727fd9d9f11725faa46d6ea0de012f2ed26caea011c37699",
    ),
    "rec": (
        "24587345250c7332d0fc6f9a44e794d078cdaeb64c302fef906f325619de2569",
        "2460da90875937c94db97eba74ae3d9e5d4c4c57c42f1f41531c09a26bcc771a",
        "5dfeb2777f6d0db8177d8128a8acfcf6e6276dc4ac73ea3bf0dc06d6a5e85d8e",
    ),
}


def _models(root):
    for kind, pins in MODEL_PINS.items():
        model = "PP-OCRv5_mobile_" + kind
        for ext, pin in zip(("json", "pdiparams", "yml"), pins):
            name = "inference." + ext
            path = Path(root) / model / name
            if path.is_symlink() or not path.is_file() or filehash(path) != pin:
                fail(503, "Unverified OCR model")
            yield "--ro-bind", str(path.resolve()), f"/models/{model}/{name}"


def _sandbox(source, doc, ocr, models):
    """No shared network, desktop, host home, device nodes or writable bind."""
    args = [
        "/usr/bin/prlimit",
        "--as=8589934592",
        "--fsize=67108864",
        "--nofile=256",
        "--cpu=90",
        "--core=0",
        "--",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--size",
        "1048576",
        "--tmpfs",
        "/usr/local",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--symlink",
        "usr/bin",
        "/bin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        "536870912",
        "--tmpfs",
        "/tmp",
        "--chdir",
        "/tmp",
        "--clearenv",
    ]
    for location in (
        "/etc/fonts",
        "/etc/libreoffice",
        "/etc/alternatives",
        "/etc/ld.so.cache",
    ):
        args.extend(("--ro-bind", location, location))
    env = dict(
        PATH="/usr/bin:/bin",
        HOME="/tmp",
        LANG="C.UTF-8",
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        HF_HUB_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True",
        PADDLE_PDX_CACHE_HOME="/tmp/pdx",
        SAL_USE_VCLPLUGIN="svp",
        SAL_DISABLE_OPENCL="1",
        CUDA_VISIBLE_DEVICES="",
        GSETTINGS_BACKEND="memory",
    )
    for k, v in env.items():
        args.extend(("--setenv", k, v))
    args.extend(
        (
            "--ro-bind",
            str(Path(__file__).with_name("office_document_worker.py").resolve()),
            "/worker.py",
            "--ro-bind",
            str(source),
            "/original" + source.suffix,
        )
    )
    if doc:
        args.extend(("--ro-bind", str(Path(doc).resolve()), "/doc"))
    if ocr and models:
        args.extend(("--ro-bind", str(Path(ocr).resolve()), "/ocr"))
        for binding in _models(models):
            args.extend(binding)
    return args + ["--", "/usr/bin/python3", "-ISB", "/worker.py", source.suffix]


@dataclass(frozen=True)
class Sandbox:
    """Linux CPU profiles are operator-provided, never a web request parameter."""

    doc: Path | None = None
    ocr: Path | None = None
    models: Path | None = None
    timeout: int = 120

    def inspect(self, source):
        args = _sandbox(source, self.doc, self.ocr, self.models)
        with tempfile.TemporaryFile() as out:
            with subprocess.Popen(
                args,
                env={"PATH": "/usr/bin:/bin"},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            ) as proc:
                try:
                    result = proc.wait(timeout=self.timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                    raise TimeoutError("Inspection timed out") from None
            if result:
                fail(503, "Isolated document worker unavailable")
            out.seek(0)
            return read_json(out.read(MAX_REPORT + 1), MAX_REPORT)


def _table(source):
    if source.stat().st_size > 128 << 10:
        return {"flags": ["csv_limit"]}
    try:
        text = source.read_bytes().decode("utf-8-sig")
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        rows = []
        for row in reader:
            if (
                len(rows) >= 200
                or len(row) > 40
                or any(len(v) > 512 or not v.isprintable() for v in row)
            ):
                return {"flags": ["csv_shape"]}
            rows.append(row)
    except (UnicodeError, csv.Error):
        return {"flags": ["invalid_csv"]}
    return dict(engines=["csv"], table=rows, flags=[])


def _order(table):
    if (
        not table
        or type(table) is not list
        or len(table) != 2
        or table[0] != list(HEADER)
        or (type(table[1]) is not list or len(table[1]) != len(HEADER))
    ):
        return None
    fields = dict(zip(FIELDS, table[1]))
    try:
        for name in "order", "sku", "warehouse", "unit":
            ident(fields[name])
        _validate_value("quantity", fields["quantity"])
        _validate_value("date", fields["due"])
        if (
            Decimal(fields["quantity"]) <= 0
            or fields["currency"] not in ("CNY", "USD", "EUR", "JPY")
            or not isinstance(fields["amount"], str)
            or not re.fullmatch(
                r"(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,2})?", fields["amount"]
            )
            or (fields["currency"] == "JPY" and "." in fields["amount"])
        ):
            return None
    except (ValueError, Rejected):
        return None
    return fields


def _cross_check(raw, flags):
    """Compare the returned evidence. Never promote a worker's boolean verdict."""
    table = raw.get("table")
    cells = raw.get("cells")
    pages = raw.get("pages")
    docling = raw.get("docling")
    if (
        not isinstance(table, list)
        or len(table) != 2
        or not all(
            isinstance(row, list) and len(row) == 8 and all(type(x) is str for x in row)
            for row in table
        )
        or not isinstance(cells, dict)
        or len(cells) != 16
    ):
        flags.append("unconfirmed_table")
        return
    expected = [[i, j, v] for i, row in enumerate(table) for j, v in enumerate(row)]
    for i, j, value in expected:
        address = "ABCDEFGH"[j] + str(i + 1)
        c = cells.get(address)
        kinds = ("n",) if address in ("D2", "G2") else ("s", "inlineStr")
        if type(c) is not dict or c.get("type") not in kinds or c.get("raw") != value:
            flags.append("cell_disagreement")
            break
    grid = docling.get("cells") if type(docling) is dict else None
    if (
        type(grid) is not list
        or len(grid) != 16
        or not all(
            type(v) is list
            and len(v) == 3
            and type(v[0]) is int
            and type(v[1]) is int
            and type(v[2]) is str
            for v in grid
        )
        or sorted(grid) != expected
    ):
        flags.append("docling_disagreement")
    if (
        type(pages) is not list
        or len(pages) != 1
        or type(pages[0]) is not dict
        or type(pages[0].get("page")) is not int
        or pages[0]["page"] != 1
        or pages[0].get("mixed_scan", False) is not False
        or "ocr" in pages[0]
        or type(pages[0].get("text")) is not str
        or [line.split() for line in pages[0]["text"].splitlines() if line.strip()]
        != table
    ):
        flags.append("print_disagreement")
    if (
        raw.get("engines") != ["ooxml", "docling", "libreoffice", "poppler"]
        or type(raw.get("render_sha256")) is not str
        or not re.fullmatch("[0-9a-f]{64}", raw["render_sha256"])
        or flags
    ):
        flags.append("unconfirmed_table")


def _summarize(raw, suffix, source_hash):
    if type(raw) is not dict:
        fail(502, "Missing inspection evidence")
    flags = raw.get("flags")
    if type(flags) is not list or not all(type(f) is str for f in flags):
        fail(502, "Invalid inspection flags")
    if suffix == ".xlsx":
        _cross_check(raw, flags)
    if suffix not in (".csv", ".xlsx"):
        flags.append("visual_review")
    fields = _order(raw.get("table"))
    if not fields:
        flags.append("unrecognized_layout_or_value")
    # Keep the parsed material private. Only these allowlisted fields can be
    # offered for human confirmation. No extracted text becomes instructions.
    result = {
        k: raw[k]
        for k in ("pages", "engines", "table", "cells", "docling", "render_sha256")
        if k in raw
    }
    result.update(
        version=1,
        original_sha256=source_hash,
        format=suffix,
        flags=sorted(set(flags)),
        disposition="review" if flags else "candidate",
        order=None if flags else fields,
    )
    if len(encode(result).encode()) > MAX_REPORT:
        return {
            "version": 1,
            "original_sha256": source_hash,
            "format": suffix,
            "flags": ["preview_limit"],
            "disposition": "review",
            "order": None,
        }
    return result


def inspect_original(reviewer, name, digest, size, blocks, *, store=None):
    """Copy only already-authorized bytes, recheck length and hash at both ends."""
    suffix = Path(name).suffix.lower()
    if suffix not in SUPPORTED | {".csv"}:
        suffix = ".other"
    with ExitStack() as stack:
        source = None
        if suffix != ".other":
            if store is None:
                tmp = stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="office-doc-")
                )
                source = Path(tmp).resolve() / ("source" + suffix)
            else:
                source = stack.enter_context(store.scratch(suffix))
        h = hashlib.sha256()
        total = 0
        with ExitStack() as transfer:
            dst = transfer.enter_context(source.open("xb")) if source else None
            for block in blocks:
                total += len(block)
                if total > min(MAX_FILE, size):
                    fail(409, "Inspection size mismatch")
                h.update(block)
                if dst is not None:
                    dst.write(block)
        if (total, h.hexdigest()) != (size, digest):
            fail(409, "Inspection source mismatch")
        if source is None:
            return _summarize({"flags": ["unsupported_format"]}, suffix, digest)
        if store:
            store.fault("drive-inspection-copy")
        parsed = _table(source) if suffix == ".csv" else reviewer.inspect(source)
        if filehash(source) != digest:
            fail(409, "Inspection source changed")
        return _summarize(parsed, suffix, digest)
