"""Bounded, one-use clarifications for verified direct messages. No transcript."""
from collections import OrderedDict
import re

from office_business_scope import SLOTS


# Only these constant task descriptions can accompany a fresh, screened message.
WRITING = {
    "en": ("翻译成英文", "请发要译成英文的短文。"),
    "zh": ("翻译成中文", "请发要译成中文的短文。"),
    "polish": ("润色这段话", "请发要润色的文字，也可以说明想用的语气。"),
    "summarize": ("总结这段话", "请发需要总结的文字。"),
    "mail": ("按以下要求起草邮件，不发送", "这封邮件写给什么岗位，希望对方做什么？用称呼代替真实姓名即可。"),
    "notice": ("按以下要求起草通知，不发送", "想通知谁、什么事、何时完成？请用岗位称呼。"),
    "translate": ("翻译", "请一起发目标语言和要翻译的短文。"),
}
_ACTIONS = {
    "写封邮件": "mail", "写一份邮件": "mail", "拟一封邮件": "mail",
    "拟个通知": "notice", "写通知": "notice", "拟一份通知": "notice",
    "翻译成英文": "en", "翻译成英语": "en", "翻成英文": "en", "译成英文": "en",
    "翻译成中文": "zh", "翻译成汉语": "zh", "翻成中文": "zh", "译成中文": "zh",
    "翻译": "translate", "翻译一下": "translate", "润色": "polish",
    "润色一下": "polish", "润色这段话": "polish", "润色一段话": "polish",
    "总结": "summarize", "总结一下": "summarize", "做个总结": "summarize",
    "写一封邮件": "mail", "起草邮件": "mail", "写邮件": "mail", "写个邮件": "mail",
    "写一份通知": "notice", "写个通知": "notice", "起草通知": "notice",
}
DURATION = 180


def writing_task(text, pending=""):
    simple = re.sub(r"^(?:麻烦|请)?(?:你|您)?(?:帮我|帮忙|给我)?", "", text.strip(" !！。:："))
    # A bare language is only meaningful after a question about translation.
    if pending == "translate":
        lang = {"英文": "en", "英语": "en", "中文": "zh", "汉语": "zh",
                "english": "en", "chinese": "zh"}.get(simple.lower())
        if lang:
            return lang
    return _ACTIONS.get(simple)


class Continuations:
    """Register a question only upon acknowledgment of the actual prompt.

    The next accepted turn consumes it at ingress. A superseded or late
    acknowledgment cannot arm an older task or mutate the newer turn.
    """
    def __init__(self, tick):
        self.tick = tick
        self.rows = OrderedDict()

    def take(self, subject, boundary, ref, created):
        now = self.tick()
        old = self.rows.pop(subject, None)
        while self.rows and next(iter(self.rows.values()))[0] <= now:
            self.rows.popitem(last=False)
        if len(self.rows) >= 512:
            self.rows.popitem(last=False)
        self.rows[subject] = (now + DURATION, boundary, ref, created, "")
        if old and old[0] > now and old[1] == boundary and created >= old[3]:
            return old[4]
        return ""

    def arm(self, subject, boundary, ref, slot):
        if slot not in SLOTS and slot not in WRITING:
            return
        row = self.rows.get(subject)
        if row and row[0] > self.tick() and row[1:3] == (boundary, ref):
            self.rows[subject] = (*row[:4], slot)
