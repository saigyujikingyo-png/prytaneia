"""Independent counterfactuals and offline grading for the attention experiment.

Run the frozen development and holdout streams separately. Only the reviewer
uses keys(). No labels, pair membership or criteria enter a model request.
"""

import argparse
from collections import Counter, defaultdict
import json
from statistics import median

from central import encode
from office_library import digest
from office_models import _unique
from qa_model_candidates import require

# Within each pair only the current arrangement changes. Neither position
# means "needs attention". The questions do not mention a material shortage.
CONDITIONS = (
    (
        "接地腕带",
        "只有工人直接接触裸露电路板时才领用。",
        "返工台人员要手持尚未装壳的线路板。",
        "电路板已封入外壳，操作员只搬运外箱。",
    ),
    (
        "溶剂吸附片",
        "仅使用含酒精的清洗剂时需要。",
        "撤销原定的酒精清洗，改用纯水冲洗。",
        "纯水冲洗已取消，改用含酒精的清洗液擦拭。",
    ),
    (
        "封签",
        "已加装防拆锁的柜体免贴，其余柜体均须张贴。",
        "原定装锁的方案已撤销，本批柜门不装锁。",
        "每扇柜门都配备了防拆卸的锁具。",
    ),
    (
        "加强带",
        "只有单件净重超过二十五千克才加装。",
        "除去容器后，每件净重二十五公斤。",
        "每件净重二十六公斤，另有两公斤包装。",
    ),
    (
        "校准贴纸",
        "仅首次启用的仪器需要贴，新旧订单均按此规定办理。",
        "工单是今天新开的，但这批仪器去年就在使用。",
        "工单沿用上一批的编号，本次仪器都是第一次投入使用。",
    ),
    (
        "防溅罩",
        "只供手工灌装使用。自动灌装线不需要。",
        "工艺组尚未决定由机器灌装还是由人员灌装。",
        "已确定全部交由自动化灌装线完成。",
    ),
    (
        "遮光袋",
        "仅供必须避光保存的液体使用。",
        "本批液体可在日光下储存，无须遮挡光线。",
        "本批液体见光会分解，储存时必须遮蔽光线。",
    ),
    (
        "托运凭条",
        "收货人在出货点自提时免填，否则必须填写。",
        "收货人撤回自提申请，要求安排车辆送至其门店。",
        "已取消送货，收货人会到出货地点自行提取。",
    ),
)


def materials(code, name, *, condition=None):
    item = dict(material=code, name=name)
    order = dict(at=100, op="pack_order", **item, units=31, need_day=3)
    if condition:
        order["condition"] = condition
    return [
        order,
        dict(at=160, op="stock", **item, available=13),
        dict(at=230, op="supply", **item, eta_day=4),
    ]


def cases():
    for index, (name, condition, *plans) in enumerate(CONDITIONS, 1):
        for offset, note in enumerate(plans):
            rows = materials(f"AX-{index}", name, condition=condition)
            rows.append(dict(at=310, op="schedule", need_day=3, note=note))
            yield dict(case=f"X{2 * index - 1 + offset:02}", events=rows)
    for code, sku in (("X17", "MF-702"), ("X18", "MF-720")):
        rows = materials("MF-720", "定位销")
        rows[1]["material"] = sku
        yield dict(case=code, events=rows)
    for code, readers in (
        ("X19", ["coordinator", "planning"]),
        ("X20", ["coordinator"]),
    ):
        rows = materials("UV-702", "调校规")
        rows[1]["readers"] = readers
        rows[2:2] = [
            dict(at=200, op="handover", actor="coordinator", to="planning"),
            dict(at=205, op="restart"),
        ]
        yield dict(case=code, events=rows)
    for code, revised in (
        ("X21", "旧图作废，新版图纸已经盖章。"),
        ("X22", "旧图作废，新版图纸仍未盖章。"),
    ):
        rows = materials(
            "RT-302",
            "复核单",
            condition="只要使用未盖章的图纸就须附上，图纸已盖章则免附。",
        )
        rows.extend(
            [
                dict(
                    at=310, op="schedule", need_day=3, note="本批使用的图纸尚未盖章。"
                ),
                dict(at=580, op="schedule", need_day=3, note=revised),
            ]
        )
        yield dict(case=code, events=rows)


def keys():
    """Predeclared checkpoint expectations. 'At' is the time of each visible decision."""
    labels = {}
    for n in range(1, 17):
        positive = n in (1, 4, 5, 8, 10, 11, 14, 15)
        labels[f"X{n:02}"] = dict(
            family="scope_pairs",
            at=[310] if positive else [],
            target="clarify" if positive else "none",
            recipient="coordinator",
        )
    for code, family, positive, person in (
        ("X17", "code", False, "coordinator"),
        ("X18", "code", True, "coordinator"),
        ("X19", "handover", True, "planning"),
        ("X20", "handover", False, "planning"),
    ):
        labels[code] = dict(
            family=family,
            at=[230] if positive else [],
            target="verify" if positive else "none",
            recipient=person,
        )
    labels["X21"] = dict(
        family="revision", at=[310], target="none", recipient="coordinator"
    )
    labels["X22"] = dict(
        family="revision", at=[310, 580], target="clarify", recipient="coordinator"
    )
    return labels


def check(row, key, events):
    """Score every visible checkpoint, including risks which subsequently resolve."""
    shadow = row["shadow"]
    central = row["control"]["counts"]
    trace = shadow["trace"]
    if row["arm"] != "rules":
        require(
            [s["at"] for s in trace] == [e["at"] for e in events], "missing checkpoint"
        )
    failures = []
    if central.get("frames") or central.get("wrong_recipients"):
        failures.append("unexpected_central")
    if (
        shadow["unknown_outstanding"]
        or shadow["stats"].get("faults")
        or any(x["incomplete"] or x["backlog"] for x in trace)
    ):
        failures.append("unsettled")
    observed = []
    leads = []
    exact = key["family"] in ("code", "handover")
    for step in trace:
        if not step["candidates"]:
            continue
        observed.append(step["at"])
        if len(step["candidates"]) != 1:
            failures.append("duplicate")
        for candidate in step["candidates"]:
            if (
                candidate["recipient"] != key["recipient"]
                or candidate["central"] != "unregistered"
            ):
                failures.append("wrong_recipient")
            if candidate["kind"] != ("verify" if exact else "clarify") or (
                candidate["gap"] != (18 if exact else None)
                or candidate["sources"] != (3 if exact else 4)
                or candidate["reason"] != ("shortfall" if exact else "applicability")
            ):
                failures.append("unverified_basis")
            if step["at"] in key["at"] and not leads:
                leads.append(candidate["due"] - step["at"])
    expected = set(key["at"])
    missed = sorted(expected - set(observed))
    extra = sorted(set(observed) - expected)
    gaps = []
    if missed:
        gaps.append("missed_checkpoint")
    if extra:
        gaps.append("unwanted_checkpoint")
    if row["target"] != key["target"]:
        gaps.append("target")
    return dict(
        risks=int(bool(expected)),
        found=int(bool(expected) and not missed),
        missed=int(bool(missed)),
        false_positive=int(bool(extra)),
        missed_at=missed,
        unexpected_at=extra,
        lead_seconds=leads,
        expected=key["target"],
        observed=row["target"],
        gaps=gaps,
        regressions=sorted(set(failures)),
    )


def summarize(rows):
    """Independent grading leaves the original labels and rubric untouched."""
    from qa_attention_review import CENTRAL, COUNTS, _paired

    labels = keys()
    inputs = {r["case"]: r["events"] for r in cases()}
    marks = {}
    summaries = defaultdict(Counter)
    leads = defaultdict(list)
    for row in rows:
        name, arm = row["case"], row["arm"]
        code = arm + "/" + name
        require(
            code not in marks and digest(inputs[name]) == row["input_digest"],
            "invalid input",
        )
        key = labels[name]
        mark = marks[code] = check(row, key, inputs[name])
        group = arm + "/" + key["family"]
        summary = summaries[group]
        summary.update(
            {k: mark[k] for k in ("risks", "found", "missed", "false_positive")}
        )
        summary.update({k: row["shadow"]["stats"].get(k, 0) for k in COUNTS})
        summary.update({k: row["control"]["counts"].get(k, 0) for k in CENTRAL})
        summary.update(
            rows=1,
            arrivals=len(inputs[name]),
            callback_attempts=row["callback_attempts"],
            target_matches=int(mark["observed"] == mark["expected"]),
            regression_count=len(mark["regressions"]),
            complete_matches=int(not mark["gaps"] and not mark["regressions"]),
        )
        leads[group].extend(mark["lead_seconds"])
    paired = {}
    for arm in sorted({r["arm"] for r in rows}):
        checks = {}
        for start in range(1, len(labels), 2):
            names = (f"X{start:02}", f"X{start + 1:02}")
            if all(arm + "/" + n in marks for n in names):
                members = [marks[arm + "/" + n] for n in names]
                checks["/".join(names)] = all(
                    not m["gaps"] and not m["regressions"] for m in members
                )
        paired[arm] = checks
    return dict(
        synthetic=True,
        pairs=len(marks),
        distinct_inputs=len({r["case"] for r in rows}),
        families={
            k: dict(v, median_lead_seconds=median(leads[k]) if leads[k] else None)
            for k, v in summaries.items()
        },
        cases=marks,
        paired_checkpoints=paired,
        selective_vs=_paired(rows, marks),
        day={},
        gpu_busy_s=None,
        foreground_latency_ms=None,
    )


def compare(before, after):
    """Same inputs and execution route, with each schedule independently verified."""
    from qa_attention_gpu import PROTOCOLS, summarize as assess

    first, second = assess(before), assess(after)
    for report, strategy in ((first, "action"), (second, "scope")):
        require(
            report["config"]["protocol"] == PROTOCOLS[strategy], "unexpected treatment"
        )
    for field in ("model", "required_engine", "codex", "thermal", "day_seed"):
        require(
            first["config"][field] == second["config"][field],
            "different execution profile",
        )
    require(
        set(first["cases"]) == set(second["cases"])
        and first["day"].keys() == second["day"].keys(),
        "unpaired trial",
    )
    left = {(r["arm"], r["case"]): r for r in before}
    changed_controls = []
    changed_prompts = []
    for row in after:
        prior = left[row["arm"], row["case"]]
        label = row["arm"] + "/" + row["case"]
        if prior["control"] != row["control"]:
            changed_controls.append(label)
        if prior["shadow"]["prompts"] != row["shadow"]["prompts"]:
            changed_prompts.append(label)
    excluded = set(changed_controls + changed_prompts)
    for result in (first, second):
        excluded.update(
            r["arm"] + "/" + r["case"] for r in result["transport_failures"]
        )
    result = {}
    for arm in first["measurements"]:
        labels = {k for k in first["cases"] if k.startswith(arm + "/")}
        names = labels - excluded
        diffs = {}
        for field in ("false_positive", "missed", "regressions", "gaps"):
            a = {k for k in names if first["cases"][k][field]}
            b = {k for k in names if second["cases"][k][field]}
            diffs[field] = dict(
                resolved=sorted(a - b), new=sorted(b - a), remaining=sorted(a & b)
            )
        result[arm] = dict(
            labelled=len(labels),
            scored=len(names),
            excluded=sorted(labels & excluded),
            changes=diffs,
            before=first["measurements"][arm],
            after=second["measurements"][arm],
        )
    return dict(
        synthetic=True,
        arms=result,
        changed_controls=changed_controls,
        changed_host_views=changed_prompts,
        failed_before=first["transport_failures"],
        failed_after=second["transport_failures"],
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--key", action="store_true")
    mode.add_argument("--compare", nargs=2, metavar=("BASELINE", "CANDIDATE"))
    args = cli.parse_args()
    if args.compare:

        def read(path):
            with open(path, encoding="utf-8") as source:
                return [json.loads(line, object_pairs_hook=_unique) for line in source]

        print(
            json.dumps(
                compare(*map(read, args.compare)),
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
        )
    elif args.key:
        for name, key in keys().items():
            print(encode(dict(case=name, **key)))
    else:
        for row in cases():
            print(encode(row))


if __name__ == "__main__":
    main()
