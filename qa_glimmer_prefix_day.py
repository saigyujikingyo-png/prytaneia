"""Offline paired inputs for PR #33. No model, network, ERP or real identities.

Only the answer step is counted. The simulated read is setup, not a measured
Glimmer call. Character counts are NOT token counts, KV hits or timings.
"""

from collections import Counter
import json
from os.path import commonprefix

from inference import data_json
from office_codex import Evidence, _format
from office_hestia import instructions


# Per synthetic company: time, kind, number of groups, group size.
PLAN = (
    ("08:15", "morning", 5, 3),
    ("09:05", "delivery", 6, 3),
    ("09:40", "sheet", 5, 2),
    ("10:26", "expense", 5, 1),
    ("11:35", "sample", 5, 3),
    ("13:30", "supply", 10, 2),
    ("14:15", "delivery", 6, 3),
    ("15:40", "expense", 4, 1),
    ("16:50", "morning", 5, 3),
)
ROLES = (
    ("销售", "外贸", "仓库", "采购", "财务"),
    ("生产", "设备", "仓库", "品控", "研发"),
)
EXPECTED = dict(morning=60, delivery=72, supply=40, sample=30, sheet=20, expense=18)


def material(kind, group):
    """Return an input and an independent answer key for this synthetic group."""
    if kind == "sheet":
        lines = [f"{i:03d}={group * 400 + i}" for i in range(1, 321)]
        keys = [(f"第{i:03d}行对应的值", str(group * 400 + i)) for i in (163, 164)]
        return "\n".join(lines), keys
    if kind == "expense":
        return "个人垫付水管。商品75元，优惠8元，运费2元。未取得财务回执。", [
            ("财务收件状态，无法确定时只回待核实", "待核实")
        ]
    if kind == "delivery":
        return "抗潮苹果酸。订单800 kg，已放行680 kg，待检240 kg。", [
            ("已放行数量，单位kg，只回数字", "680"),
            ("待检数量，单位kg，只回数字", "240"),
            ("订单数量，单位kg，只回数字", "800"),
        ]
    if kind == "supply":
        return "抛光剂包装桶。已到18件，另有6件在途。", [
            ("已到件数，只回数字", "18"), ("在途件数，只回数字", "6")
        ]
    if kind == "sample":
        return "耐潮样品批号A04，余量180 g，客户要求200 g。", [
            ("批号", "A04"), ("余量克数，只回数字", "180"), ("客户要求克数，只回数字", "200")
        ]
    if kind == "morning":
        return "共同事项清单。待核2项，待复1项，已关闭0项。", [
            ("待核项数，只回数字", "2"), ("待复项数，只回数字", "1"), ("已关闭项数，只回数字", "0")
        ]
    raise ValueError(kind)


def pairs():
    """Yield harness metadata, original view and candidate view. Keep metadata out of prompts."""
    for company, roles in enumerate(ROLES):
        cursor = group = 0
        for at, kind, count, size in PLAN:
            for _ in range(count):
                group += 1
                text, keys = material(kind, group)
                # Same bytes in both companies deliberately test domain separation.
                scope = (company, group)
                for position in range(size):
                    desk = cursor % len(roles)
                    cursor += 1
                    question, gold = keys[position]
                    fact = dict(topic="document", text=f"合成记录 {group:03d}\n{text}")
                    turn = Evidence(dict(question=f"请只返回{question}。", topics=["document"],
                                         facts=[fact]))
                    _, first = turn.prompt()
                    assert first["evidence"] == [] and "available" in first
                    turn.perform(turn.propose('{"read":[1]}'))
                    system, original = turn.prompt()
                    public = kind != "expense"
                    # All evidence here is synthetic and either entirely common to
                    # this group or entirely private. Never infer grants from a kind.
                    candidate = dict(original)
                    if public:
                        candidate = {"evidence": original["evidence"]}
                        candidate.update((k, v) for k, v in original.items()
                                         if k not in ("evidence", "question"))
                        candidate["question"] = original["question"]
                    assert instructions(candidate) == system
                    assert _format(candidate) == _format(original)
                    assert json.loads(data_json(candidate)) == json.loads(data_json(original))
                    assert list(original)[0] == "question"
                    if not public:
                        assert data_json(candidate) == data_json(original)
                    meta = dict(at=at, scope=scope, desk=(company, desk), role=roles[desk],
                                kind=kind, gold=gold, public=public, position=position)
                    yield meta, original, candidate


def check():
    rows = list(pairs())
    assert Counter(m["kind"] for m, _, _ in rows) == EXPECTED
    assert sorted(Counter(m["desk"] for m, _, _ in rows).values()) == [24] * 10
    groups = {}
    observed = Counter()
    by_kind = {}
    for meta, old, new in rows:
        if not meta["public"]:
            continue
        old_json, new_json = data_json(old), data_json(new)
        desk = meta["desk"]
        key = meta["scope"]
        if not meta["position"]:
            groups[key] = desk, old_json, new_json
            continue
        peer, a, b = groups[key]
        assert desk != peer and desk[0] == peer[0]
        assert old["question"] != json.loads(a)["question"]
        before = len(commonprefix([old_json, a]))
        after = len(commonprefix([new_json, b]))
        bucket = by_kind.setdefault(meta["kind"], Counter())
        bucket["n"] += 1
        bucket["before"] += before
        bucket["after"] += after
        observed["comparisons"] += 1
        observed["longer"] += int(after > before)
        observed["before_user_json_chars"] += before
        observed["after_user_json_chars"] += after
    assert observed["comparisons"] == observed["longer"] == 138
    return dict(answer_views=len(rows), desks=10, private_unchanged=18, by_kind=by_kind, **observed)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so assertions are active")
    print(json.dumps(check(), sort_keys=True))
