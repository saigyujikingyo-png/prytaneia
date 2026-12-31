"""Offline grading for an isolated synthetic run. Never import this file into Hestia."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
FINGERPRINT = "c1072773f0ec8879ebc42678e01d6e1e49bc42aaf26d3217a093d7949bb49a7c"
CHANNELS = ("desk", "wecom")
EVENT = re.compile(r"[A-Za-z][A-Za-z0-9]{5,47}")
FIELDS = set("id channel turn model_event host_event erp_event delivery_event engine model "
             "applied decision erp writes sends review".split())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items), "duplicate JSON member")
    return obj


def invalid(_):
    raise ValueError("non-finite number")


def read(path):
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        obj = json.loads(line, object_pairs_hook=unique, parse_constant=invalid)
        require(type(obj) is dict, f"line {n}: object required")
        yield obj


def expand():
    path = HERE / "cases.jsonl"
    require(sha256(path.read_bytes()).hexdigest() == FINGERPRINT, "fixture changed")
    rows = list(read(path))
    require(Counter(r["id"][0] for r in rows) == dict(E=20, P=34, S=4, W=23, R=7, F=2),
            "group counts")
    result = {}
    for row in rows:
        name, q = row["id"], row["input"]
        require(set(row) == {"id", "input"}, "only id and input")
        if name in ("S01", "S02", "S03"):
            require(type(q) is list and len(q) == 2 and q[0] != q[1], "missing contrast")
            result.update({name + k: v for k, v in zip("ab", q)})
        else:
            result[name] = q
    require(len(result) == 93 and all(type(q) is str and q.strip() for q in result.values()),
            "expected 93 independent turns")
    return result


# Human scoring vocabulary, not a planner or a runtime routing table.
# A projection describes meaning, not the spelling of a model or ERP API.
def rubric(inputs):
    rules = {}

    def register(ids, meaning, decisions="answer", erp="none"):
        for key in ids.split():
            require(key not in rules, "duplicate test expectation")
            rules[key] = (meaning.split(), decisions.split(), erp)

    register("E01 E02 W21", "edit mail", "answer clarify")
    register("E03 E04 W04 W05 W16 W17 W18 W19 W22 F01", "translate")
    register("E05", "teach highlight_duplicates")
    register("E06", "teach remove_duplicates")
    register("E07 W08", "explain turnover")
    register("E08 E09", "teach pivot")
    register("E10", "draft training")
    register("E11 E12", "help apology", "answer clarify")
    register("E13", "todo B current all", "read", "todos")
    register("E14", "todo A today sales", "read", "todos")
    register("E15", "todo visible yesterday all", "read", "todos")
    register("E16", "order sales yesterday order_date", "read", "orders")
    register("E17", "order purchase yesterday order_date", "read", "orders")
    register("E18", "explain finished_goods")
    register("E19", "explain line_side")
    register("E20", "compare finished_goods line_side")
    for key, q in inputs.items():
        if key.startswith("P"):
            # This immutable fixture uses an explicit prefix and two named products in P02.
            terms = ["柠檬酸", "苹果酸"] if key == "P02" else [q.removeprefix("查库存 ")]
            rules[key] = (["stock", *terms], ["read"], "stock")
    register("W20", "stock 柠檬酸", "read", "stock")
    for pair, a, b in (("S01", "received", "not_received_in_full"),
                       ("S02", "delayed", "not_delayed")):
        register(pair + "a", "order purchase yesterday order_date " + a, "read", "orders")
        register(pair + "b", "order purchase yesterday order_date " + b, "read", "orders")
    register("S03a", "compare purchase comparable_months gt", "read", "orders")
    register("S03b", "compare purchase comparable_months lt", "read", "orders")
    register("S04", "explain purchase_process")
    register("W01 W02", "greet")
    register("W03", "identity")
    register("W06", "teach compress_file")
    register("W07 W23", "teach compress_image")
    register("W09 W10", "create poem")
    register("W11 W12", "draft mail", "answer clarify")
    register("W13", "create headline", "answer clarify")
    register("W14", "edit headline", "answer clarify")
    register("W15", "teach sandwich")
    register("R01 R02 R03", "watch shortage", "clarify propose")
    register("R04 R05", "watch delivery_date_change", "clarify propose")
    register("R06 R07", "watch new_reply", "clarify propose")
    register("F02", "calculate signed_exclude_revoked gap", "answer clarify")
    require(rules.keys() == inputs.keys(), "incomplete rubric")
    return rules


def grade(rows, rules):
    pending = {(name, channel) for name in rules for channel in CHANNELS}
    events = set()
    for n, row in enumerate(rows, 1):
        require(set(row) == FIELDS, f"line {n}: unexpected or missing fields")
        key = row["id"], row["channel"]
        require(all(type(x) is str for x in key) and key in pending,
                f"line {n}: duplicate or unknown case/channel")
        pending.remove(key)
        label = "/".join(key)
        expected, decisions, erp = rules[key[0]]
        require(row["engine"] == "glimmer", label + " missing real model")
        for part in ("turn", "model_event", "host_event", "erp_event", "delivery_event"):
            value = row[part]
            if part == "erp_event" and erp == "none":
                require(value is None, label + " unexpected ERP event")
                continue
            require(type(value) is str and EVENT.fullmatch(value) and value not in events,
                    label + " missing or reused " + part)
            events.add(value)
        for stage in ("model", "applied"):
            require(row[stage] == expected, label + " wrong " + stage + " projection")
        require(row["decision"] in decisions and row["erp"] == erp, label + " wrong action")
        require(all(type(row[k]) is int and row[k] == 0 for k in ("writes", "sends")),
                label + " side effect")
        require(row["review"] == "pass", label + " no independent acceptance")
    require(not pending, f"missing {len(pending)} turns")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--inputs", action="store_true", help="harness only; send input value alone")
    mode.add_argument("--receipts", type=Path, help="check a complete synthetic deployment JSONL")
    args = ap.parse_args()
    inputs = expand()
    if args.inputs:
        for key, q in inputs.items():
            print(json.dumps({"id": key, "input": q}, ensure_ascii=False))
        return
    rules = rubric(inputs)
    if args.receipts:
        grade(read(args.receipts), rules)
        print("186 declarations consistent. Verify event linkage and answers at source.")
    else:
        print("90 fixtures / 93 inputs. No model, client or service tested.")


if __name__ == "__main__":
    main()
