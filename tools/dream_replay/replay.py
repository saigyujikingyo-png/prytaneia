"""A/B driver with a local callback. The CLI uses a script, not a live model."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.quiet_replay import synthetic_supply
from .dream import Episode, Notebook


EPISODE = Episode(
    "synthetic-editor", "synthetic-project", sha256(b"synthetic-paper").hexdigest(),
    "grant-1", date(2027, 1, 1),
    (("s1", "上午两项备料各报了 60 kg，当时同一料池可用 80 kg。"),
     ("s2", "傍晚有人说第二项可能改版，明早需以有效需求为准。"),
     ("s3", "另有补货的口头消息，没有可用时点。")),
)
TODAY = EPISODE.day + timedelta(days=1)
TICK = int(datetime(2027, 1, 2, 8, tzinfo=timezone(timedelta(hours=8))).timestamp())


def fixture(case):
    return synthetic_supply.make(EPISODE.actor, EPISODE.project, EPISODE.ref, lambda: TICK,
                                 dict, case=case)


def scripted(messages, schema, current):
    """A known path to test the handoff. Never use as fallback in the model arm."""
    if "oneOf" in schema:
        return json.dumps({"protocol": "review/1", "op": "propose", "notes": [{
            "kind": "open_question", "statement": "明早的备料还有缺口吗？",
            "limits": "计划可能改版，补货时点未确定。", "support": ["s1"], "counter": ["s2", "s3"],
        }]})
    if "decision" in schema["properties"]:
        return '{"decision":"keep"}'
    packet = json.loads(messages[-1]["content"])
    step = next(iter(packet["tools"]), "verify")
    return json.dumps({"question": "备料是否存在缺口？", "test": "按当前全部依据复核",
                       "action": step})


def run(complete, *, idle):
    """Use a fresh database, one night, then independent counterfactual mornings."""
    events = []
    night_calls = 0

    def counted(*args):
        nonlocal night_calls
        night_calls += 1
        return complete(*args)

    def permitted(episode):
        return episode == EPISODE

    with TemporaryDirectory() as directory:
        path = Path(directory) / "rehearsal.db"
        book = Notebook(path)
        try:
            night = book.review(EPISODE, counted, permitted=permitted, idle=idle)
        finally:
            book.close()

        book = Notebook(path)
        try:
            for index, case in enumerate(synthetic_supply.CASES):
                for hint in ((False, True) if index % 2 == 0 else (True, False)):
                    provider, source = fixture(case)
                    result = book.morning(EPISODE, provider, complete, today=TODAY,
                                          permitted=permitted, idle=idle, use_hint=hint)
                    events.append(dict(case=case, hint=hint, reads=source.calls, **result))
        finally:
            book.close()
    return {"synthetic": True, "night": night, "night_calls": night_calls, "rows": events}


if __name__ == "__main__":
    report = run(scripted, idle=lambda: True)
    print(json.dumps({"adapter": "scripted", **report}, ensure_ascii=False, indent=2))
