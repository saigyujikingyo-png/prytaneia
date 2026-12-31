"""Compile a model's typed *proposal* into a bounded, read-only request.

No sentence classifier. The authorised tool must independently resolve the
scope, enforce grants, filter its own data and return what was actually used.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date, timedelta


class Limit(ValueError):
    """A closed, user-actionable reason for stopping before execution."""

    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(code)


@dataclass(frozen=True)
class Calendar:
    today: date
    default_company: str = "AB"
    comparison_day: int | None = None
    order_axis: str = "order_date"
    verified_receipts: bool = False
    verified_lateness: bool = False

    def __post_init__(self):
        if (type(self.today) is not date or self.default_company not in ("A", "B", "AB", "")
                or self.order_axis not in ("order_date", "")
                or type(self.verified_receipts) is not bool or type(self.verified_lateness) is not bool):
            raise ValueError("calendar")
        end = self.comparison_day
        if end is not None and (type(end) is not int or end <= 0 or end >= self.today.day
                                or end > (self.today.replace(day=1) - timedelta(1)).day):
            raise ValueError("calendar")

    def describe(self, *, include_default=True):
        rules = ["A、B 是本轮允许使用的公司别名。"]
        if include_default and self.default_company:
            rules.append(f"未指定范围时按 {self.default_company} 分列。")
        if self.order_axis:
            rules.append("订单按订单日期。")
        if self.verified_receipts:
            rules.append("收齐以已核实的收货状态为准。")
        if self.verified_lateness:
            rules.append("延期以独立核实的延期状态为准。")
        if self.comparison_day:
            rules.append(f"本月和上月按各自 1 至 {self.comparison_day} 日的订单张数比较。")
        return "".join(rules)


def resolve_company(label, calendar, prior=None):
    if label == "same":
        if prior in ("A", "B", "AB"):
            return prior
        raise Limit("no_prior", "你想沿用哪家公司的范围？")
    if label == "default":
        label = calendar.default_company
    if label in ("A", "B"):
        return label
    if label in ("both", "AB"):
        return "AB"
    raise Limit("company", "想查哪家公司，还是分别看两家？")


def _dates(begin, end):
    try:
        a, b = date.fromisoformat(begin), date.fromisoformat(end)
        if a.isoformat() == begin and b.isoformat() == end and 0 <= (b - a).days < 31:
            return [begin, end]
    except (TypeError, ValueError):
        pass
    raise Limit("period", "请明确要查看的起止日期，一次最多查 31 天。")


def _window(calendar, source, intent, previous):
    code, today = intent["window"], calendar.today
    start, end = intent.get("start"), intent.get("end")
    if code != "dates" and (start or end):
        raise Limit("period", "同时出现了两种时间范围，请确认要查的起止日期。")
    if code == "same":
        if previous:
            return _dates(*previous["period"]), (
                _dates(*previous["prior"]) if previous.get("prior") else [])
        raise Limit("no_prior", "没有可沿用的日期，想看哪一天或哪段时间？")
    if code == "dates":
        return _dates(start, end), []
    if code == "today" or (code == "current" and source == "todo"):
        a = b = today
    elif code == "yesterday":
        a = b = today - timedelta(days=1)
    elif code in ("this_week", "last_week"):
        monday = today - timedelta(today.weekday())
        a, b = (monday, today) if code == "this_week" else (monday - timedelta(7), monday - timedelta(1))
    elif code in ("this_month", "last_month", "comparable_months"):
        first = today.replace(day=1)
        last = first - timedelta(1)
        if code == "comparable_months":
            end = calendar.comparison_day
            if not end:
                raise Limit("comparison", "想比两个月各自的哪一段日期？")
            if source != "orders":
                raise Limit("unsupported", "当前只能按订单日期比较月度张数。")
            return ([first.isoformat(), first.replace(day=end).isoformat()],
                    [last.replace(day=1).isoformat(), last.replace(day=end).isoformat()])
        a, b = (first, today) if code == "this_month" else (last.replace(day=1), last)
    else:
        noun = {"orders": "订单", "todo": "待办", "activity": "经手记录"}[source]
        raise Limit("period", f"想看哪一天或哪段时间的{noun}？")
    return [a.isoformat(), b.isoformat()], []


_PREDICATES = {
    "all": ("all", None),
    "unfinished": ("unfinished", None),
    "draft": ("draft", None),
    "unshipped": ("not_shipped", "sales"),
    "shipped": ("shipped", "sales"),
    "part_shipped": ("part_shipped", "sales"),
    "arrived": ("arrived", "purchase"),
    "part_arrived": ("part_arrived", "purchase"),
    "not_arrived": ("not_arrived", "purchase"),
    "delayed": ("late_yes", "purchase"),
    "on_time": ("late_no", "purchase"),
    "received": ("received_yes", "purchase"),
    "not_received": ("received_no", "purchase"),
}


def compile_scope(tool, intent, calendar, previous=None):
    """previous is the host's re-authorised canonical query, never model JSON."""
    source = {"todos": "todo", "orders": "orders", "activity": "activity"}[tool]
    if intent["extra"].strip() or intent["kind"] == "other" or intent["where"] == "other":
        raise Limit("unsupported", "有筛选条件超出当前可核实范围，未改用更宽的范围查询。")
    if not previous or previous.get("source") != source:
        previous = None
    if source == "orders" and not calendar.order_axis:
        raise Limit("axis", "想按订单日期、要求到货日还是实际履约日统计？")
    company = resolve_company(intent["company"], calendar, previous and previous["company"])
    period, prior = _window(calendar, source, intent, previous)
    kind, compare, predicate = intent["kind"], intent["compare"], intent["where"]
    if "same" in (kind, compare, predicate) and not previous:
        raise Limit("no_prior", "没有可安全沿用的口径。请补充要查的类别或条件。")
    if kind == "same":
        kind = previous["kind"]
    if compare == "same":
        compare = previous["compare"]
    if predicate == "same":
        predicate = next((k for k, v in _PREDICATES.items() if v[0] == previous["where"]), "")
    where, required = _PREDICATES.get(predicate, (None, None))
    if not where or (source != "orders" and where != "all"):
        raise Limit("predicate", "这个数据来源无法核实指定的履约状态。")
    if required and kind != required:
        raise Limit("kind", "当前业务类别与履约条件不匹配，想看销售还是采购？")
    if where.startswith("received_") and not calendar.verified_receipts:
        raise Limit("receipt_basis", "缺少已核实的到货口径，不能确定是否收齐。")
    if where.startswith("late_") and not calendar.verified_lateness:
        raise Limit("late_basis", "缺少延期核定依据，不能从到货数量推断是否延期。")
    if (compare != "none") != bool(prior) or compare not in ("gt", "lt", "none"):
        raise Limit("comparison", "请确认比较的两个时段以及要核对的是增加还是减少。")
    return {"source": source, "company": company, "kind": kind,
            "date_field": {"orders": "order_date", "todo": "snapshot_date",
                           "activity": "handled_at"}[source],
            "period": period, "prior": prior, "where": where, "compare": compare}


def compile_entities(intent, text, calendar, previous=None):
    """Resolve exact, unambiguous quotations. No token splitting or suffix matching."""
    if intent["extra"].strip():
        raise Limit("unsupported", "当前工具无法核实附加条件，未扩大查询范围。")
    company = resolve_company(intent["company"], calendar, previous and previous.get("company"))
    if intent["selection"] == "same":
        if intent["items"] or not previous or not previous.get("items"):
            raise Limit("reference", "要接着查哪些品种或哪张单？")
        return {"company": company, "items": deepcopy(previous["items"])}
    if not intent["items"]:
        raise Limit("object", "想查哪个品种、型号或编号？可以一起列出。")
    items = []
    names = []
    for fields in intent["items"]:
        item = {}
        for key, value in fields.items():
            if not value and key != "name":
                continue
            if not value or value != value.strip() or text.count(value) != 1:
                raise Limit("reference", "查询对象没有唯一对应到原话。请确认完整品名或型号。")
            item[key] = value
        if item in items:
            raise Limit("duplicate", "有重复的对象，请确认是否分不同规格查询。")
        items.append(item)
        name = item["name"]
        begin = text.index(name)
        names.append((begin, begin + len(name)))
    # Structural quote validation only. Never guess which pieces to merge,
    # discard, or search. Neither overlapping spans nor the two halves of
    # one hyphenated identifier have an independent quotation.
    names.sort()
    for (_, end), (start, _) in zip(names, names[1:]):
        gap = text[end:start].strip()
        if end >= start or (gap and not gap.strip("-‐‑–—−·_./／－（）()")):
            raise Limit("reference", "这些名称的分隔不明确，请把不同品名用顿号分开，完整型号放在一起。")
    return {"company": company, "items": items}


_REMINDERS = {
    "shortage": ("availability", "short"), "recovery": ("availability", "covered"),
    "quantity_change": ("availability", "change"), "delay": ("dispatch", "late"),
    "on_schedule": ("dispatch", "aligned"), "date_change": ("dispatch", "date"),
    "reply": ("answers", "more"), "all_replies": ("answers", "all"),
    "publication": ("publication", "new"),
}


def compile_reminder(intent):
    if intent["condition"] not in _REMINDERS:
        raise Limit("unsupported", "还不能准确判断这个触发条件，没有登记提醒。")
    topic, mode = _REMINDERS[intent["condition"]]
    args = {"topic": topic, "mode": mode}
    if intent["extra"].strip():
        args["restriction"] = intent["extra"]
    for key in ("through", "source"):
        if intent[key]:
            args[key] = intent[key]
    return args
