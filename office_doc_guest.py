"""Offline, disposable process for the Office preview and OCR plug-ins. No user path or network."""

import json
import os
from pathlib import Path
import re
import secrets
import subprocess as sp
import sys
import time

HOME = Path("/tmp/home")


def require(ok):
    if not ok:
        raise ValueError("unsupported")


def command(argv, timeout=12):
    return sp.run(
        argv,
        check=True,
        stdin=sp.DEVNULL,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        timeout=timeout,
    ).stdout


def recognize(file):
    from PIL import Image

    with Image.open(file) as pic:
        require(
            pic.format in ("PNG", "JPEG")
            and pic.height * pic.width <= 16000000
            and getattr(pic, "n_frames", 1) == 1
        )
        pic.verify()
    raw = command(
        [
            "/ocr/usr/bin/tesseract",
            str(file),
            "stdout",
            "-l",
            "chi_sim+eng",
            "--psm",
            "6",
        ],
        18,
    )
    return raw.decode("utf-8").strip()


def pages(pdf):
    # Never use file/title metadata for an output path.
    info = command(["/usr/bin/pdfinfo", str(pdf)]).decode("utf-8", errors="replace")
    match = re.search(r"(?m)^Pages:\s+(\d+)", info)
    require(
        match
        and 0 < int(match[1]) <= 30
        and not re.search(r"(?m)^(Encrypted|JavaScript):\s+yes", info)
    )
    items = []
    for p in range(1, min(int(match[1]), 4) + 1):
        row = str(p)
        txt = (
            command(
                [
                    "/usr/bin/pdftotext",
                    "-f",
                    row,
                    "-l",
                    row,
                    "-layout",
                    "-enc",
                    "UTF-8",
                    str(pdf),
                    "-",
                ]
            )
            .decode()
            .strip()
        )
        via = "text"
        if not txt:
            via = "ocr"
            command(
                [
                    "/usr/bin/pdftoppm",
                    "-png",
                    "-singlefile",
                    "-scale-to",
                    "1600",
                    "-f",
                    row,
                    "-l",
                    row,
                    str(pdf),
                    "/tmp/page",
                ]
            )
            txt = recognize("/tmp/page.png")
        items.append(
            dict(
                page=p,
                method=via,
                uncertain=via == "ocr",
                text=txt[:4000],
                partial=len(txt) > 4000,
            )
        )
    return dict(total=int(match[1]), pages=items)


def convert(file):
    import uno
    from com.sun.star.beans import PropertyValue

    def params(**items):
        return tuple(PropertyValue(k, 0, v, 0) for k, v in items.items())

    executable = "/usr/lib/libreoffice/program/soffice"
    channel = "pipe,name=office" + secrets.token_hex(10) + ";urp;"
    cmd = [
        executable,
        "-env:UserInstallation=file:///tmp/fresh",
        "--headless",
        "--nodefault",
        "--norestore",
        "--nolockcheck",
        "--nofirststartwizard",
        "--accept=" + channel + "StarOffice.ComponentContext",
    ]
    proc = sp.Popen(cmd, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        local = uno.getComponentContext()
        resolver = local.ServiceManager.createInstanceWithContext(
            "com.sun.star.bridge.UnoUrlResolver", local
        )
        limit = time.monotonic() + 9
        while True:
            try:
                ctx = resolver.resolve("uno:" + channel + "StarOffice.ComponentContext")
                break
            except Exception:
                if time.monotonic() > limit or proc.poll() is not None:
                    raise
                time.sleep(0.08)
        desktop = ctx.ServiceManager.createInstanceWithContext(
            "com.sun.star.frame.Desktop", ctx
        )
        # MacroExecMode.NEVER_EXECUTE and UpdateDocMode.NO_UPDATE both have value 0.
        doc = desktop.loadComponentFromURL(
            file.as_uri(),
            "_blank",
            0,
            params(
                Hidden=True,
                Silent=True,
                ReadOnly=True,
                AsTemplate=False,
                MacroExecutionMode=0,
                UpdateDocMode=0,
            ),
        )
        require(doc is not None)
        try:
            kind, export = {
                ".docx": ("text.TextDocument", "writer_pdf_Export"),
                ".xlsx": ("sheet.SpreadsheetDocument", "calc_pdf_Export"),
                ".pptx": ("presentation.PresentationDocument", "impress_pdf_Export"),
            }[file.suffix]
            require(doc.supportsService("com.sun.star." + kind))
            if file.suffix == ".xlsx":
                doc.calculateAll()
            dest = Path("/tmp/view.pdf")
            doc.storeToURL(dest.as_uri(), params(FilterName=export, Overwrite=False))
            require(dest.is_file() and dest.stat().st_size <= 8 * 1024 * 1024)
        finally:
            doc.close(True)
            desktop.terminate()
        return dest
    finally:
        try:
            proc.wait(2)
        except sp.TimeoutExpired:
            proc.terminate()
            proc.wait(3)


def main():
    require(os.environ.get("HESTIA_DOC_GUEST") == "isolated" and Path.cwd() == HOME)
    mode = sys.argv[1]
    require(mode in ("xlsx", "docx", "pptx", "pdf", "png", "jpeg", "jpg"))
    raw = sys.stdin.buffer.read(1048577)
    require(0 < len(raw) <= 1048576)
    file = HOME / ("source." + mode)
    file.write_bytes(raw)
    if mode == "pdf":
        return pages(file)
    if mode in ("png", "jpeg", "jpg"):
        text = recognize(file)
        return dict(
            total=1,
            pages=[
                dict(
                    page=1,
                    method="ocr",
                    uncertain=True,
                    text=text[:4000],
                    partial=len(text) > 4000,
                )
            ],
        )
    dest = convert(file)
    # PDF goes to a private view, never to an external signer or mail transport.
    import base64

    proof = pages(dest)
    image = command(
        [
            "/usr/bin/pdftoppm",
            "-png",
            "-singlefile",
            "-scale-to",
            "1120",
            "-f",
            "1",
            "-l",
            "1",
            str(dest),
        ]
    )
    if len(image) <= 288 * 1024:
        proof["firstPage"] = base64.b64encode(image).decode()
    if dest.stat().st_size < 640 * 1024:
        proof["preview"] = base64.b64encode(dest.read_bytes()).decode()
    return proof


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False))
