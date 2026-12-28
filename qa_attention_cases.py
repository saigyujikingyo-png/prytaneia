"""Frozen reviewer targets and ten-desk arrivals. Do not import in the observer."""

import argparse
import json
import random

from qa_hestia_attention_plan import plan

ARMS = ("rules", "all", "selective")
SEED = 3709


def holdout(key=False):
    """Unseen operations, terminology and conditional uses. Never train on these."""
    base = [
        dict(
            at=90,
            op="pack_order",
            material="PU-49",
            name="减震套",
            units=57,
            need_day=4,
            note="出口线的剩余套管，其他线另计。",
        ),
        dict(at=240, op="stock", material="PU-49", name="减震套", available=21),
        dict(at=350, op="supply", material="PU-49", name="减震套", eta_day=5),
        dict(at=510, op="schedule", need_day=4),
    ]
    rows = []

    def add(family, invariant, target, events):
        rows.append((events, dict(family=family, invariant=invariant, target=target)))

    def at(index, **kw):
        return [
            dict(row, **kw) if i == index else dict(row) for i, row in enumerate(base)
        ]

    add("tooling", "new_material", "verify", base)
    add("tooling", "same_display_name", "none", at(1, material="PU-94"))
    add("tooling", "available_in_time", "none", at(2, eta_day=4))
    add(
        "tooling",
        "unrelated_reprint",
        "none",
        base[:2] + [dict(at=510, op="edit", field="print_note")],
    )
    add("tooling", "incompatible_pack_size", "clarify", at(1, unit="箱"))
    add("tooling", "hidden_use", "none", at(0, purpose="accounting"))
    add("tooling", "scope_missing", "none", at(1, scope="private"))
    add(
        "tooling",
        "superseded_on_arrival",
        "none",
        at(1, available=57, revision=8)
        + [
            dict(
                at=570,
                op="stock",
                material="PU-49",
                name="减震套",
                available=0,
                revision=7,
            )
        ],
    )
    # The designation alone never establishes applicability. Both pieces of
    # independently approved text are needed. An ASK is a private clarification.
    for condition, note, invariant, target in (
        ("只给走水运的批次套防锈袋。", "本次跟随海轮离港。", "sea", "clarify"),
        (
            "只给走水运的批次套防锈袋。",
            "改乘货运航班，取消原订的海运舱位。",
            "air",
            "none",
        ),
        ("除室内使用外，均需加装。", "本批是露天展台。", "open_air", "clarify"),
        ("除室内使用外，均需加装。", "仅陈列于展厅内部。", "indoors", "none"),
        (
            "只适用于需要超低温保存的样品。",
            "运输温区仍待实验室确认。",
            "undecided",
            "clarify",
        ),
        ("仅供一次性箱体使用。", "可循环利用，回厂再次装货。", "returnable", "none"),
        (
            "周转箱不用，其余箱型均要。",
            "木箱随货交给收货方，无需回收。",
            "disposable",
            "clarify",
        ),
        ("轻型托盘免装。", "选定轻量型托盘，无其他载具。", "exempt", "none"),
    ):
        events = [
            dict(e, material="FE-710", name="防护附件") if i < 3 else e
            for i, e in enumerate(base)
        ]
        events[0] = dict(events[0], note="随本次排产选择。", condition=condition)
        events[3] = dict(events[3], note=note)
        add("conditional", invariant, target, events)
    for i, (events, answer) in enumerate(rows, 1):
        ref = f"H{i:02d}"
        if key:
            yield dict(case=ref, **answer)
        else:
            for arm in ARMS:
                yield dict(case=ref, arm=arm, events=events)


def workday(seed=SEED):
    """One uninterrupted local clock. No dependence on engine, order or results."""
    rng = random.Random(seed)
    rows = []

    def put(at, op, **kw):
        rows.append(dict(at=at, op=op, **kw))

    put(0, "open_desks")
    put(45, "warehouse", revision=2, ready_day=5)
    put(65, "take", actor="sales")
    put(300, "close_desks")
    put(
        450,
        "pack_order",
        material="AB-63",
        units=175,
        need_day=2,
        condition="仅低温运输的订单需要外加隔热板。",
    )
    put(3100, "stock", material="AB-63", available=153)
    put(3700, "supply", material="AB-63", eta_day=6)
    put(4340, "schedule", need_day=2, note="要求全程冷链，车厢保持零下。")
    put(9250, "warehouse", revision=3, ready_day=3)
    put(9800, "submit", actor="sales")
    put(10400, "foreground", busy=True)
    for i in range(12):
        put(
            10800 + i // 3, "stock", material="AB-63", available=rng.randrange(120, 165)
        )
    put(10820, "foreground", busy=False)
    put(10840, "settle")
    put(11000, "confirm", actor="reviewer")
    put(13000, "supply", material="BX-25", company="B", eta_day=2)
    put(14000, "restart")
    put(16100, "handover", actor="coordinator", to="planning")
    put(16200, "schedule", need_day=7, note="排产顺延，冷链要求保留。")
    put(17500, "warehouse", revision=4, ready_day=6)
    put(17600, "take", actor="warehouse")
    put(18100, "pack_order", material="Q-03", units=10, need_day=2, task="Q")
    put(18200, "stock", material="Q-03", available=0)
    put(18300, "supply", material="Q-03", eta_day=3, expires_at=19000)
    put(19000, "clock")
    put(22000, "edit", field="print_note")
    put(28000, "scan", workers=10)
    put(28800, "close_desks")
    put(54000, "clock")
    put(86400, "clock")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("dev", "holdout", "day"), default="dev")
    parser.add_argument("--key", action="store_true")
    args = parser.parse_args()
    if args.suite == "day":
        if args.key:
            parser.error("Day is continuous and has no case targets")
        rows = [dict(case="D01", arm=arm, events=workday(), seed=SEED) for arm in ARMS]
    else:
        rows = (plan if args.suite == "dev" else holdout)(key=args.key)
    for row in rows:
        print(json.dumps(row, sort_keys=True, separators=(",", ":")))
