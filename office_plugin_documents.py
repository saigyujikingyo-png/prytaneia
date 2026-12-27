"""One bounded employee-selected file at a time. No Office profile, paths, sockets or network."""

import base64
import json
from pathlib import Path
import re
import subprocess as sp
import zipfile
from xml.parsers.expat import ExpatError
from xml.etree.ElementTree import ParseError

from office_files import sha
from office_form_parts import (
    Review,
    need,
    MAX_BYTES,
    _parts,
    _rels,
    _picture,
    local,
    bounded_xml,
    inspect,
    SUPPORTED_LINK,
)

SLIDES = re.compile(
    r"(?:\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:core|app)\.xml|"
    r"ppt/(?:(?:presentation|presProps|viewProps|tableStyles|theme/theme\d+|"
    r"slides/slide\d+|slideLayouts/slideLayout\d+|slideMasters/slideMaster\d+)\.xml|"
    r"media/[a-zA-Z0-9._-]+\.(png|jpe?g)|"
    r"(?:slides/|slideLayouts/|slideMasters/)?_rels/[a-zA-Z0-9]+\.xml\.rels))"
)
SLIDE_LINKS = SUPPORTED_LINK | {
    "slide",
    "slideMaster",
    "slideLayout",
    "presProps",
    "viewProps",
    "tableStyles",
}


def _slides(raw):
    try:
        parts = _parts(raw, allowed=SLIDES)
        need(
            {
                "ppt/presentation.xml",
                "ppt/slides/slide1.xml",
                "[Content_Types].xml",
                "_rels/.rels",
            }
            <= parts.keys()
        )
        for name, data in parts.items():
            if "/media/" in name:
                _picture(name, data)
                continue
            tree = bounded_xml(data)
            if name.endswith(".rels"):
                links = _rels(name, tree, parts, allowed=SLIDE_LINKS)
                if name == "_rels/.rels":
                    need(
                        [p for k, p in links.values() if k == "officeDocument"]
                        == ["ppt/presentation.xml"]
                    )
            if name == "[Content_Types].xml":
                types = {x.get("PartName"): x.attrib["ContentType"] for x in tree}
                need(
                    types.get("/ppt/presentation.xml")
                    == "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
                )
                need(
                    not any(
                        re.search(
                            "macro|vba|oleobject|activex|external|signature|javascript",
                            x.attrib["ContentType"],
                            re.I,
                        )
                        for x in tree
                    )
                )
            for child in tree.iter():
                need(
                    local(child.tag)
                    not in {
                        "hlinkClick",
                        "hlinkHover",
                        "videoFile",
                        "audioFile",
                        "timing",
                    }
                )
    except (
        ValueError,
        KeyError,
        OverflowError,
        ParseError,
        ExpatError,
        zipfile.BadZipFile,
        OSError,
    ) as exc:
        raise Review() from exc


def preflight(raw, kind):
    need(type(raw) is bytes and 0 < len(raw) <= MAX_BYTES)
    if kind in ("docx", "xlsx"):
        pkg = inspect(raw)
        need(pkg.kind == kind)
        for tree in pkg.xml.values():
            for node in tree.iter():
                if local(node.tag) == "f":
                    need(
                        not node.attrib
                        and re.fullmatch(
                            r"ROUND\([A-Z]{1,3}[0-9]{1,6}\*[A-Z]{1,3}[0-9]{1,6},2\)",
                            node.text or "",
                        )
                    )
                if local(node.tag) == "definedName":
                    need(
                        node.get("name") in ("_xlnm.Print_Area", "_xlnm.Print_Titles")
                        and re.fullmatch(
                            r"[^!:/\\[\]()=]+![A-Z0-9$:]+", node.text or ""
                        )
                    )
    elif kind == "pptx":
        _slides(raw)
    elif kind == "pdf":
        need(raw.startswith(b"%PDF-") and b"%%EOF" in raw[-1024:])
    elif kind in ("png", "jpeg", "jpg"):
        _picture("selected." + kind, raw)
    else:
        raise Review()


def namespace(ocr, kind):
    args = [
        "/usr/bin/prlimit",
        "--core=0",
        "--cpu=28",
        "--nofile=512",
        "--fsize=16777216",
        "--as=4294967296",
        "--",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    for src in (
        "/usr",
        "/etc/libreoffice",
        "/etc/fonts",
        "/etc/passwd",
        "/etc/group",
        "/etc/ld.so.cache",
        "/etc/alternatives",
    ):
        if Path(src).exists():
            args += ["--ro-bind", src, src]
    if ocr and Path(ocr).is_dir():
        args += ["--ro-bind", str(ocr), "/ocr"]
    for k, v in dict(
        PATH="/usr/bin:/bin",
        HOME="/tmp/home",
        USER="guest",
        LANG="C.UTF-8",
        TZ="UTC",
        TMPDIR="/tmp",
        SAL_USE_VCLPLUGIN="svp",
        SAL_DISABLE_OPENCL="1",
        TESSDATA_PREFIX="/ocr/usr/share/tesseract-ocr/5/tessdata",
        HESTIA_DOC_GUEST="isolated",
        OMP_THREAD_LIMIT="2",
        LC_ALL="C.UTF-8",
    ).items():
        args += ["--setenv", k, v]
    return args + [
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
        "134217728",
        "--tmpfs",
        "/tmp",
        "--size",
        "33554432",
        "--tmpfs",
        "/dev/shm",
        "--dir",
        "/run",
        "--dir",
        "/var",
        "--dir",
        "/tmp/home",
        "--ro-bind",
        str(Path(__file__).resolve().with_name("office_doc_guest.py")),
        "/entry.py",
        "--chdir",
        "/tmp/home",
        "--",
        "/usr/bin/python3",
        "-IB",
        "/entry.py",
        kind,
    ]


def preview(ocr, kind, raw, guard=lambda: None):
    guard()
    preflight(raw, kind)
    guard()
    try:
        proc = sp.run(
            namespace(ocr, kind),
            input=raw,
            env={},
            capture_output=True,
            check=True,
            timeout=38,
        )
        need(0 < len(proc.stdout) <= 1400000)
        out = json.loads(proc.stdout)
        need(
            type(out) is dict
            and set(out) <= {"preview", "pages", "total", "firstPage"}
            and type(out["total"]) is int
            and 1 <= out["total"] <= 30
        )
        need(type(out["pages"]) is list and len(out["pages"]) == min(out["total"], 4))
        for p, page in enumerate(out["pages"], 1):
            need(
                type(page) is dict
                and set(page) == {"page", "method", "text", "uncertain", "partial"}
            )
            need(
                page["page"] == p
                and page["method"] in ("text", "ocr")
                and type(page["text"]) is str
                and len(page["text"]) <= 4000
            )
            need(
                page["uncertain"] is (page["method"] == "ocr")
                and type(page["partial"]) is bool
            )
        if "firstPage" in out:
            need(kind in ("docx", "xlsx", "pptx"))
            image = base64.b64decode(out["firstPage"], validate=True)
            need(24 <= len(image) <= 288 * 1024)
            _picture("first.png", image)
        if "preview" in out:
            need(kind in ("docx", "xlsx", "pptx"))
            pdf = base64.b64decode(out["preview"], validate=True)
            need(
                0 < len(pdf) < 640 * 1024
                and pdf.startswith(b"%PDF-")
                and b"%%EOF" in pdf[-1024:]
            )
            out["previewDigest"] = sha(pdf)
    except (ValueError, KeyError, TypeError, OSError, sp.SubprocessError) as exc:
        raise Review("preview_unavailable") from exc
    guard()
    return dict(
        out,
        partial=out["total"] > 4 or any(x["partial"] for x in out["pages"]),
        status="private_preview",
        digest=sha(raw),
        kind=kind,
        authoritative=False,
    )
