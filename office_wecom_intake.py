"""One central inbound channel, no personal agent, upload, group replies or business writes."""

import asyncio
import hmac
import re
import secrets
import sqlite3
import time
import unicodedata
from collections import Counter, deque
from dataclasses import dataclass

from office_business_scope import Ask, Read, SLOTS, STOP, CANCELLED, lookup
from office_dialogue import Continuations

import office_wecom_wire as wire
from office_wecom_natural import (
    DIALOGUE, NaturalHost, NaturalReply, PAUSED, SCREENED, notify, screened, valid_reply,
)

TODAY = "请回到 Hestia AI 工作区，打开「今日待办」核对。"
HELP = (
    "可以发「我的待办」「库存 型号」「单据状态 单号」查询。业务查询需先连接本人身份。"
)
NOT_CONNECTED = "现在无法核实 ERP 数据。请到 Hestia ERP 查看，不能据此判断没有待办、无库存或已发货。"
READ_ONLY = (
    "这里只能查询。我没有代办、写单、审批、付款或替你发送消息，请在原业务入口核对处理。"
)
NEED_PAIR = "请在员工系统核对当前公司，使用本人配对指令。请勿向我发送密码。"
UNVERIFIED = "没有可核实的依据。可以输入「帮助」查看查询方式，或回工作区核对。"
RECHECK = "依据或授权已变化，本次结果没有发出。请在当前公司重新查询。"
WRITE = re.compile(
    r"(帮我|请你|替我|代我|直接|帮忙).{0,14}(确认|发货|写|改|删|发给|提交|作废|审批|撤销|付款|下单|扣账|下发)|(?:批准|取消|修改|创建|撤销|确认|提交|代发|作废|支付|安排发货|扣账|发给|转给|给客户发|付款|冲销)"
)
FILE = re.compile(
    r"/\s*上交|^(?:上传|转存|上交|收件|交资料|保存附件)|(?:https?|ftp|smb|file|intent|data|wecom):|www\.|\\\\|(?:^|[^a-z0-9])(?:[\w-]+\.)+[a-z]{2,}(?:[/#?\s]|$)|(?:^|[\s/])[\w.-]+\.(?:docx?|pdf|xlsx?|csv|png|jpe?g|zip|rar)\b",
    re.I,
)
CODE = re.compile(r"^/?绑定\s+([a-zA-Z0-9_-]{22,64})$")
WORD = re.compile(r"^[\w ()（）.·,、/\-+%#×*]{1,100}$")
KEYS = {
    "我的待办": "today",
    "本人待办": "today",
    "待办": "today",
    "今日待办": "today",
    "库存": "stock",
    "查库存": "stock",
    "采购在途": "transit",
    "在途": "transit",
    "生产进度": "production",
    "工单进度": "production",
    "单据状态": "status",
    "查单": "status",
}
RESERVED = re.compile(r"^(?:ping|aibot_subscribe|aibot_send_msg)_")
FORBID = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
AGE = 120


def key(secret, *parts):
    return hmac.digest(secret, wire.encode(list(parts)).encode(), "sha256").hex()


def stable(s):
    return type(s) is str and 0 < len(s) <= 256 and s.isprintable() and not s.isspace()


def parse(text):
    if text.startswith("/"):
        text = text[1:].lstrip()
    for prefix in sorted(KEYS, key=len, reverse=True):
        if text.startswith(prefix):
            q = text[len(prefix) :].strip(" ：:，,?？")
            if q and not WORD.fullmatch(q):
                return None
            if KEYS[prefix] == "today" and q:
                return None
            return KEYS[prefix], q
    no = re.fullmatch(
        r"(?i)((?:PRK|JB)-[A-Z]{2,8}-\d{6}-\d{3,8})(?:\s*(?:单据)?(?:状态|到哪了|进度))?[？?]?",
        text,
    )
    if no:
        return "status", no[1].upper()
    kw = re.fullmatch(
        r"(?:查(?:一下|下)?|请问)?\s*([\w ()（）.·/\-+%×*]{1,90}?)\s*(?:还有多少库存|库存(?:有多少|是多少|多少)?|有多少库存|还剩多少)[？?]?",
        text,
    )
    if kw and kw[1].strip():
        return "stock", kw[1].strip()
    return None


def handbook(text):
    """Grounded short answers. No inventory value, approval or date is inferred."""
    if text in (
        "帮助",
        "/帮助",
        "/help",
        "使用说明",
        "你好",
        "您好",
        "hi",
        "hello",
        "在吗",
        "你是谁",
        "怎么用",
    ):
        return HELP
    if re.fullmatch(r"(?:翻译|翻译成英文)[：: ]*你好[！!]?", text):
        return "Hello!"
    if re.fullmatch(r"(?:翻译|翻译成中文)[：: ]*(?:Hello|Hi)[！!]?", text, re.I):
        return "你好！"
    if re.search(
        "怎么|如何|哪里|能否|能不能|为什么|流程|是什么|操作|区别|找不到|怎么办|是否|在哪里|怎样",
        text,
    ):
        if "资料" in text or "上交" in text or "文件" in text:
            return "在电脑的 Hestia AI 普通对话里附上文件，写「这是权威文件，请整理进暂存区」。核对公司和附件后提交，收到回执表示待人工整理。试用版请仅用演练资料。"
    if WRITE.search(text):
        return READ_ONLY
    return None


class Ledger:
    """Receipts are opaque. The send intent survives process or power loss."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=1)
        self.db.execute("PRAGMA synchronous=FULL")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS receipts(ref TEXT PRIMARY KEY, req TEXT UNIQUE NOT NULL, epoch INTEGER NOT NULL, state TEXT NOT NULL, when_s INTEGER NOT NULL)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS control(k TEXT PRIMARY KEY, generation INTEGER NOT NULL, disabled INTEGER NOT NULL)"
            )
            self.db.execute("INSERT OR IGNORE INTO control VALUES ('gate',0,0)")
            self.db.execute("UPDATE control SET generation=generation+1")
            self.db.execute("UPDATE receipts SET state='unknown' WHERE state='intent'")
            self.db.execute("UPDATE receipts SET state='withheld' WHERE state='held'")
        self.epoch, self.disabled = self.db.execute(
            "SELECT generation,disabled FROM control"
        ).fetchone()
        self.session = False

    def start(self):
        self.session = self.db.execute(
            "SELECT generation, disabled FROM control"
        ).fetchone() == (self.epoch, 0)
        return self.session

    def current(self, epoch):
        return (
            self.session
            and self.epoch == epoch
            and self.db.execute("SELECT generation,disabled FROM control").fetchone()
            == (epoch, 0)
        )

    def renew(self, *, stop=False):
        self.session = False
        with self.db:
            ok = (
                self.db.execute(
                    "UPDATE control SET generation=generation+1,disabled=? WHERE generation=? AND disabled=0",
                    (int(stop), self.epoch),
                ).rowcount
                == 1
            )
            if ok:
                self.db.execute(
                    "UPDATE receipts SET state=CASE state WHEN 'intent' THEN 'unknown' ELSE 'withheld' END WHERE epoch=? AND state IN ('held','intent')",
                    (self.epoch,),
                )
                self.epoch += 1
                self.disabled = stop
        return ok

    def claim(self, ref, req, epoch, now):
        with self.db:
            return (
                self.db.execute(
                    """INSERT OR IGNORE INTO receipts
              SELECT ?,?,?,'held',? WHERE EXISTS (SELECT 1 FROM control WHERE generation=? AND disabled=0)""",
                    (ref, req, epoch, int(now), epoch),
                ).rowcount
                == 1
            )

    def settle(self, ref, prior, state, epoch):
        with self.db:
            return (
                self.db.execute(
                    """UPDATE receipts SET state=? WHERE ref=? AND state=? AND epoch=?
              AND EXISTS (SELECT 1 FROM control WHERE generation=? AND disabled=0)""",
                    (state, ref, prior, epoch, epoch),
                ).rowcount
                == 1
            )

    def state(self, ref):
        row = self.db.execute(
            "SELECT state FROM receipts WHERE ref=?", (ref,)
        ).fetchone()
        return row[0] if row else None

    def stats(self):
        return dict(
            self.db.execute("SELECT state,COUNT(*) FROM receipts GROUP BY state")
        )

    def close(self):
        self.db.close()


@dataclass(frozen=True, repr=False)
class Entry:
    epoch: int
    ref: str
    subject: str
    route: str
    req: str
    received: float
    created: float
    text: str
    pending: str = ""
    original: str = ""


@dataclass(frozen=True, repr=False)
class Answer:
    body: str
    check: object = None
    fallback: str = ""
    slot: str = ""


class Host:
    def __init__(
        self,
        log,
        secret,
        namespace,
        bot,
        *,
        directory=None,
        members=False,
        help_enabled=False,
        readonly=None,
        assistant=None,
        natural: NaturalHost | None = None,
        natural_enabled=lambda: True,
        clock=time.time,
        allowed=lambda: True,
        tick=time.monotonic,
        group=None,
    ):
        if (
            not stable(namespace)
            or not stable(bot)
            or not isinstance(secret, bytes)
            or len(secret) < 32
        ):
            raise wire.ProtocolFailure()
        self.namespace, self.bot, self.secret = namespace, bot, secret
        self.log, self.clock, self.tick = log, clock, tick
        self.members = members is True
        self.enabled = help_enabled is True
        self.allowed = allowed
        self.directory = directory if directory is not None else {}
        self.readonly, self.assistant = readonly, assistant
        self.group = group
        self.natural = natural
        self.natural_enabled = natural_enabled
        self.metrics = Counter()
        self.times = deque()
        self.pause_until = 0
        self.active = 0
        self.dialogue = Continuations(self.tick)

    def boundary(self, epoch, subject, route):
        # No bearer, question, file, business data or answer stored here.
        tag = None
        if getattr(self.readonly, "scoped", False) is True:
            tag = self.readonly.preference(subject)
        return epoch, route, tag

    def membership(self, sid):
        if sid not in self.directory:
            return sid if self.members else None
        options = self.directory[sid]
        if type(options) is not tuple or len(options) != 1 or not stable(options[0]):
            if options:
                self.metrics["ambiguous"] += 1
            return None
        return options[0]

    def subject(self, user):
        return key(self.secret, "route", self.namespace, self.bot, user)

    def throttle(self, sid):
        now = self.tick()
        while self.times and now - self.times[0][0] >= 60:
            self.times.popleft()
        if (
            self.pause_until > now
            or len(self.times) >= 120
            or sum(u == sid for _, u in self.times) >= 12
        ):
            self.metrics["limit"] += 1
            return False
        self.times.append((now, sid))
        return True

    def valid(self, e):
        return (
            self.log.current(e.epoch)
            and self.allowed()
            and self.tick() - e.received <= 20
            and -30 <= self.clock() - e.created <= AGE
            and e.route == self.membership(e.subject)
        )

    def intake(self, frame, epoch, namespace):
        if (
            self.active >= 16
            or not self.log.current(epoch)
            or not self.allowed()
            or namespace != self.namespace
            or type(frame) is not dict
            or frame.get("cmd") != wire.CALLBACK
        ):
            return None
        try:
            req = wire.request_id(frame)
        except wire.ProtocolFailure:
            self.metrics["request_malformed"] += 1
            return None
        b = frame.get("body")
        if (
            type(b) is not dict
            or b.get("aibotid") != self.bot
            or type(b.get("from")) is not dict
            or not stable(b["from"].get("userid"))
            or not stable(b.get("msgid"))
            or RESERVED.match(req)
        ):
            self.metrics["invalid"] += 1
            if type(b) is dict:
                if b.get("aibotid") != self.bot:
                    self.metrics["bot_mismatch"] += 1
                if not stable(b.get("msgid")):
                    self.metrics["message_malformed"] += 1
                if type(b.get("from")) is not dict or not stable(
                    b["from"].get("userid")
                ):
                    self.metrics["sender_malformed"] += 1
            return None
        now = self.clock()
        # create_time is optional in the official BaseMessage. On its absence
        # only a fresh authenticated socket callback can take this path. Keep
        # the msgid ledger, one-shot challenge and live epoch checks in force.
        if "create_time" not in b:
            stamp = now
            self.metrics["untimed"] += 1
        else:
            stamp = b["create_time"]
            if type(stamp) is str and re.fullmatch(
                r"[1-9][0-9]{9}(?:[0-9]{3})?", stamp
            ):
                stamp = int(stamp)
                self.metrics["time_string"] += 1
            if type(stamp) is not int or not 1 <= stamp < 10**14:
                self.metrics["invalid"] += 1
                self.metrics["time_malformed"] += 1
                return None
            if stamp >= 10**12:
                stamp /= 1000
                self.metrics["ms"] += 1
        if not -30 <= now - stamp <= AGE:
            self.metrics["expired"] += 1
            return None
        if (
            b.get("msgtype") != "text"
            or type(b.get("text")) is not dict
            or set(b["text"]) != {"content"}
            or any(
                k in b
                for k in (
                    "quote",
                    "mixed",
                    "image",
                    "voice",
                    "video",
                    "file",
                    "attachment",
                )
            )
        ):
            self.metrics["media"] += 1
            return None
        text = b["text"]["content"]
        if type(text) is not str or not 0 < len(text) <= 1400 or FORBID.search(text):
            return None
        original = text
        text = unicodedata.normalize("NFKC", text).strip()
        if not text or len(text) > 1400 or FILE.search(text):
            self.metrics["unsupported"] += 1
            return None
        if b.get("chattype") != "single":
            if b.get("chattype") == "group" and self.group and stable(b.get("chatid")):
                self.group(text, b["chatid"], stamp)
            elif b.get("chattype") == "group":
                self.metrics["room_missing"] += 1
            else:
                self.metrics["chat_unknown"] += 1
            self.metrics["group"] += 1
            return None
        if self.natural is not None and (
            set(b["from"]) != {"userid"} or b["from"]["userid"] == self.bot
            or set(frame) != {"cmd", "headers", "body"} or set(frame["headers"]) != {"req_id"}
            or set(b) - {"aibotid", "msgid", "chattype", "from", "msgtype", "text",
                         "create_time", "chatid", "response_url"}
            or ("chatid" in b and not stable(b["chatid"]))
        ):
            self.metrics["untrusted_source"] += 1
            return None
        sid = self.subject(b["from"]["userid"])
        route = self.membership(sid)
        if route is None or (not self.enabled and text != "/今日"):
            self.metrics["refused"] += 1
            return None
        ref = key(self.secret, "message", sid, b["msgid"])
        if not self.log.claim(ref, key(self.secret, "passive", req), epoch, now):
            self.metrics["duplicate"] += 1
            return None
        if not self.throttle(sid):
            self.log.settle(ref, "held", "withheld", epoch)
            return None
        try:
            boundary = self.boundary(epoch, sid, route)
            pending = self.dialogue.take(sid, boundary, ref, stamp)
        except Exception:
            self.dialogue.rows.pop(sid, None)
            pending = ""
        return Entry(epoch, ref, sid, route, req, self.tick(), stamp, text, pending, original)

    def _current(self, e):
        row = self.dialogue.rows.get(e.subject)
        return bool(row and row[2] == e.ref and self.valid(e) and self.natural_enabled() is True
                    and row[1] == self.boundary(e.epoch, e.subject, e.route)
                    and self.tick() >= self.pause_until and self.log.state(e.ref) == "held")

    async def _natural(self, e):
        original = e.original or e.text
        if not screened(original):
            return Answer(SCREENED)

        def current():
            return self._current(e)

        if not current():
            return None
        try:
            async with asyncio.timeout(10):
                binding = dict(channel="wecom", subject=e.subject,
                               tenant=key(self.secret, "tenant", self.namespace, self.bot),
                               request=e.ref, current=current)
                negotiate = getattr(self.natural, "negotiate", None)
                if negotiate is not None:
                    version = await negotiate(**binding)
                    if not current():
                        return None
                    if version is None:
                        self.metrics["natural_legacy"] += 1
                        answer = await self._legacy(e, e.text, negotiated=True)
                        return answer if current() and type(answer) is Answer else None
                    if type(version) is not str or version != DIALOGUE:
                        self.metrics["natural_incompatible"] += 1
                        return Answer(PAUSED)
                reply = await self.natural.turn(text=original, **binding)
            if not current():
                return None
            if valid_reply(reply, allow_read=self.readonly is not None):
                return reply
        except Exception:
            self.metrics["natural_offline"] += 1
        return Answer(PAUSED) if current() else None

    async def answer(self, e):
        text = e.text
        if text == "/今日":
            if (
                self.readonly
                and self.enabled
                and getattr(self.readonly, "live_today", False)
            ):
                text = "今日待办"
            else:
                return Answer(TODAY)
        if not self.enabled:
            return None
        if e.pending and text in STOP:
            return Answer(CANCELLED)
        if self.natural is not None:
            if text in ("帮助", "/帮助", "/help"):
                return Answer(HELP)
            if text in ("/取消", "停止", "清除追问"):
                return Answer(CANCELLED)
            if text in ("绑定", "/绑定", "绑定方法"):
                return Answer(NEED_PAIR if self.readonly else NOT_CONNECTED)
            pair = CODE.fullmatch(text)
            if (pair or text in ("解绑", "/解绑", "解除绑定")) and text != e.original.strip():
                return Answer(NEED_PAIR)
            if not pair and re.match(r"^/?绑定(?:\s|$)", text):
                return Answer(NEED_PAIR)
            native = (pair or text in ("解绑", "/解绑", "解除绑定") or e.text.startswith("/")
                      or (e.pending in SLOTS and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_ .+-]{0,99}", text)))
            if not native:
                return await self._natural(e)
        return await self._legacy(e, text)

    async def _legacy(self, e, text, *, negotiated=False):
        known = handbook(text)
        if known:
            return Answer(known)
        if text in ("绑定", "/绑定", "绑定方法"):
            return Answer(NEED_PAIR if self.readonly else NOT_CONNECTED)
        code = CODE.fullmatch(text)
        action = (
            ("bind", code[1])
            if code
            else ("revoke", "")
            if text in ("解绑", "/解绑", "解除绑定")
            else parse(text)
        )
        scoped = getattr(self.readonly, "scoped", False) is True
        if scoped and (action is None or action[0] not in ("today", "bind", "revoke")):
            # Never retry an invalid scoped request via the single-ledger parser.
            action = None
            decision = lookup(text, e.pending if e.pending in SLOTS else "")
            if isinstance(decision, Ask):
                return Answer(decision.question + " 3 分钟内可接着回复，发「取消」结束。", slot=decision.slot)
            if isinstance(decision, Read):
                action = decision.kind, decision.query, decision.coverage
            if isinstance(decision, str):
                return Answer(decision)
        if action is not None:
            if not self.readonly:
                return Answer(NOT_CONNECTED)
            try:
                return await self.readonly(e.subject, *action)
            except Exception:
                self.metrics["offline"] += 1
                return Answer(NOT_CONNECTED)
        if self.natural is not None and not negotiated:
            return Answer(HELP)
        if any(
            k in text
            for k in (
                "库存",
                "在途",
                "多少钱",
                "合同",
                "账号",
                "进度",
                "待办",
                "发货",
                "绑定",
                "口令",
                "密码",
                "密钥",
                "token",
                "凭据",
                "审批",
                "工资",
                "报销",
                "发票",
                "订单",
                "回款",
                "余额",
            )
        ):
            return Answer(HELP if self.readonly else NOT_CONNECTED)
        if self.assistant:
            return await self.assistant(e)
        return Answer(UNVERIFIED)

    async def finish(self, e, send):
        ref, ep = e.ref, e.epoch
        prior, state = "held", "withheld"
        try:
            if not self.valid(e):
                return
            answer = await asyncio.wait_for(self.answer(e), timeout=12)
            planned = answer if type(answer) is NaturalReply and self.natural is not None else None
            if planned:
                if not self._current(e):
                    return
                answer = Answer(planned.body, planned.check, RECHECK)
            if type(answer) is not Answer or not self.valid(e):
                return
            body = answer.body
            if answer.check:
                try:
                    current = await asyncio.wait_for(answer.check(), timeout=4)
                except Exception:
                    current = False
                if current is not True:
                    self.metrics["retracted"] += 1
                    if not answer.fallback:
                        return
                    body = answer.fallback
            if planned and not self._current(e):
                return
            if (
                not self.valid(e)
                or self.tick() < self.pause_until
                or type(body) is not str
                or not body.strip()
                or FORBID.search(body)
                or len(body.encode()) > 3200
                or "http:" in body.lower()
                or "https:" in body.lower()
                or "<@" in body
                or "![" in body
            ):
                return
            stream_id = secrets.token_hex(16)
            frame = {
                "cmd": wire.REPLY,
                "headers": {"req_id": e.req},
                "body": {
                    "msgtype": "stream",
                    "stream": {
                        "id": stream_id,
                        "content": body,
                        "finish": True,
                    },
                },
            }
            if not self.log.settle(ref, prior, "intent", ep):
                return
            prior = "intent"
            if not self.valid(e):
                return
            state = "unknown"
            self.metrics["replies"] += 1
            async with asyncio.timeout(8):
                got = await send(frame)
            if not self.valid(e):
                return
            wire.ack(got, e.req)
            state = "accepted"
        except wire.Rejected:
            if prior == "intent":
                state = "rejected"
                self.pause_until = self.tick() + 60
        except Exception:
            self.metrics["fault"] += 1
        finally:
            settled = self.log.settle(ref, prior, state, ep)
        if settled and state == "accepted" and planned and current is True:
            await notify(planned, self.metrics, stream_id)
        if settled and state == "accepted" and answer.slot and body == answer.body:
            try:
                self.dialogue.arm(e.subject, self.boundary(ep, e.subject, e.route), ref, answer.slot)
            except Exception:
                self.dialogue.rows.pop(e.subject, None)

    async def receive(self, frame, epoch, namespace, send):
        item = self.intake(frame, epoch, namespace)
        if item is None:
            return
        self.active += 1
        try:
            await self.finish(item, send)
        finally:
            self.active -= 1
        return self.log.state(item.ref)
