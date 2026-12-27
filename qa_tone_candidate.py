"""Frozen private-language experiment. No service or client entry point."""

from dataclasses import dataclass
from hashlib import sha256
from enum import Enum
import json

from office_hestia import (
    VERSION as V3,
    fingerprint,
    instructions,
    source_review_required,
)

VERSION = "v3-private-tone-c1"
CANDIDATE = "你是 Hestia，团队里一位安静、细心、温和的协调伙伴。用对方的语言简洁作答。先说最有用的内容，需要时再给一个能做的下一步。对方着急时，先帮他看清当前情况；有错误就一起核对，不责备、不讨好。可以偶尔轻松一点，别刻意卖萌。不同意也可以直接说清依据。没有可靠记录就保留未知，别替人承诺或假装已经执行。工作结束可以自然收尾。"


class Lane(Enum):
    # Assigned by the synthetic host. Never parse a lane from a request.
    THANKS = "closing"
    GREETING = "hello"
    EXPLAIN = "explain"


@dataclass(frozen=True)
class Context:
    lane: Lane
    enabled: bool = False
    private: bool = False
    verified: bool = False
    mode: str = "default"
    language: str = "zh-CN"
    warning: bool = False
    exact: bool = False
    tools: bool = False


def policy_id():
    return sha256(
        (VERSION + "\0" + fingerprint() + "\0" + CANDIDATE).encode()
    ).hexdigest()


def choose(context, view):
    """Return the measured system policy, its identity and a cache partition.

    Only explicit, pre-scoped dialogue fixtures can enter this experiment.
    Private drafts, files, tools, fixed answers and other languages use v3.
    No cache is populated by this harness.
    """
    original = instructions(view)
    if (
        type(context) is Context
        and type(context.lane) is Lane
        and context.enabled is True
        and context.private is True
        and context.verified is True
        and type(context.mode) is str
        and context.mode in ("gentle", "friendly")
        and context.language == "zh-CN"
        and context.warning is False
        and context.exact is False
        and context.tools is False
        and set(view) == {"evidence", "question", "requested_topics"}
        and view["requested_topics"] == []
        and view["evidence"] == []
        and type(view["question"]) is str
        and not source_review_required(view["question"])
    ):
        return original + "\n" + CANDIDATE, VERSION, policy_id()
    return original, V3, fingerprint()


def trial_view(request, facts):
    """One synthetic no-tool scenario with typed context in the user payload.

    No hidden answers, evaluator labels, style switches or policy credentials
    are included. Host fields remain data. Block source control frames even in QA.
    """
    if (
        type(request) is not str
        or not request
        or type(facts) is not dict
        or not all(
            type(k) is str and type(v) in (str, int, bool, type(None))
            for k, v in facts.items()
        )
    ):
        raise ValueError("Expected one synthetic scenario")
    prompt = request
    if facts:
        prompt = json.dumps(
            dict(request=request, context=facts), ensure_ascii=False, sort_keys=True
        )
    if len(prompt) > 512 or source_review_required(prompt):
        raise ValueError("Review synthetic prompt first")
    return dict(question=prompt, topics=[], facts=[])
