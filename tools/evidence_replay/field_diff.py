"""Reproduce the 40 synthetic field comparisons only. Not isolation or GPU testing."""

import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "field_replay")]
from replay import cases
from field_checks import project
from guard import guard


def matches(row, out):
    state, field, value, refs = row["field_key"]
    actual = out["refs"]
    return (
        (out["state"], out["field"], out["value"]) == (state, field, value)
        and set(actual) <= row["cells"].keys()
        and (bool(actual) if state == "review" else actual == refs)
    )


def compare():
    for r in cases():
        if "field_key" not in r:
            continue
        q, cells = r["question"], r["cells"]
        base = project(q, cells)
        guarded = guard(q, cells, base)
        yield dict(id=r["id"], base=base, guard=guarded,
                   base_ok=matches(r, base), guard_ok=matches(r, guarded))


if __name__ == "__main__":
    for row in compare():
        print(json.dumps(row, ensure_ascii=False))
