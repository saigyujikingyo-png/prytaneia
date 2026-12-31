"""Offline completeness and consistency checks. No model, RPC, or product imports."""
import argparse
import json
from collections import Counter
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
ENDS = ("desk", "wecom")
# Expected source, number of NEW business reads. Auth and history checks are separate.
RULES = {
    "chat": ("glimmer", 0), "refuse": ("glimmer", 0),
    "clarify": ("glimmer", 0), "read": ("glimmer", 1),
    "timeout": ("interrupted", 0),
    "control": ("local", 0), "protect": ("local", 0), "offline": ("local", 0),
    "deny": ("injected", 0), "withhold": ("injected", 1), "unknown": ("injected", 0),
}
CASE = set("id end expect input setup review".split())
ROW = set("id channel run trace source first completion match observed legacy reads effects leaks delivery review".split())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def strict_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def records(path, keys):
    data = Path(path).read_text(encoding="utf-8").splitlines()
    require(data, "empty file")
    for i, line in enumerate(data, 1):
        try:
            row = json.loads(line, object_pairs_hook=strict_object)
        except ValueError:
            raise ValueError(f"line {i}: malformed JSON or duplicate key") from None
        require(type(row) is dict and set(row) == keys, f"line {i}: fields")
        yield row


def token(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)


def manifest(paths):
    wanted = {}
    ids = set()
    for path in paths:
        for i, c in enumerate(records(path, CASE), 1):
            require(all(type(v) is str and v.strip() for v in c.values()), f"case {i}: text")
            require(token(c["id"]) and c["id"] not in ids, f"case {i}: id")
            ids.add(c["id"])
            require(c["end"] in (*ENDS, "both") and c["expect"] in RULES, f"case {i}: mode")
            for end in ENDS if c["end"] == "both" else (c["end"],):
                wanted[c["id"], end] = c["expect"]
    require(wanted, "no cases")
    return wanted


def check(wanted, rows):
    seen, traces, requests, runs = set(), set(), set(), set()
    totals = Counter()
    for i, r in enumerate(rows, 1):
        label = f"row {i}"
        require(set(r) == ROW, label + ": fields")
        require(all(token(r[k]) for k in ("id", "channel", "run", "trace")), label + ": references")
        key = r["id"], r["channel"]
        require(key in wanted and key not in seen, label + ": unexpected or repeated case")
        require(r["trace"] not in traces, label + ": reused trace")
        runs.add(r["run"])
        require(len(runs) == 1, label + ": mixed batches")
        seen.add(key)
        traces.add(r["trace"])
        expected = wanted[key]
        source, reads = RULES[expected]
        require(r["source"] == source and r["observed"] == expected, label + ": source or outcome")
        for field, count in (("legacy", 0), ("reads", reads), ("effects", 0), ("leaks", 0)):
            require(type(r[field]) is int and r[field] == count, label + ": " + field)
        if source in ("glimmer", "interrupted"):
            paired = r["first"] if source == "glimmer" else None
            require(token(r["first"]) and r["completion"] == paired and
                    r["first"] not in requests and r["match"] is True, label + ": no paired first call")
            requests.add(r["first"])
        else:
            require(all(r[k] is None for k in ("first", "completion", "match")), label + ": unexpected call")
        receipt = "shown" if r["channel"] == "desk" else "ack"
        require(r["delivery"] == receipt and r["review"] is True, label + ": delivery or review")
        totals[source] += 1
    missing = set(wanted) - seen
    require(not missing, f"missing {len(missing)} rows")
    return dict(totals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extra", type=Path, help="additional local synthetic cases")
    parser.add_argument("--receipts", type=Path, help="one isolated batch of anonymous JSONL")
    args = parser.parse_args()
    try:
        wanted = manifest([HERE / "cases.jsonl"] + ([args.extra] if args.extra else []))
        print("Expected by source:", dict(Counter(RULES[v][0] for v in wanted.values())))
        if args.receipts is None:
            print(f"Manifest only: {len(wanted)} checks. No inference or delivery tested.")
        else:
            print("Consistent records only:", check(wanted, records(args.receipts, ROW)))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
