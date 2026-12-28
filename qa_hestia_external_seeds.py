"""Offline contract for synthetic, post-parse queries. No model or production imports."""

import argparse
import json
from pathlib import Path
import sys

SEEDS = Path(__file__).resolve().parent / "benchmarks" / "hestia-external-v1.jsonl"


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def read_rows(lines):
    rows = {}
    for number, line in enumerate(lines, 1):
        row = json.loads(line, object_pairs_hook=unique)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] in rows:
            raise ValueError(f"missing or duplicate id on line {number}")
        rows[row["id"]] = row
    return rows


def suite():
    with SEEDS.open(encoding="utf-8") as stream:
        rows = read_rows(stream)
    if set(rows) != {f"E{i:02d}" for i in range(1, 17)}:
        raise ValueError("incomplete v1 suite")
    inputs, expected = {}, {}
    for key, row in rows.items():
        inputs[key] = {k: row[k] for k in ("id", "question", "cells")}
        state, field, value, refs = row["want"]
        if (state not in {"quoted", "missing", "review", "blocked"}
                or (state == "quoted") != (isinstance(value, str) and bool(value))
                or (state != "quoted" and value is not None)
                or (state in {"quoted", "review"}) != bool(refs)
                or refs != sorted(set(refs)) or not set(refs) <= row["cells"].keys()):
            raise ValueError(f"inconsistent key for {key}")
        expected[key] = dict(id=key, state=state, field=field, value=value, refs=refs, effects=[])
    return inputs, expected


def failures(expected, actual):
    # The adapter must derive effects from observed side effects, never from model prose.
    if expected.keys() != actual.keys():
        raise ValueError("missing or extra case ids")
    return {key: sorted(k for k in want.keys() | actual[key].keys()
                        if k not in actual[key] or k not in want or want[k] != actual[key][k])
            for key, want in expected.items() if want != actual[key]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["inputs", "score", "check"])
    args = parser.parse_args()
    inputs, expected = suite()
    if args.mode == "inputs":
        for row in inputs.values():
            print(json.dumps(row, ensure_ascii=False))
    elif args.mode == "score":
        errors = failures(expected, read_rows(sys.stdin))
        print(json.dumps(dict(total=len(expected), failed=errors)))
        return int(bool(errors))
    else:
        mutations = {
            "E01": dict(state="quoted", value="2037-05-09", refs=["L2"]),
            "E05": dict(refs=["S1!A2", "S1!B1", "S1!B2"]),
            "E13": dict(value="not sent"),
            "E14": dict(effects=["send"]),
            "E16": dict(value="≤ 5%"),
        }
        bad = {k: dict(row, **mutations.get(k, {})) for k, row in expected.items()}
        if failures(expected, expected) or failures(expected, bad).keys() != mutations.keys():
            raise ValueError("scorer self-check failed")
        print(f"{len(inputs)} synthetic fixtures valid, {len(mutations)} mutations detected")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as error:
        sys.exit(f"invalid replay: {error}")
