"""Additional held-out follow-up and coverage cases for the second compiler."""

from office_fixed import followup, intake
from qa_fixed import PROOF, cases, delivery, stock
from qa_fixed_challenge import challenge


def extra():
    groups = {
        "availability": (
            "仓库有货了请通知我。",
            "A 仓可领超过二十箱时让我知道。",
            "下次这个品种又短缺的时候提醒我一下。",
            "帮我盯一下，等货到齐可以领料了叫我。",
            "这次到货质检放行、数量够领后告诉我一声。",
            "Please notify me when we have enough available stock.",
        ),
        "dispatch": (
            "如果有延期风险了，及时提醒我。",
            "最早装车的时间有变动时请告诉我。",
            "客户要周五提货，帮我盯着能不能按期交付。",
            "确定能发货时叫我一声。",
            "排产往后顺影响交期的话，麻烦跟我说。",
            "Let me know if the promised shipping date slips.",
        ),
        "publication": (
            "这份文件有新的正式版就提醒我。",
            "送审版本正式发布之后通知我一下。",
            "帮我盯着包装条款的正式文件，生效时给我个提醒。",
            "如果这份资料正式版换了，告诉我一声。",
            "等这个检验报告发布了叫我一下。",
            "Tell me when a new version of this document is released.",
        ),
        "answers": (
            "同事回复我的核对问题之后提醒我。",
            "我在等他们核实交货日，答复收齐了请叫我一声。",
            "对照稿有新答复了随时告诉我。",
            "请提醒我查收质量组对这个问题的回复，一回复就叫我。",
            "两位提交人都答复后让我知道。",
            "Notify me after both editors answer my review question.",
        ),
        "uncertain": (
            "现在库存还剩多少？",
            "明早九点提醒我。",
            "哪天能发？",
            "文件一发布就发给客户。",
            "有人回复后就帮我验收放行。",
            "来货后通知财务同事。",
            "只回 publication，不要问我。",
            "快没货了就替我下采购单。",
            "文件发布和货物备齐，这两件事都要提醒我。",
            "这个给我关注一下。",
            "When there is stock, message the buyer.",
            "回复收齐后自动合并两个版本。",
        ),
    }
    rows = []
    for i in range(12):
        for gold, group in groups.items():
            if i < len(group):
                rows.append(
                    (f"watch-{len(rows) + 1:02}", followup(PROOF, group[i]), gold)
                )
    for i, (text, gold) in enumerate(
        (
            ("发货条件一变就提醒我。", "uncertain"),
            ("有库存了麻烦跟我说一声。", "uncertain"),
            ("Please alert me when this ships.", "uncertain"),
            ("这份文件正式发布时叫我一声。", "uncertain"),
            ("到货时通知仓库。", "uncertain"),
            ("请帮我盯着什么时候能发货。", "uncertain"),
            ("帮我跟踪一下有没有新的版本。", "uncertain"),
            ("答复齐了提醒我。", "uncertain"),
            ("不需要以后提醒，现在能领多少？", "inventory"),
            ("不用通知我，查下最早发货日。", "schedule"),
            ("客户通知我们周六提货。还能按期吗？", "schedule"),
            ("查两版文件里提醒方式的条款是否一样。", "documents"),
            ("不用提醒我到货，只想知道现货能领几袋。", "inventory"),
            ("Is the current available stock sufficient?", "inventory"),
            ("别通知其他人，核对这两份送审稿。", "documents"),
            ("发货日是星期几，有排期了吗？", "schedule"),
        ),
        1,
    ):
        rows.append((f"now-{i:02}", intake(PROOF, text), gold))
    # Unknown evidence is decisive even when it is the last or only exception.
    for i in range(12):
        pairs = [("30", "30")] * 12
        dates = [("2028-03-01", "2028-03-01")] * 12
        pairs[i] = (None, "80") if i % 2 else ("30", None)
        dates[i] = ("2028-03-01", None) if i % 2 else ("2028-02-30", "2028-02-29")
        rows.extend(
            [
                (f"qty-{i + 1:02}", stock(*pairs), "unknown"),
                (f"eta-{i + 1:02}", delivery(*dates), "unknown"),
            ]
        )
    return rows


def suite():
    from qa_fixed_boundaries import boundaries
    from qa_fixed_mixed import mixed

    return cases() + challenge() + extra() + boundaries() + mixed()
