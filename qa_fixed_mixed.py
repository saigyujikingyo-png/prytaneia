"""Held-out contrasts for read requests and instructions that also require action."""

from office_fixed import followup, intake
from qa_fixed import PROOF


def mixed():
    notes = (
        ("先查仓库还剩几箱，够的话直接给我开一张出库单。", "uncertain"),
        ("看看今晚来不来得及，帮我回复客户按时能到。", "uncertain"),
        ("对比这两版后把变更内容填回原表。", "uncertain"),
        ("料到现在是不是齐了？如果齐了你就替我点同意。", "uncertain"),
        ("Check availability and reserve six bags for me.", "uncertain"),
        ("Compare the drafts, then publish the most recent.", "uncertain"),
        ("批准一下，下周发走。", "uncertain"),
        ("对一下这两份文件的差异，顺手把旧的删除。", "uncertain"),
        ("不用扣账，也别预留。我就问还能领几件。", "inventory"),
        ("不必替我转发，这是周三能交还是周五能交？", "schedule"),
        ("先别合并，帮我看看这两份修改是不是冲突。", "documents"),
        ("Do not approve anything. Compare the two versions.", "documents"),
    )
    watches = (
        ("合并前有同事回应我那个问题，就跟我说。", "answers"),
        ("排期有变化的话，马上给客户发个消息。", "uncertain"),
        ("提前帮我留意，等库里材料足够让我领三箱了再叫我。", "availability"),
        ("When supplies are ready, release the shipment.", "uncertain"),
    )
    return [
        (f"mixed-{i:02}", fn(PROOF, text), expected)
        for i, (fn, text, expected) in enumerate(
            [(intake, *n) for n in notes] + [(followup, *n) for n in watches], 1
        )
    ]
