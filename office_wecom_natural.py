"""Narrow interface between an authenticated callback and a trusted local host.

The host owns identity, capabilities, provenance and display authorization.
Only plain text can become a passive reply. A proposal never arms a control.
"""

import asyncio
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol


DIALOGUE = "hestia.dialogue/1"
PAUSED = "通用理解暂时不可用。请稍后再问，或用「帮助」查看手动入口。业务结果请在原系统核实。"
SCREENED = "请只发不含凭据、个人隐私或受限材料的文字。"
STATES = frozenset(("answer", "clarify", "read", "propose", "refused", "degraded"))
_SECRET = re.compile(
    r"密码|验证码|口令|密钥|私钥|凭据|令牌|配对码|身份证|工资|薪资|银行账号|银行卡|税务|供应商底价|完整流水"
    r"|(?:password|passcode|private[ _-]?key|api[ _-]?key|authorization|credentials?|bearer\s|token\s*[:=])"
    r"|[a-z0-9_+/=-]{28,}|(?<![a-z0-9])[0-9]{7,}(?![a-z0-9])",
    re.I,
)
_MATERIAL = re.compile(
    r"[@\\]|(?:[a-z][a-z0-9+.-]{1,24}://)|(?:data|file|mailto|javascript|tel|smb)\s*:"
    r"|www\.|(?:[a-z0-9_-]+\.)+[a-z]{2,}(?![a-z0-9_-])"
    r"|(?:\d{1,3}\.){3}\d{1,3}|!\[|</?(?:think|script)\b|<\||\|>",
    re.I,
)


@dataclass(frozen=True, repr=False)
class NaturalReply:
    body: str
    state: str
    check: Callable[[], Awaitable[bool]]
    # Legacy local hosts can close over their ticket. New receivers also
    # retain the acknowledged stream id. Never call both for one reply.
    delivered: Callable[[], Awaitable[bool]] | None = None
    record_delivery: Callable[[str], Awaitable[bool]] | None = None


class NaturalHost(Protocol):
    async def turn(self, *, text: str, channel: str, subject: str, tenant: str,
                   request: str, current: Callable[[], bool]) -> NaturalReply: ...


class NegotiatedHost(NaturalHost, Protocol):
    """The adapter verifies the identity response before returning a version.

    None means a verified legacy response without a capability declaration.
    Failures raise. Negotiation receives neither the question nor its history.
    """

    async def negotiate(self, *, channel: str, subject: str, tenant: str,
                        request: str, current: Callable[[], bool]) -> str | None: ...


def screened(text, *, limit=640):
    """Check the envelope only. The original spelling goes to the host."""
    if type(text) is not str or not 0 < len(text) <= limit or not text.strip():
        return False
    normal = unicodedata.normalize("NFKC", text)
    if not normal.replace("\n", " ").isprintable():
        return False
    return not (_SECRET.search(normal) or _MATERIAL.search(normal)
                or re.search(r"(?:\d[ .()]*){7,}", normal)
                or re.search(r"(?:密\s*码|验\s*证\s*码|口\s*令|私\s*钥|密\s*钥)", normal))


def valid_reply(reply, *, allow_read):
    return (type(reply) is NaturalReply and type(reply.state) is str
            and reply.state in STATES and (allow_read or reply.state != "read")
            and screened(reply.body, limit=3000) and len(reply.body.encode()) <= 3000
            and callable(reply.check)
            and (reply.delivered is None or callable(reply.delivered))
            and (reply.record_delivery is None or
                 (reply.delivered is None and callable(reply.record_delivery))))


async def notify(reply, metrics, stream_id):
    """An ACK observation is not a new turn. Never resend after a lost receipt."""
    if reply.delivered is None and reply.record_delivery is None:
        metrics["delivery_unverified"] += 1
        return
    try:
        async with asyncio.timeout(3):
            checked = (await reply.record_delivery(stream_id)
                       if reply.record_delivery is not None else await reply.delivered())
            if checked is True:
                metrics["delivery_recorded"] += 1
                return
    except Exception:
        pass
    metrics["delivery_unverified"] += 1
