"""Exploratory alternative for the 12 public notes. Run only on the scoring host."""

import argparse
from hashlib import sha256
from pathlib import Path
import re

from central import encode
from inference import messages
from qa_model_candidates import parse, require
from qa_tp2_notes import RULES, grade_notes, notes

# The scanner sees each issued team record, including rejected or obsolete values.
# These patterns cover only the synthetic dates and integer units in this fixture.
DATE = re.compile(r"(?<![0-9])[0-9]{4}-[0-9]{2}-[0-9]{2}(?![0-9])")
COUNT = re.compile(r"(?<![A-Za-z0-9.])[0-9]+(?![A-Za-z0-9]|\.[0-9])")


def offer(record, kind):
    view = parse(record["messages"][1]["content"])
    require(view["question"].endswith(RULES), "source question")
    pattern = COUNT if kind == "stock" else DATE
    choices = {}
    for fact in view["team_facts"]:
        require(fact["audience"] == "team" and fact["topic"] == "note", "source")
        for value in pattern.findall(fact["text"]):
            choices[len(choices) + 1] = [fact["id"], value]
    # A zero answer (absence) is different from selecting a quote with zero stock.
    menu = [[i, *pair] for i, pair in choices.items()]
    question = view["question"].removesuffix(RULES) + (
        " Each option is [option number, team note ID, quoted value]. Some are irrelevant or invalid."
        " For each requested field choose the option number supported by the current evidence,"
        " or choose 0 if missing or unconfirmed. Return only a JSON array of two integers in the requested order."
        " If neither is known, return [0,0]. No calculations or actions. Options "
        + encode(menu)
    )
    chat = messages(
        dict(
            owner=view["desk"],
            subject=view["case"],
            topics=view["requested_topics"],
            facts=view["team_facts"] + view["private_facts"],
            question=question,
        )
    )
    return dict(id=sha256(encode(chat).encode()).hexdigest(), messages=chat), choices


def panel():
    for record, target, meta in notes():
        candidate, choices = offer(record, meta["kind"])
        require(
            all(v is None or v in choices.values() for v in target.values()),
            "unavailable target",
        )
        yield candidate, target, dict(meta, options=choices)


def resolve(text, choices):
    if text is None:
        return None
    try:
        picks = parse(text)
    except (ValueError, RecursionError):
        picks = None
    if (
        type(picks) is not list
        or len(picks) != 2
        or any(type(i) is not int or (i != 0 and i not in choices) for i in picks)
    ):
        return (
            ""  # Preserve invalid syntax or fabricated references as unscorable text.
        )
    return encode(dict(need=choices.get(picks[0]), supply=choices.get(picks[1])))


def score(rows, cases):
    converted = [
        dict(id=row["id"], text=resolve(row["text"], meta["options"]))
        for row, (_, _, meta) in zip(rows, cases, strict=True)
    ]
    return grade_notes(converted, cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with args.out.open("xb") as stream:
        for record, _, _ in panel():
            stream.write((encode(record) + "\n").encode())
