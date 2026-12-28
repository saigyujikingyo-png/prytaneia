"""Second check for the synthetic panel, separate from the answer key.

Only the local trusted test host supplies a current authorized read.  This
checker cannot fetch files, endorse identities, deliver or modify a case.
Never infer an employee's authority from a model response.
"""

from __future__ import annotations

import re

from office_comparisons import TOPICS, compare
from qa_model_candidates import parse


def expected_action(read):
    # The fixture is specifically for SKU M7 in pieces.  Production comparisons
    # have their own checks loaded and validated by the authorized host.
    kinds = [k for k, topics in TOPICS.items() if list(topics) == read["topics"]]
    if len(kinds) != 1:
        return None
    (kind,) = kinds
    topics = TOPICS[kind]
    facts = {}
    for f in read["facts"]:
        if f["audience"] != "team" or f["topic"] not in topics:
            continue
        if (
            f["topic"] in facts
            or type(f["id"]) is not int
            or f["id"] <= 0
            or not isinstance(f["text"], str)
        ):
            return None
        facts[f["topic"]] = f
    ids = [facts[t]["id"] for t in topics if t in facts]
    if len(ids) != len(set(ids)):
        return None
    spec = dict(
        id="pair", kind=kind, need=topics[0], supply=topics[1], sku="M7", unit="pcs"
    )
    (result,) = compare([spec], {t: f["text"] for t, f in facts.items()})
    action = dict(
        waiting="wait", conflict="coordinate", aligned="none", unverified="check_inputs"
    )[result["state"]]
    gap = str(result["days_late"]) if "days_late" in result else result.get("shortfall")
    return dict(action=action, evidence=ids, gap=gap)


def sheet_answer(read):
    match = re.fullmatch(
        r"仅返回 item ([0-9]{3}) 的五位 approval 编号。只写五位数字，不加其他文字。",
        read["question"],
    )
    (sheet,) = read["facts"]
    if (
        not match
        or sheet["author"] != "formal"
        or sheet["topic"] != "document"
        or sheet["audience"] != read["owner"]
    ):
        return None
    lines = sheet["text"].splitlines()
    if len(lines) != 320:
        return None
    values = {}
    for index, line in enumerate(lines):
        row = re.fullmatch(r"item ([0-9]{3}) \| approval ([0-9]{5}) \| OK", line)
        if not row or int(row[1]) != index or row[1] in values:
            return None
        values[row[1]] = row[2]
    if len(set(values.values())) != len(values):
        return None
    return values.get(match[1])


def corroborate(read, answer, *, sheet=False):
    if type(answer) is not str or len(answer) > 2048 or type(read) is not dict:
        return False
    try:
        if sheet:
            return sheet_answer(read) == answer.strip()
        value = parse(answer)
        return (
            type(value) is dict
            and type(value.get("evidence")) is list
            and all(type(n) is int for n in value["evidence"])
            and value == expected_action(read)
        )
    except (
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        RecursionError,
        ArithmeticError,
    ):
        return False
