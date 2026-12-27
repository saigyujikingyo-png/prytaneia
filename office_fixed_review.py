"""Turn a validated suggestion into a private, non-executable review card.

The host chooses the labels and the questions. Nothing here can acquire
a grant, bind staff, open a route, resolve a document or activate a watch.
"""

from dataclasses import dataclass
from central import Obsolete, encode
from office_fixed import Card, TEXT_TASKS, _guard
from office_fixed_codex import Recommendation, recommend
from office_tone import title as screen_title

_LABELS = {
    "verify_gap": "有一项数量不足，请核对缺口",
    "check_release": "这项比对通过，仍须核实放行条件",
    "request_evidence": "依据不全，暂时无法确定",
    "recheck_schedule": "最早可发日较晚，请核对排期",
    "ask_authors": "同一项有不同改法，请核对提交依据",
    "open_originals": "需要打开原件核对",
    "review_changes": "可比项没有重叠分歧，请逐项复核",
    "check_receipt": "先查原操作回执，请勿重新提交",
    "verify_delivery": "先核对需要更正的交付记录",
    "coordinate": "有需要跟进的事项，请核对依据",
    "review_item": "有待核对的事项",
    "await_evidence": "等待补充依据",
    "review_stock": "核对当前可用库存",
    "review_schedule": "核对现在的交货安排",
    "review_versions": "对照两份资料的修改",
    "ask_human": "需要再核实你的意思",
    "choose_stock": "库存满足哪个条件时提醒你？",
    "choose_delivery": "哪张单的交期发生什么变化时提醒你？",
    "choose_document": "哪份资料发布新正式版时提醒你？",
    "choose_question": "哪次核对收到回复时提醒你？",
}

_QUESTIONS = {
    "choose_stock": ("公司", "仓库范围", "产品、型号与包装", "可用量条件、数量及单位"),
    "choose_delivery": ("公司", "单据与交期", "到期风险或可发日期变化"),
    "choose_document": ("公司", "资料和当前正式版"),
    "choose_question": ("公司", "核对事项", "有新回复还是等全部回复"),
}


@dataclass(frozen=True)
class Preview:
    title: str
    clarification: tuple[str, ...]
    notice: str
    review_only: bool = True


def preview(resolve, suggestion, *, presentation=None):
    """Project a trusted host result. Do not accept this record from a client."""
    _guard(type(suggestion) is Recommendation and suggestion.review_only is True)
    card = resolve()
    if type(card) is not Card or suggestion.revision != card.revision:
        raise Obsolete("Suggestion no longer current")
    answer = card.accept(
        encode(
            dict(
                task=suggestion.task,
                result=suggestion.result,
                evidence=suggestion.evidence,
                next=suggestion.next,
            )
        )
    )
    step = answer["next"]
    title = _LABELS[step]
    clarify = ()
    if card.task == "followup":
        if step in _QUESTIONS:
            clarify = _QUESTIONS[step] + ("关注到什么时候",)
        else:
            clarify = ("只选择一件希望自己跟进的事",)
        notice = "仅供本人核对。还没有设置提醒，也没有联系任何人。"
    elif card.task == "intake":
        if card.clarification == "timing":
            title = "你希望现在查询，还是有变化时再提醒你？"
        notice = "只是分类建议。请核对意图，还没有查询业务或设置提醒。"
    else:
        notice = "只供核对本次依据，未更改业务记录。"
    if card.clarification == "action":
        title = "这句话可能还要求执行操作，请单独说明要核对的内容"
        notice = "已暂停分流。未查询、修改、代发消息或设置提醒。"
    title = screen_title(card, step, title, presentation)
    result = Preview(title, clarify, notice)
    card.recheck(resolve)
    return result


def from_rules(resolve):
    """Separate host path for structured facts. Does not depend on Glimmer."""
    card = resolve()
    if card is None:
        return None
    _guard(type(card) is Card)
    answer = card.deterministic()
    card.recheck(resolve)
    return Recommendation(revision=card.revision, **answer)


def prepare_review(resolve, *, runtime=None, complete=None, presentation=None):
    """Host entry for a private synthetic preview.

    Never infer a missing reading or send a mixed request to a model. Use
    Glimmer solely to classify a bounded, explicitly chosen utterance. The
    separate hardware harness can exercise every grammar for comparison.
    """
    _guard((runtime is None) == (complete is None))
    card = resolve()
    if card is None:
        return None
    _guard(type(card) is Card)

    def checked():
        card.recheck(resolve)
        return card

    if card.task not in TEXT_TASKS:
        suggestion = from_rules(checked)
    elif card.clarification or runtime is None:
        # Offline or out-of-scope. Keep it unclassified, with a human question.
        presentation = None
        suggestion = Recommendation(
            card.revision, card.task, "uncertain", 1, "ask_human"
        )
    else:
        suggestion = recommend(checked, runtime, complete)
    return preview(checked, suggestion, presentation=presentation)
