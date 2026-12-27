"""Opt-in screen text for already checked, personal review cards.

The decision, review fields, warning and any spoken or printed source are
owned by their original hosts. No file, model answer or translated string
selects a route, style or privilege.
"""

from dataclasses import dataclass
from types import MappingProxyType

from office_fixed import Card

MODES = ("default", "concise", "gentle", "friendly")

# The last column is a copy proposal. A row alone does not enable it.
_TEXT = MappingProxyType(
    {
        "verify_gap": (
            "数量不足，请核对缺口",
            "有一项数量不足，我们一起核对缺口。",
            "有一项数量不够，我们核对一下缺口吧。",
        ),
        "request_evidence": (
            "依据不全，暂时无法确定",
            "还缺依据，暂时无法确定。",
            "还缺一些依据，暂时无法确定。",
        ),
        "recheck_schedule": (
            "最早可发日较晚，请核对排期",
            "最早可发日较晚，我们再核对一下排期。",
            "最早可发日较晚，咱们再核对一下排期。",
        ),
        "ask_authors": (
            "改法不同，请核对提交依据",
            "同一项有不同改法，我们先对照提交依据。",
            "同一项有不同的改法，我们看看各自的提交依据吧。",
        ),
        "open_originals": (
            "请打开原件核对",
            "请打开原件再核对一下。",
            "这一步需要打开原件核对。",
        ),
        "review_changes": (
            "可比项无重叠分歧，请逐项复核",
            "可比项没有重叠分歧，请再逐项复核。",
            "可比项没有重叠分歧，还请逐项复核。",
        ),
        "coordinate": (
            "有待跟进事项，请核对依据",
            "还有一件事需要跟进，请先核对依据。",
            "这件事还需要跟进，我们先核对一下依据。",
        ),
        "review_item": (
            "有事项待核对",
            "有一件事，请你核对一下。",
            "这里有一件事等你核对。",
        ),
        "await_evidence": (
            "待补充依据",
            "这件事还需要补充依据。",
            "这件事还在等补充依据。",
        ),
        "review_stock": (
            "核对可用库存",
            "我们来核对当前可用库存。",
            "一起核对一下现在能用的库存吧。",
        ),
        "review_schedule": (
            "核对交货安排",
            "我们来核对现在的交货安排。",
            "我们看看目前的交货安排吧。",
        ),
        "review_versions": (
            "对照两份资料的改动",
            "我们来对照两份资料的改动。",
            "我们对照一下两份资料改了哪里。",
        ),
        "ask_human": (
            "请说明核对内容",
            "我还没理解完整，请再说具体一点。",
            "我还没完全理解你的意思，能再说具体一点，方便我核实吗？",
        ),
        "choose_stock": (
            "什么库存条件下提醒？",
            "你希望库存满足什么条件时收到提醒？",
            "可用库存达到什么条件时，你希望收到提醒？",
        ),
        "choose_delivery": (
            "哪张单、什么交期变化时提醒？",
            "你希望哪张单的交期有变化时收到提醒？",
            "想关注哪张单？交期怎么变化时提醒你？",
        ),
        "choose_document": (
            "哪份资料发布新正式版时提醒？",
            "哪份资料有新正式版时需要提醒你？",
            "哪份资料发布新正式版时，你希望收到提醒？",
        ),
        "choose_question": (
            "哪次核对有回复时提醒？",
            "哪次核对收到回复时需要提醒你？",
            "你希望哪次核对收到回复时提醒你？",
        ),
    }
)


@dataclass(frozen=True)
class Presentation:
    """Private host choice. Both opt-in and a complete current read are required."""

    mode: str
    enabled: bool = False
    complete: bool = False
    warning: bool = False
    exact: bool = False
    locale: str = "zh-CN"


def _wording(step, original, mode):
    row = _TEXT.get(step) if type(step) is str else None
    if row and type(mode) is str and mode in MODES[1:]:
        return row[MODES.index(mode) - 1]
    return original


def title(card, step, original, choice):
    """Call only on a validated answer, before the final source recheck."""
    if (
        type(choice) is not Presentation
        or choice.enabled is not True
        or choice.complete is not True
        or choice.warning is not False
        or choice.exact is not False
        or choice.locale != "zh-CN"
        or type(card) is not Card
        or card.clarification
    ):
        return original
    if card.task not in ("intake", "followup") and not set(
        card.observations
    ).isdisjoint(
        {
            "receipt_uncertain",
            "correction_due",
            "dependency_at_risk",
            "missing",
            "unverified",
            "unreadable",
        }
    ):
        return original
    return _wording(step, original, choice.mode)
