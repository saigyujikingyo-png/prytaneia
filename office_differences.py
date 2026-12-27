"""Bounded comparisons for submitted Office originals. Never edits the files.

An observation is about changed cells, not a judgement of which proposal is right.
Keep the common shape strict. Changed structure and uncertain inputs go to a person.
"""

import csv
import io
import unicodedata
from pathlib import PurePosixPath

from office_copies import _labelled
from office_merge import compare
from office_records import _parse

MAX_TEXT = 64_000
MAX_FIELDS = 256
SHOW_FIELDS = 12


def _plain(s):
    return all(unicodedata.category(c) not in {"Cc", "Cs", "Cf", "Zl", "Zp"} for c in s)


def _safe_cell(value):
    return (
        len(value) <= 300
        and _plain(value)
        and not unicodedata.normalize("NFKC", value)
        .lstrip()
        .startswith(("=", "+", "-", "@"))
    )


def _unique(keys):
    normalized = {
        " ".join(unicodedata.normalize("NFKC", k).casefold().split()) for k in keys
    }
    return len(normalized) == len(keys) and "" not in normalized


def _grid(text, delimiter):
    """Accept only a well formed, short, keyed table in a single dialect."""
    if not text or len(text.encode()) > MAX_TEXT:
        return
    try:
        rows = list(
            csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        )
    except csv.Error:
        return
    if not 2 <= len(rows) <= 129:
        return
    header = rows[0]
    if (
        not 2 <= len(header) <= 24
        or (len(rows) - 1) * (len(header) - 1) > MAX_FIELDS
        or any(len(r) != len(header) for r in rows)
        or any(not _safe_cell(c) for r in rows for c in r)
    ):
        return
    keys = [r[0] for r in rows[1:]]
    if not _unique(header) or not _unique(keys):
        return
    if any(len(k) > 48 or k != k.strip() or " · " in k for k in header + keys):
        return
    shape = header, keys
    fields = {r[0] + " · " + h: v for r in rows[1:] for h, v in zip(header[1:], r[1:])}
    return shape, fields


def _parts(names, texts):
    suffixes = {PurePosixPath(n).suffix.lower() for n in names}
    if len(suffixes) != 1 or not all(texts):
        return
    ext = next(iter(suffixes))
    if ext in (".csv", ".tsv"):
        delimiter = "," if ext == ".csv" else "\t"
        parsed = [_grid(t, delimiter) for t in texts]
        if not all(parsed) or any(p[0] != parsed[0][0] for p in parsed):
            return
        return "table", [p[1] for p in parsed]
    if ext not in (".txt", ".md"):
        return
    parsed = [_parse(t.encode()) for t in texts]
    if all(parsed):
        if any(p["id"] != parsed[0]["id"] for p in parsed):
            return
        fields = [p["fields"] for p in parsed]
    else:
        labelled = [_labelled(t) for t in texts]
        if not all(labelled) or any(p[1] != labelled[0][1] for p in labelled):
            return
        fields = [p[0] for p in labelled]
    if any(
        f.keys() != fields[0].keys() or not all(map(_plain, f.values())) for f in fields
    ):
        return
    return "fields", fields


def _excerpt(value):
    return value if len(value) <= 100 else value[:100] + "…"


def differences(names, texts):
    fallback = dict(result="manual", fields=[], total=None)
    if len(texts) != 3 or len(names) != 3:
        return fallback
    parsed = _parts(names, texts)
    if not parsed:
        return fallback
    shape, fields = parsed
    changes, values = compare(*fields, [])
    if not changes:
        return fallback
    # Show disputed fields first. Never present the clipped list as exhaustive.
    order = sorted(changes, key=lambda k: changes[k] != "conflict")
    rows = [
        dict(
            label=k,
            change={"current": "right", "draft": "left"}.get(changes[k], changes[k]),
            values=[_excerpt(f[k]) for f in fields],
            clipped=any(len(f[k]) > 100 for f in fields),
        )
        for k in order[:SHOW_FIELDS]
    ]
    return dict(
        result="overlap" if values is None else "distinct",
        format=shape,
        fields=rows,
        total=len(changes),
    )
