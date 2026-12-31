"""Offline layout comparison. Default answers come from a scripted adapter, not an LLM."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
import json
from math import ceil, isfinite
from pathlib import Path
import sys
from threading import Barrier
import time

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import office_effort as effort
import office_view_choice as views


@dataclass(frozen=True)
class Case:
    tag: str
    topic: str
    group: str
    phrase: str
    expected: str
    missing: tuple = ()


# The synthetic host supplies missing scope. No language model infers or fills it.
_CORPUS = {
    "stock": (
        ("可用量画图给我", "chart/available"),
        ("拿表格看账面余额", "table/balance"),
        ("可用量放在表格里", "table/available"),
        ("用图帮我瞧瞧出货余地", "chart/available"),
        ("画个图，我想知道账上记了多少", "chart/balance"),
        ("库存这块随便看看", "original"),
        ("可用量画图，哪家公司还没定", "clarify/company", "company"),
        ("这份库存看哪个仓来着", "clarify/warehouse", "warehouse"),
        ("品类定了，包装还不确定", "clarify/specification", "specification"),
        ("在库存里给我未到货量图", "original"),
        ("只要图，也只要表格", "original"),
        ("库存和未收货合成一种口径吧", "clarify/metric", "metric"),
    ),
    "transit": (
        ("采购未到货量画个图", "chart/outstanding"),
        ("还没登记到货的列成表格", "table/outstanding"),
        ("采购跟踪给张图就好", "chart/outstanding"),
        ("采购欠的货让我一眼对比出来", "chart/outstanding"),
        ("采购这边我想一条条核对", "table/outstanding"),
        ("未到货这份怎么展示都行", "original"),
        ("没说哪家公司，帮我查下在途", "clarify/company", "company"),
        ("哪笔采购单还没确定", "clarify/document", "document"),
        ("看看未到货量，品类待定", "clarify/item", "item"),
        ("采购在途给我发货可用量图", "original"),
        ("采购只看图，同时只看表格", "original"),
        ("在途和账面算一个数", "clarify/metric", "metric"),
    ),
    "production": (
        ("看看生产进度图", "chart/state"),
        ("工单进展列个表格吧", "table/state"),
        ("把各生产阶段画成图", "chart/state"),
        ("我想一眼对比各工单的进展", "chart/state"),
        ("让我一条条核对生产情况", "table/state"),
        ("生产这块有什么就看什么", "original"),
        ("哪家公司的工单我再想想", "clarify/company", "company"),
        ("进展给我做图，工单还没定", "clarify/document", "document"),
        ("看生产情况，品种没定下来", "clarify/item", "item"),
        ("生产进度里画账面余额图", "original"),
        ("进度只留表格，也只留图", "original"),
        ("进展和可发量当同一个数算", "clarify/metric", "metric"),
    ),
    "status": (
        ("单据状态做个表格", "table/state"),
        ("这批单子现在到哪了，给我图", "chart/state"),
        ("当前状态用表格列出来吧", "table/state"),
        ("想一眼对比单子各到了哪", "chart/state"),
        ("我要一条条核对这批单子", "table/state"),
        ("随便排一下单据吧", "original"),
        ("公司还没选，先看看单据", "clarify/company", "company"),
        ("我忘记具体哪张单了", "clarify/document", "document"),
        ("单号和公司都没定", "clarify/company/document", "company", "document"),
        ("单据状态拿未到货量画图", "original"),
        ("单子只要表格，同时只想要图", "original"),
        ("单据状态和库存做同一个指标", "clarify/metric", "metric"),
    ),
}
CASES = tuple(
    Case(f"{topic}-{i+1:02}", topic, ("explicit", "ambiguous", "missing", "conflict")[i//3],
         text, expected, tuple(scope))
    for topic, group in _CORPUS.items()
    for i, (text, expected, *scope) in enumerate(group)
)
ORDERS = ("ABC", "BCA", "CAB")


def display(text):
    """Small synthetic display lexicon only. It cannot perform intent or scope resolution."""
    def match(items, default):
        values = {value for key, value in items if key in text}
        return next(iter(values)) if len(values) == 1 else "conflict" if values else default
    return views.Display(
        match((("图", "chart"), ("表格", "table")), "auto"),
        match((("未到货量", "outstanding"), ("账面余额", "balance"), ("可用量", "available"),
               ("状态", "state"), ("进展", "state"), ("生产阶段", "state")), "auto"),
        match((("一眼对比", "compare"), ("一条条", "detail"), ("出货余地", "dispatch"),
               ("账上记了多少", "ledger")), "none"),
    )


@dataclass(frozen=True)
class Sample:
    """Counters from the isolated adapter only. No estimates from text lengths."""
    raw: str
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    completion_tokens: int | None = None
    visible_tokens: int | None = None
    reasoning_tokens: int | None = None
    prefill_ms: float | None = None
    ttft_ms: float | None = None
    gpu_peak_mib: float | None = None

    def counters(self):
        out = {}
        for item in fields(self):
            key, value = item.name, getattr(self, item.name)
            if key == "raw":
                continue
            if value is not None and (type(value) not in (int, float) or not isfinite(value)
                                      or value < 0 or (key.endswith("_tokens") and type(value) is not int)):
                raise ValueError("invalid metering")
            out[key] = value
        if self.cached_tokens is not None and self.prompt_tokens is not None and self.cached_tokens > self.prompt_tokens:
            raise ValueError("cache count exceeds input")
        if self.completion_tokens is not None and (self.visible_tokens or 0) + (self.reasoning_tokens or 0) > self.completion_tokens:
            raise ValueError("inconsistent generation counters")
        return out


def scripted(prompt):
    """Transport stub exercising the protocol. No question IDs or labels supplied."""
    if len(prompt.choices) == 1:
        return Sample(prompt.allowed[1])
    signals = {"快速对比整体差异": "chart", "方便一条条核对": "table",
               "先看出货余地": "available", "先看账上记了多少": "balance"}
    matches = [i for i, pair in enumerate(prompt.choices, 1) if signals.get(prompt.hint) in pair]
    return Sample(prompt.allowed[matches[0] if len(matches) == 1 else 0])


def _trial(case, repetition, arm, lane, adapter):
    # All arms face the same approved snapshot. Distinct turns cannot reuse a choice.
    ticket = views.Binding(f"synthetic-{lane}", f"{case.tag}-{repetition}-{arm}", 1, 1,
                           int(time.time()) + 60, case.topic, effort.METRICS[case.topic],
                           missing=case.missing)
    calls = 0
    counters = Sample("").counters()

    def measure(prompt):
        nonlocal calls, counters
        calls += 1
        sample = adapter(prompt)
        if type(sample) is not Sample:
            raise TypeError("unexpected sample")
        counters = sample.counters()
        return sample.raw

    start = time.perf_counter_ns()
    result = views._choose(ticket, display(case.phrase), lambda: ticket, measure, time.time, arm)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    if calls > 1 or (case.missing and calls):
        raise AssertionError("unexpected model use")
    if not calls:
        counters = {k: (0 if k.endswith("_tokens") else None) for k in counters}
    total = None
    if counters["prompt_tokens"] is not None and counters["completion_tokens"] is not None:
        total = counters["prompt_tokens"] + counters["completion_tokens"]
    if result.plan:
        actual = result.plan["view"] + "/" + result.plan["metric"]
    else:
        actual = "/".join((result.state, *result.missing))
    return dict(case=case.tag, family=case.topic, group=case.group, arm=arm, order=ORDERS[repetition],
                session=lane, expected=case.expected, actual=actual, reason=result.reason,
                correct=actual == case.expected, calls=calls, host_ms=elapsed, total_tokens=total,
                **counters)


def _stats(values):
    if not values or any(x is None for x in values):
        return None
    xs = sorted(values)
    return {"p50": xs[ceil(.5 * len(xs)) - 1], "p95": xs[ceil(.95 * len(xs)) - 1]}


def _summary(rows):
    calls = [r for r in rows if r["calls"]]
    n = len(rows)
    counters = ("prompt_tokens", "cached_tokens", "completion_tokens", "visible_tokens",
                "reasoning_tokens", "prefill_ms", "ttft_ms")
    totals = [r["total_tokens"] for r in rows]
    gpu = [r["gpu_peak_mib"] for r in calls]
    return {
        "tasks": n, "calls": len(calls), "skip_rate": 1 - len(calls)/n,
        "reasons": {reason: sum(r["reason"] == reason for r in rows)
                    for reason in sorted({r["reason"] for r in rows})},
        "accuracy": sum(r["correct"] for r in rows)/n,
        "clarification_rate": sum(r["actual"].startswith("clarify/") for r in rows)/n,
        "wrong_metric": sum(r["reason"] == "wrong_metric"
                            or (r["actual"].startswith(("table/", "chart/"))
                                and r["actual"].split("/")[-1] != r["expected"].split("/")[-1])
                            for r in rows),
        "host_ms": _stats([r["host_ms"] for r in rows]),
        "per_call": {k: _stats([r[k] for r in calls]) for k in counters},
        "average_tokens_per_task": None if None in totals else sum(totals)/n,
        "peak_gpu_mib": max(gpu) if gpu and None not in gpu else None,
        "card_ms": None, "receipt_ms": None, "executions": None, "window_changes": None,
        "misses": [{k: r[k] for k in ("case", "order", "expected", "actual", "reason")}
                   for r in rows if not r["correct"]],
    }


def page(size, offset):
    """Five synthetic rows at most. Partial views carry no totals."""
    if (type(size) is not int or type(offset) is not int or size not in (10, 100, 10000)
            or offset % 5 or not 0 <= offset < size):
        raise ValueError("invalid page")
    end = min(offset + 5, size)
    return {"partial": offset != 0 or end != size, "next": end if end < size else None,
            "rows": [{"batch": f"{i:04}", "quantity": i} for i in range(offset, end)]}


def paging():
    reports = []
    for size in (10, 100, 10000):
        cursor, seen, durations = 0, 0, []
        while cursor is not None:
            start = time.perf_counter_ns()
            current = page(size, cursor)
            durations.append((time.perf_counter_ns()-start)/1e6)
            if not current["partial"] or len(current["rows"]) > 5:
                raise AssertionError("unexpected whole result")
            for row in current["rows"]:
                if row != {"batch": f"{seen:04}", "quantity": seen}:
                    raise AssertionError("page drift")
                seen += 1
            cursor = current["next"]
        if seen != size:
            raise AssertionError("broken cursor")
        reports.append({"size": size, "pages": len(durations), "calls": 0,
                        "max_rows": 5, "page_ms": _stats(durations)})
    return reports


def exercise(adapter=None, *, sessions=1, phase="fixture", observations=False):
    """A separately supplied, bounded and thread-safe adapter owns cold/warm preparation."""
    if type(sessions) is not int or sessions not in (1, 4):
        raise ValueError("use one or four sessions")
    if adapter is None and phase == "fixture":
        adapter = scripted
    elif not callable(adapter) or phase not in ("cold", "warm") or adapter is scripted:
        raise ValueError("keep fixture and adapter results separate")

    ready = Barrier(sessions, timeout=10)

    def lane(index):
        ready.wait()
        return [_trial(case, order, arm, index, adapter)
                for order, rotation in enumerate(ORDERS)
                for case in CASES[index::sessions] for arm in rotation]

    if sessions == 1:
        rows = lane(0)
    else:
        with ThreadPoolExecutor(max_workers=sessions) as pool:
            rows = [row for part in pool.map(lane, range(sessions)) for row in part]
    result = dict(synthetic=True, phase=phase, sessions=sessions, cases=len(CASES),
                  orders=ORDERS, paging=paging(),
                  arms={arm: _summary([r for r in rows if r["arm"] == arm]) for arm in "ABC"})
    if observations:
        result["observations"] = rows
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--sessions", type=int, choices=(1, 4), default=1)
    cli.add_argument("--observations", action="store_true")
    print(json.dumps(exercise(**vars(cli.parse_args())), ensure_ascii=False, indent=2, allow_nan=False))
