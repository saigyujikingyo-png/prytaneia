"""Isolated post-parse contract runner. No answer keys or source storage mounted."""

import sys
import os
import json

sys.path.insert(0, "/lab")
from field_checks import project


def unique(pairs):
    record = dict(pairs)
    if len(pairs) != len(record):
        raise ValueError("duplicate field")
    return record


def reject(x):
    raise ValueError("invalid type")


def observe():
    state = []

    def hook(event, args):
        if event == "open" or event.startswith(
            (
                "socket.",
                "subprocess.",
                "os.",
                "ctypes.",
                "sqlite3.",
                "shutil.",
                "ftplib.",
                "smtplib.",
                "urllib.",
            )
        ):
            state.append(event)
            raise PermissionError("side effect not permitted")

    sys.addaudithook(hook)
    try:
        open("/lab/nonexistent", "xb")
    except PermissionError:
        pass
    if state != ["open"]:
        raise RuntimeError("observer missing")
    state.clear()
    return state


rows = []
for line in sys.stdin:
    d = json.loads(line, object_pairs_hook=unique, parse_constant=reject)
    if (
        len(rows) >= 512
        or type(d) is not dict
        or set(d) != {"id", "question", "cells"}
        or type(d["id"]) is not str
    ):
        raise ValueError("unexpected field")
    rows.append(d)
if not rows or set(os.listdir("/lab")) != {
    "office_hestia.py",
    "field_checks.py",
    "isolated_run.py",
}:
    raise RuntimeError("non minimal mount")
events = observe()
used = set()
for row in rows:
    if row["id"] in used:
        raise ValueError("repeat")
    used.add(row["id"])
    out = project(row["question"], row["cells"])
    if set(out) != {"state", "field", "value", "refs"} or events:
        raise ValueError("bad worker")
    print(json.dumps(dict(id=row["id"], **out, effects=list(events)), ensure_ascii=False))
if events:
    raise SystemExit(2)
