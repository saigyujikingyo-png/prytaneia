"""Trusted scheduling only. Effort never selects identity, evidence or rights."""

import re


def choose(role, task, text="", selection="auto"):
    if role not in ("central", "employee") or selection not in ("auto", "fast", "deep"):
        raise ValueError("unsupported preference")
    if task in ("erp", "receipt", "page", "catalog", "document", "stop"):
        return "direct"
    if task in ("conflict", "evidence", "handover"):
        if role != "central":
            raise ValueError("not an employee task")
        return "deep"
    if task == "layout":
        return "fast"
    if task != "text" or type(text) is not str:
        raise ValueError("unsupported task")
    if role == "employee" and selection != "auto":
        return selection
    if len(text) >= 180 or re.search(
        r"比较|对比|核对|复核|权衡|各自|优缺点|矛盾|冲突|多种|规划|分析|深入|核实|"
        r"差异|分步|检查|方案|依据|分别|综合|\b(?:compar\w+|contrast|review|verify|analy[sz]\w+)\b",
        text,
        re.I,
    ):
        return "deep"
    return "fast"


METRICS = {
    "stock": ("balance", "available"),
    "transit": ("outstanding",),
    "production": ("state",),
    "status": ("state",),
}


def layout(text):
    """The model can see only the report family and visual preference."""
    if type(text) is not str or text.count("/") != 2:
        raise ValueError("invalid hint")
    topic, view, metric = text.split("/")
    if (
        topic not in METRICS
        or view not in ("table", "chart")
        or metric not in ("auto", *METRICS[topic])
    ):
        raise ValueError("invalid metric")
    return topic, view, metric


def valid_view(text, value):
    topic, view, metric = layout(text)
    choices = METRICS[topic] if metric == "auto" else (metric,)
    return (
        type(value) is dict
        and set(value) == {"schema", "view", "metric"}
        and value["schema"] == "hestia.view/1"
        and value["view"] == view
        and value["metric"] in choices
    )
