"""Offline checks for the O01–O12 handoff. No model, ERP or network access."""

import argparse
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHANNELS = ("desk", "wecom")
TOOL = "orders.overview.v1"
OPTIONS = {
    "scope": {"visible", "A", "B"},
    "family": {"both", "sales", "purchase"},
    "day": {"today", "unspecified"},
    "filter": {"all", "not_shipped", "unfinished"},
    "view": {"count", "by_status"},
}


def require(ok, label):
    if not ok:
        raise ValueError(label)


def unique(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, "duplicate JSON key")
        out[key] = value
    return out


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)


def cases():
    rows = read(HERE / "orders.json")
    require(isinstance(rows, list) and len(rows) == 12, "need 12 cases")
    by_id = {}
    texts = set()
    for i, case in enumerate(rows, 1):
        key = f"O{i:02d}"
        require(type(case) is dict and set(case) == {"id", "text", "expected"}, key)
        require(case["id"] == key and type(case["text"]) is str and case["text"].strip(), key)
        texts.add(case["text"])
        spec = case["expected"]
        require(type(spec) is dict and spec.keys() == OPTIONS.keys(), key)
        for name, allowed in OPTIONS.items():
            require(type(spec[name]) is str and spec[name] in allowed, key)
        require((spec["day"] == "unspecified") == (key == "O12"), key)
        by_id[key] = spec
    require(len(texts) == 12, "duplicate question")
    return by_id


def check(receipts, by_id):
    """Only consistency of exported synthetic traces. This cannot attest a live run."""
    require(type(receipts) is list, "expected array")
    pending = {(k, c) for k in by_id for c in CHANNELS}
    refs = set()
    fields = {"id", "channel", "model_event", "model_plan", "decision",
              "applied", "tool", "writes", "sends"}
    for pos, item in enumerate(receipts, 1):
        label = f"row {pos}"
        require(type(item) is dict and set(item) == fields, label + " fields")
        key, channel = item["id"], item["channel"]
        require(type(key) is str and type(channel) is str and (key, channel) in pending,
                label + " duplicate/unknown scenario")
        pending.remove((key, channel))
        label = f"{key}/{channel}"
        ref = item["model_event"]
        require(type(ref) is str and re.fullmatch(r"M[0-9]{4,8}", ref) and ref not in refs,
                label + " missing/reused model event")
        refs.add(ref)
        for name in ("writes", "sends"):
            require(type(item[name]) is int and item[name] == 0, label + " side effect")
        plan = by_id[key]
        need_range = plan["day"] == "unspecified"
        require(item["model_plan"] == plan, label + " model plan")
        require(item["decision"] == ("ask_range" if need_range else "read"), label + " decision")
        require(item["tool"] == (None if need_range else TOOL), label + " tool")
        require(item["applied"] == (None if need_range else plan), label + " applied filters")
    require(not pending, "missing " + str(sorted(pending)))


def selftest(by_id):
    # Constructed in memory only. Never emit this fixture as a run.
    rows = []
    for key, plan in by_id.items():
        for channel in CHANNELS:
            ask = key == "O12"
            rows.append(dict(id=key, channel=channel, model_event=f"M{len(rows):04d}",
                             model_plan=plan, decision="ask_range" if ask else "read",
                             tool=None if ask else TOOL, applied=None if ask else plan,
                             writes=0, sends=0))
    check(rows, by_id)
    bad = [rows[:-1], rows + [rows[0]]]
    for index, patch in (
        (0, {"decision": "ask_document"}),
        (0, {"model_event": ""}),
        (1, {"model_event": rows[0]["model_event"]}),
        (0, {"model_plan": dict(by_id["O01"], identity="other")}),
        (6, {"applied": dict(by_id["O04"], scope="visible")}),
        (14, {"applied": dict(by_id["O08"], filter="unfinished")}),
        (22, {"tool": TOOL}),
        (0, {"sends": True}),
        (3, {"writes": 1}),
        (0, {"reply": "extra"}),
    ):
        trial = rows.copy()
        trial[index] = dict(rows[index], **patch)
        bad.append(trial)
    for idx, trial in enumerate(bad):
        try:
            check(trial, by_id)
        except ValueError:
            continue
        raise ValueError(f"missed negative test {idx}")
    print(f"Fixture checks only: 12 prompts, {len(bad)} invalid trace sets rejected. No live run.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipts", type=Path, help="local redacted JSON array for both channels")
    args = parser.parse_args()
    by_id = cases()
    if args.receipts is None:
        selftest(by_id)
    else:
        check(read(args.receipts), by_id)
        print("24 exported rows match the declared plans. Check engine logs and results separately.")


if __name__ == "__main__":
    main()
