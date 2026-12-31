"""One turn of Hestia's local planning loop, independent of any ERP session.

A host must supply an authenticated, fresh, privacy-filtered Turn. Inference is
an injected async service, never given the origin, grants or read capability.
Tool adapters bind those facts out of band and must revalidate on delivery.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import unicodedata
from datetime import date
from copy import deepcopy
from dataclasses import dataclass, field

from office_semantic_profiles import PROFILES, CAPABILITIES, REVISION
from office_semantic_scope import Calendar, Limit, compile_scope, compile_entities, compile_reminder, resolve_company

# This is a second defence after the original channel's credential protection.
# Reject credentials, not words in isolation (e.g. teaching how to reset a password).
_SECRET = re.compile(
    r"-----BEGIN|<\||\|>|\[/?INST\]|"
    r"(?:access[_ -]?token|credential|cookie|密码|口令|令牌|密钥|验证码|银行卡号?|身份证号|"
    r"api[_ -]?key|secret|password|passwd)\s*(?:[:=]|是|为)\s*[^\s,，。]{2,}|"
    r"(?:Bearer\s+|gh[pors]_|sk-|xox[baprs]-)[-A-Za-z0-9_./+=]{10,}|"
    r"(?<!\d)(?:1[3-9]\d{9}|\d{15,19}[Xx]?)(?!\d)|[\w.+%-]+@[\w.-]+\.[a-z]{2,}|"
    r"(?:https?|ftp|file|ssh|wss?)://|(?:^|\s)/(?:etc|home|tmp|proc|var|root|srv)/",
    re.IGNORECASE,
)
_DENY_KEY = re.compile(r"^(?:tenant|user_id|employee_id|account|authorization|cookie|actor|"
                       r"token|jwt|password|identity|key_material|credential|sql|role_id|"
                       r"principal|session|openid|chatid|apikey|secret|ip_address|email)$", re.I)
_READS = {"todos", "orders", "activity", "document", "stock", "inbound", "production", "receipt"}
_OFFICE = {"reminder", "appointment", "precedent", "search", "source", "preview"}
_PREPARE = {"preview", "appointment", "reminder"}
_MAX_TIME = 55.0
_MODES = {"auto", "fast", "deep"}
_UNAVAILABLE = "本地模型暂时无法完成理解。还没有执行任何业务操作。可以稍后再问，或使用原单和回执查询。"


def _event(prefix):
    return prefix + secrets.token_hex(12)


def _require(test, message="当前结果无法安全核实，已停止本次处理。", reason="invalid"):
    if not test:
        raise Limit(reason, message)


def _copy(data, limit=24576):
    """Enforce the bounded data plane. Opaque handles never cross this boundary."""
    def check(obj, depth):
        _require(depth <= 10)
        if type(obj) is str:
            x = unicodedata.normalize("NFKC", obj)
            _require(all(c.isprintable() or c in "\r\n\t" for c in obj)
                     and not _SECRET.search(x),
                     "这段内容含受限信息或控制字符，请去除后再问。", "sensitive")
        elif type(obj) is dict:
            for key, v in obj.items():
                _require(type(key) is str and not _DENY_KEY.fullmatch(key))
                check(key, depth+1)
                check(v, depth+1)
        elif type(obj) is list:
            for v in obj:
                check(v, depth+1)
        else:
            _require(obj is None or type(obj) in (bool, int))
    check(data, 0)
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    _require(len(raw) <= limit, "本轮授权资料较长，请缩小范围后再试。", "size")
    return json.loads(raw)


def matches(spec, value):
    if spec["type"] == "object":
        return (type(value) is dict and set(value) == set(spec["properties"])
                and all(matches(schema, value[k]) for k, schema in spec["properties"].items()))
    if spec["type"] == "array":
        return (type(value) is list and len(value) <= spec["maxItems"]
                and all(matches(spec["items"], x) for x in value))
    return (spec["type"] == "string" and type(value) is str and
            ("enum" not in spec or value in spec["enum"]) and
            len(value) <= spec.get("maxLength", 256))


@dataclass(frozen=True)
class Turn:
    text: str
    calendar: Calendar
    tools: tuple = ()
    effort: str = "auto"
    context: tuple = ()   # approved excerpts only, in conversational order
    prior: dict | None = None  # reauthorised canonical filters, not a ticket
    aliases: str = ""
    constraints: str = ""
    timeout: float = _MAX_TIME
    tokens: int = 2048
    steps: int = 4
    organizations: tuple = ("A公司", "B公司")
    last_tool: str = ""
    org_codes: tuple = ()  # identity directory supplied by the authenticated host


@dataclass(frozen=True)
class ToolResult:
    state: str                 # ok, empty, partial, clarify, preview or unavailable
    text: str                  # deterministic, already permission-filtered display
    effective: dict            # actual filters from the tool
    evidence: dict             # separate minimal, privacy-filtered projection
    check: object              # async last-mile check, never sent to inference
    source: str = ""           # opaque public version reference, not a credential
    audit: dict = field(default_factory=dict, repr=False)  # optional synthetic observer only


@dataclass(frozen=True)
class Reply:
    state: str
    text: str
    events: tuple             # anonymous metrics, not private messages or parameters
    prior: dict | None = None


# This is the shared vocabulary of the typed query protocol. It describes
# proposals, never classifies an utterance or fills a field in the model's place.
_PERIODS = {
    "current": "未另指日期的当前待办快照", "today": "今天", "yesterday": "昨天",
    "this_week": "本周至今", "last_week": "上周", "this_month": "本月至今", "last_month": "上月",
    "comparable_months": "按本轮约定的两个月同期", "dates": "另行指定的日历日期",
    "same": "沿用前次日期", "unknown": "日期不确定",
}
_TIME_HELP = "相对时间属于 window，不属于额外限制。" + "，".join(
    f"{v}={k}" for k, v in _PERIODS.items()) + "。已经由字段表示的条件不要在 extra 重复。"
_DIMENSIONS = {
    "company": {"A": "仅A", "B": "仅B", "both": "两家公司", "default": "按默认公司范围"},
    "kind": {"sales": "仅销售", "purchase": "仅采购", "all": "业务类别没有限制"},
    "window": _PERIODS,
    "where": {"all": "未加履约筛选", "received": "已收齐", "not_received": "未收齐",
              "delayed": "已核实延期", "on_time": "已核实没有延期", "unfinished": "未完成",
              "draft": "草稿", "unshipped": "待发货，部分发货另列", "shipped": "已发货", "part_shipped": "部分发货",
              "arrived": "已到货", "part_arrived": "部分到货", "not_arrived": "未到货"},
    "compare": {"gt": "本期更多，即对照期更少", "lt": "本期更少，即对照期更多", "eq": "两期相等", "show": "仅展示对比",
                "none": "没有比较"},
}


# The host formats this from an inspected, incomplete request. It carries
# no business data. Only a complete host question in the immediately
# preceding answer can constrain the next read. Never parse employee prose,
# use this as a tool selection, or treat it as a quoted entity or proof.
_MISSING = {
    "stock": ("库存", "品名或型号"),
    "inbound": ("采购在途", "品名、型号或采购单号"),
    "production": ("生产进度", "工单号"),
    "document": ("单据状态", "单据编号"),
}


def _company_name(turn, company):
    return dict(A=turn.organizations[0], B=turn.organizations[1],
                AB="两家公司").get(company, "")


def _missing(turn, tool, company):
    subject, field = _MISSING[tool]
    return f"要查{_company_name(turn, company)}的{subject}，还需要{field}。请直接补充{field}。"


def _pending(turn):
    if not turn.context:
        return None
    last = turn.context[-1]
    if last.get("kind") != "chat" or last.get("excerpt"):
        return None
    return next((dict(capability=k, company=c) for k in _MISSING
                 for c in ("A", "B", "AB") if last.get("a") == _missing(turn, k, c)), None)


class Planner:
    """One instance per authenticated turn. No model-initiated side effects.

    infer(profile, payload), recheck(), call(tool, args) are awaitables.
    The optional observer receives safe structured traces, for offline synthetic
    testing only. The normal audit sink receives metadata without message text.
    """

    def __init__(self, turn, infer, recheck, call, *, observer=None, audit=None,
                 knowledge=None, now=time.monotonic):
        _require(isinstance(turn, Turn) and isinstance(turn.calendar, Calendar))
        _require(type(turn.tools) is tuple and set(turn.tools) <= CAPABILITIES.keys())
        _require(type(turn.text) is str and 0 < len(turn.text) <= 640
                 and turn.text.strip() and turn.effort in _MODES)
        _require(0 < turn.timeout <= _MAX_TIME and 0 < turn.tokens <= 4096
                 and 1 <= turn.steps <= 5 and len(turn.context) <= 10)
        _require(type(turn.organizations) is tuple and len(turn.organizations) == 2
                 and all(type(v) is str and 1 <= len(v) <= 28 for v in turn.organizations)
                 and len(set(turn.organizations)) == 2)
        _require(type(turn.org_codes) is tuple and len(turn.org_codes) in (0, 2)
                 and all(type(c) is str and c.isascii() and c.isalnum() and 2 <= len(c) <= 16
                         for c in turn.org_codes))
        self.turn = deepcopy(turn)
        self.pending = _pending(turn)
        self.infer, self.recheck, self.call = infer, recheck, call
        self.observer, self.audit, self.knowledge = observer, audit, knowledge
        self.now, self.started = now, False
        self.deadline = now() + turn.timeout
        self.events, self.checks, self.seen = [], [], set()
        self.roots, self.uses, self.cost = set(), 0, 0
        self.effort = "deep" if turn.effort == "deep" else "fast"
        self.history = []
        self.prior = None

    def _emit(self, typ, *, inspect=None, **safe):
        event = {"type": typ, "event": _event(typ[0].upper()), **safe}
        self.events.append(event)
        if self.audit:
            self.audit(deepcopy(event))
        if self.observer:
            self.observer(deepcopy({**event, **(inspect or {})}))

    async def _guard(self):
        _require(self.now() < self.deadline, "本轮时间已到，未执行任何业务操作。", "deadline")
        _require(await self.recheck() is True,
                 "会话或可见范围已变化。请重新打开本人会话。", "revoked")

    async def _ask(self, profile, *, evidence=None, extra="", tools=None):
        await self._guard()
        t = self.turn
        _require(self.cost < t.tokens and self.uses < 10,
                 "本轮核实预算已用完，尚无完整结论。", "budget")
        self.uses += 1
        spec = PROFILES[profile]
        # Let the model identify any restriction first. Supplying a target
        # company for extraction can bias an unresolved reference toward it.
        extracting = profile in ("entities", "scope", "personal", "inspect")
        policy = t.calendar.describe(include_default=not extracting) + t.aliases + t.constraints + extra
        # Choose the output budget from the authenticated host's delivery
        # deadline. It must not change the plan, tool arguments or read scope.
        if profile == "plan":
            policy += ("answer、clarify 为终点。只需文字时不取数，需实时资料再撰写时先查后写。"
                       "只阅读资料不表示持续跟踪，委托今后留意变化用提醒能力。")
            if t.context:
                policy += ("据最近问答理解简答、改口和选项。刚问缺项，名词、编号或日期可补齐原查询，继续查，不当作科普。"
                           "保留未改条件。换公司保留对象；续查具体商品补货用 inbound，统计换角度也应重查。有新任务则以新要求为准。")
        if profile == "compose":
            # A planning calendar describes retrieval defaults, not a topic.
            # Prevent unrelated accounting periods, company codes and filters
            # from leaking into the writing/translation step.
            policy = t.constraints + extra
            if t.context:
                policy += ("从 recent 最后一问一答找出当前谈论的事。对方同时选择时，对上次提供的所有选项逐项展开，"
                           "用具体示例或成稿，不能只重复选项。用户编号指先前的选项，若顺序明确就直接办理文字任务。"
                           "仅在真有不同指代时追问，不要套用其他话题或引入未提过的业务。")
            policy += ("本轮没有任务授权或登记回执，不得答应替人持续观察、主动发消息或以后自动处理。"
                       "如需后续跟进，先问清对象、触发条件和截止时间，并明确尚未设置。排除、限定条件也不等于已有委托。不能承诺日后检查或联系。"
                       "翻译、改写时，先认清原话的说话人、听话人、执行者、接收者四个角色。"
                       "请求别人做事不能写成说话人自己去做，引用里的我、你保持原视角。"
                       "命令、拒绝、不要做的事、先后顺序、前提和例外必须逐条保留。成稿不增加保证、事实或旁白。"
                       "咨询方法时直接给能照做的步骤，交代从哪里开始、关键操作和怎样检查结果。需要比较时逐一讲解区别和用法。"
                       "接续对话先读前文，按最新更正、补充和已选范围调整。改写须保留未改部分，材料在前文时直接加工。"
                       "缺少材料才请他贴原文或说明来源。实际缺少关键条件时只追问该条件。"
                       "不复述内部引用占位符，不索取个人信息。敏感登录资料仅用‘登录信息’概括，菜单路径用 → 表示。")
            if self.history:
                policy += ("紧接着已经核验并呈现的资料，只完成余下的文字任务。"
                           "事实与执行状态由宿主另行显示。本段禁止说明查到、没查到、能否访问、是否有数据。"
                           "尤其不要用自述查询能力作为开头或结语，不另作任何跟进承诺。")
        if profile in ("compose", "explain"):
            policy += ("直接给出清晰的正文，保留问题中的关键条件。示例使用纯文本，不输出链接或图片。"
                       "即时消息只写一条短答。先给结论和必要步骤，通常 2 到 4 句，限 120 个汉字或 60 个英语单词。"
                       "日期写 YYYY-MM-DD；举例时将文件名与扩展名分开写。逐项回应明确要求，无需背景铺垫、重复总结或发挥。未展开的内容可接着讲。"
                       if t.timeout <= 20 else
                       "直接回应，避免重复题意。多个方案给简短标题便于后续指代。优先完整回答，约 420 个汉字或 220 个英语单词内写完。")
        context = {"recent": list(t.context), "last_scope": t.prior}
        if profile == "plan" and self.knowledge and "knowledge" in t.tools:
            evidence = {"reference_titles": list(self.knowledge.index().values())}
        if profile in ("plan", "entities", "scope", "personal", "inspect"):
            if self.pending:
                evidence = dict(evidence or {}, awaiting=self.pending)
                policy += "awaiting 是刚才追问的缺项所属业务和公司，答复补充信息时沿用，不能替代同事新要求。"
            if t.prior and t.last_tool in _READS:
                evidence = dict(evidence or {}, previous_capability=t.last_tool)
        payload = _copy({"current": t.text, "context": context, "clock": t.calendar.today.isoformat(),
                         "tools": tools if tools is not None else {k: CAPABILITIES[k] for k in t.tools},
                         "policy": policy, "evidence": evidence,
                         "budget": {"effort": self.effort, "tokens": min(768, t.tokens - self.cost)}})
        self._emit("request", profile=profile, revision=REVISION, effort=self.effort)
        response = await self.infer(profile, payload)
        _require(type(response) is dict and response.get("ok") is True, _UNAVAILABLE, "model")
        output = response.get("output")
        ref = response.get("event")
        _require(type(ref) is str and re.fullmatch(r"[A-Za-z0-9]{6,46}", ref)
                 and ref not in self.roots, _UNAVAILABLE, "model_event")
        self.roots.add(ref)
        count = response.get("completion_tokens")
        _require(type(count) is int and 0 < count <= 768, _UNAVAILABLE, "usage")
        self.cost += count
        _require(matches(spec["schema"], output), _UNAVAILABLE, "invalid_output")
        out = _copy(output, 12288)
        meta = {k: v for k in ("ms", "prompt_tokens", "completion_tokens")
                if type(v := response.get(k)) in (int, float) and v >= 0}
        self._emit("model", profile=profile, event="M" + ref, effort=self.effort,
                   inspect={"output": out}, **meta)
        await self._guard()
        _require(self.cost <= t.tokens, "已到本轮生成上限，请分开提问。", "budget")
        return out

    async def _finish(self, state, text):
        await self._guard()
        for check in self.checks:
            _require(await check() is True, "依据或权限已变化，本轮结果已作废，请重新查询。", "stale")
        await self._guard()
        _require(type(text) is str and bool(text.strip()) and len(text) <= 3000
                 and (self.turn.timeout > 20 or len(text.encode("utf-8")) <= 3000),
                 "回复超出可见范围，请缩小条件重新查询。", "size")
        self._emit("ready", state=state, calls=self.uses, completion_tokens=self.cost)
        return Reply(state, text, tuple(self.events), self.prior)

    async def run(self):
        _require(not self.started, reason="replay")
        self.started = True
        try:
            async with asyncio.timeout(max(0.001, self.deadline - self.now())):
                return await self._plan()
        except Limit as stop:
            self._emit("stop", reason=stop.code)
            state = ("degraded" if stop.code in {"model", "model_event", "deadline", "budget",
                                                 "invalid_output", "usage", "loop", "unsupported", "size"}
                     else "refused" if stop.code in {"sensitive", "invalid", "stale", "revoked", "denied"}
                     else "clarify")
            return Reply(state, stop.message, tuple(self.events))
        except (TimeoutError, OSError, ConnectionError):
            self._emit("stop", reason="offline")
            return Reply("degraded", "服务暂时未响应，本轮没有可核实的结果。请稍后再试。", tuple(self.events))


    async def _knowledge(self):
        _require(self.knowledge, "暂时缺少获准的业务说明。", "unsupported")
        index = self.knowledge.index()
        choice = await self._ask("knowledge", evidence=index)
        refs = choice["refs"]
        _require(len(set(refs)) == len(refs) and all(k in index for k in refs))
        if not refs or choice["coverage"] == "missing":
            raise Limit("unsupported", "现有获准资料不足以回答这个问题。可以补充相关资料或问题范围。")
        data = self.knowledge.read(refs)
        _require(type(data) is dict and list(data) == refs)
        self._emit("host", action="read", tool="knowledge", inspect={"args": choice})
        summary = await self._ask("explain", evidence={"sources": data, "coverage": choice["coverage"]})
        _require(set(summary["refs"]) == set(refs) and len(summary["refs"]) == len(refs),
                 "说明与引用的资料未能对应，请重新核对。", "stale")

        async def current():
            return self.knowledge.read(refs) == data
        self.checks.append(current)
        self._emit("citation", inspect={"refs": refs, "sources": data})
        partial = choice["coverage"] == "partial" or summary["sufficient"] == "no"
        prefix = "现有资料只支持部分说明。\n" if partial else ""
        return prefix + _answer(summary["text"], short=self.turn.timeout <= 20) + "\n依据：" + "、".join(index[k] for k in refs)

    def _directory_matches(self):
        # Names can refer to excluded parties or counterparties. The
        # directory supplies possible referents, never an approved scope.
        t = self.turn
        names = {i for i, name in enumerate(t.organizations)
                 if name.casefold() in t.text.casefold()}
        codes = {i for i, code in enumerate(t.org_codes)
                 if re.search(r"(?<![a-z0-9])" + re.escape(code) + r"(?![a-z0-9])",
                              t.text, re.ASCII | re.IGNORECASE)}
        return names | codes

    def _directory_reference(self):
        return bool(self._directory_matches())

    async def _detail(self, tool, profile):
        calendar_query = profile in ("scope", "personal")
        guide = _TIME_HELP if calendar_query else ""
        if calendar_query:
            guide += ("区分检索条件和呈现偏好。分组、汇总、列出张数和展示状态由工具提供，无需填 extra。"
                      "只有会改变入选行的额外限制才填 extra，且不得重复其他字段已表达的条件。"
                      "要求说明依据、数据时点、已知和未知、各组小计等都不改变入选行，不应填 extra。")
        if profile == "personal":
            guide += ("时间由同事的表述决定。指定今天要填 today，同样尊重其他明确日期；"
                      "只有未给日期、查询当前待办时才填 current。")
        elif profile == "scope":
            guide += ("window 仅表示下单的时间段，履约筛选反映当前核实结果。"
                      "另有限定履约发生日期、历史时点或特定对象需在 extra 中保留。"
                      "比较时还原谁多谁少，gt 本期张数大于对照期，lt 本期张数小于对照期。"
                      "当对照期在前，先以本期为主语转述再选方向，不能沿用反向符号。")
        elif profile == "entities":
            guide = ("一个名称中有规格修饰语、数字、括号、连接符或中英文混合时，仍整体保留为一个 name。"
                     "只有确实并列的不同对象才拆行。呈现要求放入 display，来源与时点说明不属于 extra 筛选。")
            guide += ("仅换公司或接着查同物品的另一业务时用 selection=same、items 留空，保留全部对象。"
                      "把补答的品名作为 literal，沿用未改公司，按 A 或 B 填。单问某公司另一方就是不同的那家。")
        # A model can use the same symbol for "not specified" and "not
        # identifiable". Keep the distinction visible before displaying any
        # defaults; inference decides what the person meant in this turn.
        intent_scope = (
            "先还原用户要查的集合。区分没有限制和限制不清。"
            "若只要其中一方、某个未明确的对象或用指代而上文不能唯一定位，company 必须 unknown。"
            "未提及公司且不沿用上文才用 default；明确两家都要才用 both。"
            "只查一方要填相应 A 或 B，即使名称被简写、在句中作修饰或只给代号也须保留。"
            "按本轮公司目录消歧，不能把自称、收货对象、产品名称当成查询范围。"
            "若排除其中一方，取另一方。补充、改口时仅更改说到的条件。")
        if calendar_query:
            intent_scope += (
                "再独立决定业务类别。要限定某一类却不能判断具体类别时，kind 必须 other。"
                "没有限定的订单总览含采购和销售，填 all。只指一种时仅查那一种。"
                "日期与状态互不替代。仅改其他条件时沿用原时段。")
        dual = len(self._directory_matches()) == 2
        if dual:
            intent_scope += (
                "current 涉及目录 A、B。逐家判断在原话中扮演的角色。"
                "并列要求查 A 与 B 时 company=both，顺序不影响集合，不能只取首家或末家。"
                "区分并列查询、排除、改口以及往来方。不能按名称出现次数选择公司。")
        guide = intent_scope + guide
        tools = {tool: CAPABILITIES[tool]}
        intent = await self._ask(profile, evidence={"need": tool}, extra=guide, tools=tools)
        for attempt in range(2):
            # A semantic double check, never a keyword or regex-based second router.
            evidence = {"need": tool, "proposal": intent}
            checks = ""
            if calendar_query:
                evidence["meaning"] = {k: catalog.get(intent[k], intent[k])
                                       for k, catalog in _DIMENSIONS.items() if k in intent}
                checks = ("meaning 为提议各字段的说明。相对日期由宿主换算，不能要求对方再提供年月日。"
                          "默认范围在未指定时有效；词义相符且没有丢条件时选 accept 和 none。"
                          "公司范围与业务类别分别核对。比较时先统一主语为本期，另一期方向相反。"
                          "仅当措辞存在实际歧义时追问。若仅因显示要求而多加了 extra，应 revise/other；实质限制必须保留。")
            elif profile == "entities":
                checks = ("对照原文逐个核对连续、完整的名称。将同一品名拆成多个品种、漏限定词或者合并不同对象时选 revise/object。"
                          "确有独立并列的物品才需要拆开，包括省略重复动词的物品。"
                          "呈现方式只控制 display；不能遗漏真实的筛选限制。")
                evidence["meaning"] = {"selection": "沿用已核实的物品" if intent["selection"] == "same"
                                        else "逐项按原文查询"}
                checks += ("本项只核实需要的物品或编号和公司。缺对象时允许空列表继续追问。"
                           "要求展示来源、时点或分项不改变检索集合，不视为额外筛选条件。"
                           "若仅因呈现要求误填 extra，应 revise/other。"
                           "换到另一家公司只指上次单一公司的另一方；转查已知品种的不同业务要保留对象。")
            prior = self.pending or self.turn.prior
            prior_company = prior.get("company") if prior else None
            if calendar_query and intent["kind"] == "all":
                evidence["meaning"]["kind"] = "查销售和采购，未限定类别时这样查"
            if intent["company"] != "unknown":
                try:
                    target = resolve_company(intent["company"], self.turn.calendar, prior_company)
                except Limit:
                    target = ""
                evidence["meaning"]["company"] = {"A": "只查 A", "B": "只查 B",
                                                   "AB": "同时查 A 与 B"}.get(target, "公司待明确")
            # Treat absence of a restriction as a positive assertion to
            # check. Never imply an uncertain selection authorises a union.
            if intent["company"] == "default":
                evidence["meaning"]["company"] += "，此提议断定原话没有公司限制，也不需沿用上次范围"
            checks = ("先读 current 再核 meaning。独立确定公司，不从默认规则倒推需求。"
                      "原话只允许查单方却无法唯一定位，或范围指代缺少前文，必须 clarify/company。"
                      "有可定位的单方限定而提议两方或错方，必须 revise/company。"
                      "明确排除一方等同于只查另一方。完全没有指定查询公司与指定不清是不同的情形。"
                      "目录中名称、代号、简称所指的账套相同。") + checks
            if calendar_query:
                checks += ("对业务类别也独立核对。限定一个类别而无法确认具体类别，必须 clarify/kind。"
                           "普通订单概况没有类别限制则保留 all，不自行缩小。"
                           "只改展示方式保留时段。确实缺日期可接受 unknown，宿主会问。"
                           "自然月以日历为准，最近一个完整月份为上月。")
            # A quote marks possible boundaries. It does not turn a pair
            # of names into one search or introduce any extra read.
            if profile == "entities" and len(intent["items"]) > 1:
                quoted = [item["name"] for item in intent["items"]]
                text = self.turn.text
                if all(part and text.count(part) == 1 for part in quoted):
                    left = min(text.index(part) for part in quoted)
                    right = max(text.index(part) + len(part) for part in quoted)
                    if 0 < right - left <= 120:
                        evidence["original_span"] = text[left:right]
                checks += ("先独立读 original_span 及它在原话中的用法，逐个判断提议的名称能否独立成立。"
                           "名称内部也可能含有连接成分，不要把一个名称拆成残词。"
                           "若整体才是完整品名，选 revise/object；确实并列的多个品种须逐一保留。"
                           "两种解释都成立而无法确定时选 clarify/object。")
            if profile == "scope" and intent["window"] == "comparable_months":
                checks += ("先从原文确定哪一个月被问作较多的一方。比较的基准固定为上月，"
                           "gt 只表达本月张数 > 上月张数，lt 只表达上月张数 > 本月张数。"
                           "注意句子主语可以是上月。语序、疑问句和方向分开核对，"
                           "主语与基准互换时不等号也要反转。方向相反必须 revise/comparison。")
            if intent["company"] in ("A", "B"):
                omitted = "B" if intent["company"] == "A" else "A"
                evidence["meaning"]["company"] += "，完全排除 " + omitted + "，不计入其任何记录"
                checks += ("只查一方必须有依据。核对原文里所有同级的主体，注意省去‘公司’等后缀的简称。"
                           "哪怕只取一个合计数也要覆盖每个并列主体。两个主体都要查却只取其一时必须 revise/company。"
                           "若另一方是被排除项或往来对象，保留单方。")
            if dual:
                checks += ("原文涉及两个目录条目。逐家检查原文要求纳入或排除，"
                           "若两方同为查询主体而提议仅查一家，必须 revise/company。"
                           "若另一方只是收发对象、被排除或被更正掉，不要把它加回。")
            verdict = await self._ask("inspect", evidence=evidence, extra=checks, tools=tools)
            if verdict["verdict"] == "accept":
                # A default proposal declares that no company was specified.
                # Direct directory references contradict that assumption.
                # They are not intents (e.g. negation or a trading partner):
                # never infer a target, change the tool, or authorise a read.
                if intent["company"] == "default" and self._directory_reference():
                    self._emit("blocked", tool=tool, reason="unresolved_reference")
                    raise Limit("company", "提到了公司，但还没核准查询范围。请问只看哪一家，还是两家都看？")
                return intent
            field = verdict["field"]
            self._emit("inspect", action=verdict["verdict"], field=field)
            if attempt or verdict["verdict"] != "revise":
                label = {"company":"公司", "kind":"业务类别", "window":"日期范围", "status":"履约状态",
                         "comparison":"比较口径", "object":"要查的对象"}.get(field, "查询范围")
                raise Limit("scope", f"请再确认一下{label}，以免我查错。")
            revision = {"need": tool, "unconfirmed": intent, "review_field": field}
            repair = f"复核 {field}。上次的值不一定正确，从本轮原话和必要前文重新推导，尤其注意相反含义，不丢其他限定。"
            if field == "object" and evidence.get("original_span"):
                revision["original_span"] = evidence["original_span"]
                repair += "核实原跨度 original_span 是一个完整名称还是多个独立名称，不能省略名称中间的文字。"
            if field == "company":
                repair += ("按名称和简称逐一还原并列主体，保留排除与改口。"
                           "若需把两个主体一起计入，选 both；没有指明是哪一家时不要猜。")
            if field == "comparison":
                repair += ("从哪一方较多重新推导。问上月更多对应 lt，问本月更多对应 gt。"
                           "较少的命题把双方交换为等价的较多命题。")
            intent = await self._ask(profile, evidence=revision, tools=tools, extra=guide + repair)

    async def _arguments(self, tool):
        prior = self.turn.prior
        calendar = self.turn.calendar
        evidence = {"need": tool}
        if tool in ("orders", "todos", "activity"):
            intent = await self._detail(tool, "scope" if tool == "orders" else "personal")
            if tool != "orders":
                intent.update(where="all", compare="none")
            if intent["window"] == "dates":
                dates = await self._ask("dates", evidence=evidence)
                _require(dates["quote"] and dates["quote"] in self.turn.text,
                         "请确认查询的起止日期。", "period")
                intent.update(start=dates["start"], end=dates["end"])
            return compile_scope(tool, intent, calendar, prior)
        if tool in ("stock", "inbound", "production", "document"):
            intent = await self._detail(tool, "entities")
            active = self.pending if self.pending and self.pending["capability"] == tool else None
            if active:
                # A still-open company context can narrow a follow-up. It
                # cannot supply a missing name or a new query by itself.
                prior = {"company": active["company"]}
            old = prior.get("company") if prior else None
            if ((active or self.turn.last_tool in _MISSING) and old in ("A", "B")
                    and intent["company"] == "default" and calendar.default_company != old):
                raise Limit("company", f"继续查{_company_name(self.turn, old)}，还是两家公司都看？")
            try:
                return compile_entities(intent, self.turn.text, calendar, prior)
            except Limit as stop:
                if stop.code != "object":
                    raise
                company = resolve_company(intent["company"], calendar, old)
                raise Limit("object", _missing(self.turn, tool, company)) from None
        if tool == "reminder":
            return compile_reminder(await self._ask("reminder", evidence=evidence))
        if tool == "appointment":
            return await self._ask("appointment", evidence=evidence)
        if tool in ("precedent", "search", "source"):
            return await self._ask("lookup", evidence={"need": tool, "observed": self.history})
        # Native receipt resolution and preview selection belong to a trusted
        # adapter. It receives the authenticated Turn, never generated commands.
        _require(tool in ("receipt", "preview"))
        intent = await self._ask("native", evidence=evidence)
        allowed = ("result", "progress") if tool == "receipt" else ("prepare", "resume")
        _require(intent["intent"] in allowed, "想查看已有进度，还是准备一份新的办理预览？", "object")
        return intent

    async def _use(self, tool, args):
        identity = (tool, json.dumps(args, sort_keys=True, ensure_ascii=False))
        # A second proposal for the same capability is not permission to
        # replace the first scope. Multi-item reads use one structured call.
        _require(identity not in self.seen and len(self.seen) < self.turn.steps
                 and not any(key == tool for key, _ in self.seen),
                 "本轮已核对该项。另查其他条件时，请补充希望调整的范围。", "loop")
        self.seen.add(identity)
        action = "propose" if tool in _PREPARE else "lookup_receipt" if tool == "receipt" else "read"
        self._emit("host", action=action, tool=tool, inspect={"args": args})
        await self._guard()
        result = await self.call(tool, deepcopy(args))
        await self._guard()
        _require(isinstance(result, ToolResult) and callable(result.check))
        _require(result.state in ("ok", "empty", "partial", "clarify", "preview", "unavailable", "denied"))
        if result.state in ("unavailable", "denied"):
            raise Limit("denied" if result.state == "denied" else "unsupported", result.text)
        _require(scope_covers(args, result),
                 "服务返回的范围和这次提问不一致，没有使用这份结果。", "stale")
        _require(result.state != "preview" or tool in _PREPARE or tool == "receipt")
        _require(await result.check() is True, "资料或权限已经变化，请重新核实。", "stale")
        self.checks.append(result.check)
        self._emit("tool", tool=tool, state=result.state,
                   inspect={"effective": result.effective, "result": result.audit,
                            "access": "rechecked", "effect": "read_only"})
        self.history.append(_copy({"capability": tool, "state": result.state,
                                   "effective": result.effective, "version": result.source,
                                   "evidence": result.evidence}, 6000))
        if tool in _READS and result.state in ("ok", "empty", "partial"):
            self.prior = deepcopy(args)
        return result

    async def _plan(self):
        proposal = await self._ask("plan")
        if self.turn.effort == "auto":
            self.effort = proposal["effort"]
        self._emit("selection", tool=proposal["next"], requested=self.turn.effort,
                   proposed=proposal["effort"], effort=self.effort)
        todo = [proposal["next"], *proposal["remaining"]]
        _require(len(set(todo)) == len(todo) and len(todo) <= self.turn.steps,
                 "这些步骤需要拆开核实，请先指定一件事。", "budget")
        pieces = []
        state = "answer"
        pending = []
        while todo:
            tool = todo.pop(0)
            if tool in ("answer", "clarify"):
                self._emit("host", tool=tool, action=tool)
                output = await self._ask("compose", evidence=self.history or None, tools={},
                                         extra="如果是咨询且有多种合理解释，先给各方案关键做法，再请对方选择。有实际影响时务必问清，不能擅自动作。" if tool == "clarify" else "")
                if output["kind"] == "clarify" or tool == "clarify":
                    state = "clarify"
                pieces.append(_answer(output["text"], short=self.turn.timeout <= 20))
                # Conversation envelopes have no authority to trigger a read,
                # even when a generated remaining[] happens to name one.
                if todo:
                    self._emit("blocked", tool=tool, reason="terminal")
                    pieces.append("本次只处理了已说明的内容。若还需要查询，请确认要查的范围。")
                    state = "clarify"
                break
            if tool not in self.turn.tools:
                self._emit("blocked", tool=tool, reason="unavailable")
                pending.append(CAPABILITIES[tool])
                continue
            if tool == "knowledge":
                pieces.append(await self._knowledge())
                continue
            args = await self._arguments(tool)
            result = await self._use(tool, args)
            if result.state == "clarify":
                if tool in _READS:
                    # A question from the authority is a terminal, fact-free
                    # response. Check it with the model but never reinterpret
                    # it as a different search, a wider scope or a receipt.
                    decision = await self._ask("review", evidence=self.history,
                                               extra="查询需要补充条件。核对缺失之处，选 clarify，不再申请其他读取。")
                    self._emit("review", tool=tool, action=decision["next"])
                    if decision["next"] != "clarify":
                        self._emit("blocked", tool=tool, reason="clarification_required")
                state = "clarify"
                pieces.append(result.text)
                break
            if tool in _PREPARE or (tool == "receipt" and result.state == "preview"):
                _require(result.state == "preview")
                state = "propose"
                pieces.append(result.text)
                continue
            decision = await self._ask("review", evidence=self.history,
                                       extra="尚待完成的步骤：" + "、".join(todo))
            self._emit("review", tool=tool, action=decision["next"])
            nxt = decision["next"]
            if nxt == "clarify":
                pieces.append(_answer(decision["question"], short=self.turn.timeout <= 20))
                state = "clarify"
                break
            if nxt == "limited":
                _require(result.state == "partial",
                         "现有结果还不能回答原问题，未替换查询条件。", "unsupported")
            if result.state != "partial" and any(k == nxt for k, _ in self.seen):
                # Only present the original verified result. A review
                # cannot add a different filter to a completed query.
                self._emit("blocked", tool=nxt, reason="already_read")
                nxt = "present"
            if nxt not in ("present", "limited"):
                _require(nxt in self.turn.tools and nxt not in _PREPARE,
                         "还需要当前不可用的依据，尚未得到完整结论。", "unsupported")
                if nxt not in todo:
                    todo.insert(0, nxt)
            if state == "answer":
                state = "read"
            pieces.append(result.text)
        if pending:
            pieces.append("当前还无法完成：" + "；".join(pending) + "。相关操作未执行。")
            if len(pieces) == 1:
                state = "degraded"
        return await self._finish(state, "\n\n".join(pieces))


_FILE_EXAMPLE = re.compile(
    r"(?:(?<![a-z0-9_.@/\\])\x60([\w -]{1,64})|(?<![\w.@/\x60\\])([\w-]{1,64}))"
    r"(\.(?:docx?|xlsx?|pptx?|csv|txt|pdf|tsv|odt|ods))(?(1)\x60)(?![a-z0-9_./\\])", re.I)


def _show_filename(match):
    """In short text, show the name and the suffix separately, without a link."""
    def calendar_label(found):
        try:
            return date.fromisoformat(found[0]).isoformat()
        except ValueError:
            return found[0]

    stem = match[1] or match[2]
    stem = re.sub(r"(?<![a-z0-9])20[0-9]{6}(?![a-z0-9])", calendar_label, stem, flags=re.I)
    return f"「{stem}」＋「{match[3]}」"


# Only the authenticated host renders sources and receipts. This check is
# exclusively on generated prose (including follow-up questions). It cannot
# classify employee text, pick a tool, change its filters or grant access.
_SOURCE_LABEL = re.compile(
    r"(?im)(?:^|[\n。！？；])\s*(?:[-+*>#•\d.()\[\]【】]\s*){0,8}"
    r"(?:(?:数据|资料|参考|引用)?(?:依据|来源|出处)|参考文献|引用(?:资料)?|sources?|references?|citations?)"
    r"[\s*_]*:|(?:【|\[)(?:来源|引用|依据|[KS]\d+)(?:[:\s]|】|\])")
_OPERATION = (r"(?:设置|登记|记账|过账|扣账|提交|发送|发出|审批|批准|删除|撤销|转账|"
              r"建立|创建|通知|查到|确认|办理|安排|预约|开启|订阅|下发|取消|启用|支付|生效)")
_RECEIPT = re.compile(
    r"(?:我|系统|本人|后台|助手|Hestia|提醒|任务|预约|邮件|消息|订单|审批|库存|申请|通知|操作)"
    r"(?:刚刚|刚才|给你|帮你|为你|现|也|都|已经|已|成功){0,5}"
    r"(?:已|成功|完成了|查到|核实了|刚刚)(?:经|为你|帮你|替你|自动|成功){0,3}" + _OPERATION +
    r"|(?:^|[。；,，;!\n:])(?:现已|已|已经)(?:为你|帮你|自动|成功){0,3}" + _OPERATION +
    r"|" + _OPERATION + r"(?:好了|成功(?:了)?|完毕|完成)(?=$|[!。;\n,，])"
    r"|(?:我|系统|助手|Hestia)(?:会|将|已经开始)(?:一直|继续|持续|自动|按时|届时|定期|替你|帮你|为你){0,4}"
    r"(?:跟进|观察|留意|监控|提醒|通知|推送|发送|盯)"
    r"|(?<!不)(?:会|将)自动(?:提醒|通知|推送|发送)(?:您|你)"
    r"|(?:我|系统|助手|Hestia)(?:会|将|一定会|来|负责|帮你)(?:在|等|到|从|每|一旦|后续|之后|届时|明|今|定时|第一时间|随时|及时|持续)"
    r"[^,，。!？;]{0,28}?(?:跟进|留意|通知|推送|提醒|发给|发送|联系|监控|告诉|反馈|回复|盯)"
    r"|(?:^|,)(?:届时|到时|后续|一旦|收到后|有消息|有进展)(?:我)?(?:会|将)(?:及时|立即|主动|再|第一时间|自动){0,3}"
    r"(?:通知|告诉|提醒|联系|发给|回复|反馈|推送)(?:给)?(?:您|你)", re.I)
# Future promises can hide behind an exclusion in the first clause or
# omit the subject in the second. Screen generated assertions only. A
# prose response has no scheduling ticket and cannot activate a watch.
_NOTICE = (r"(?:通知|告知|告诉|提醒|发给|推送|联系|反馈|报信)")
_NOT_SENT = re.compile(
    r"(?:无法|不能|不会|并未|不再|暂不|不提供|不负责|不做|不)"
    r"(?:再|自动|主动|及时|直接|立刻|向您|向你|帮你|为你|给你){0,3}" + _NOTICE)
_NO_WATCH = re.compile(
    r"(?:我(?:们)?|助手|Hestia)"
    r"(?:一定|仅|只|都|也|将|会|负责|来|帮你|替你|为你|给你|到时|届时|再|持续|立即|马上|及时|主动|自动|一直|第一时间){1,6}"
    r"(?:留意|跟进|发送|发给|提示|盯|监测|监控|推送|提醒|通知|告知|告诉|反馈|联系|报信)"
    r"|(?:^|[,。;!?\n])(?!(?:如果|若|当|在)?(?:你|您|员工|对方))"
    r"(?:(?:我(?:们)?|助手|Hestia)(?:会|将|只|仅){0,3})?"
    r"(?:只|仅|等|待|当|在|如果|一旦|无论|只要|直到|有|到了|达到|其余|其他|剩下|全部)"
    r"[^。;!?\n]{1,46}?(?:再|就|才|便|会|将|立即|马上|及时|第一时间|届时|都|后|时|则|我来|我给你|我帮你|我为你)"
    r"(?:会|再|才|都|将|自动|及时|立刻|立即|主动|第一时间|马上|给你|向你|为你){0,4}"
    + _NOTICE + r"(?:给)?(?:你|您|大家|(?=$|[,。;!?\n]))"
    r"|(?:^|[,。;!?\n])(?:届时|我来|到时|将会|一定会|我会|会|将|保证|都将|都会|我负责)"
    r"[^,。;!?\n]{0,34}?" + _NOTICE + r"(?:给)?(?:你|您|大家)", re.I)
_EN_RECEIPT = re.compile(
    r"\b(?:i(?:['’]ve| have| already)?|we(?:['’]ve| have)?|has been|was|successfully)\s+"
    r"(?:(?:already|successfully|just)\s+){0,2}"
    r"(?:sent|scheduled|confirmed|approved|posted|registered|submitted|cancelled|canceled|set up|booked)\b"
    r"|\b(?:i|we)(?:['’]ll| will)\s+(?:(?:keep|automatically|continue to)\s+){0,2}"
    r"(?:remind|alert|notify|monitor|monitoring|follow up|watch|watching|keep you posted|"
    r"keep an eye|let you know|get back to you|send you (?:a|the) reminder)\b", re.I)


def _check_prose(text):
    normalized = unicodedata.normalize("NFKC", text)
    visible = "".join(c for c in normalized if unicodedata.category(c) != "Cf")
    _require(not _SOURCE_LABEL.search(visible),
             "没有可核实的资料引用。请指定希望参考的文件或资料。", "invalid")
    compact = re.sub(r"[ \t*_~\x60]", "", visible)
    # A conditional in a how-to or a question about a status is not an
    # assertion. Keep any later independent clause subject to the guard.
    clauses = re.split(r"[。!?\n;]+", compact)
    def claim(clause):
        if clause.startswith(("若", "如果", "假如")):
            _, _, clause = clause.partition(",")
        return bool(_RECEIPT.search(clause))
    _require(not any(map(claim, clauses)) and not _EN_RECEIPT.search(visible),
             "没有核实到正式回执，不能确认操作是否完成。", "invalid")
    # Mask only the negated notification verb in this check. Keep a
    # following positive commitment visible, including across commas.
    _require(not _NO_WATCH.search(_NOT_SENT.sub("。", compact)),
             "尚未登记后续提醒。请确认要关注的对象、触发条件和截止时间。", "unconfirmed")


def _answer(text, *, short=False):
    _require(type(text) is str and text.strip() and len(text) <= 1500)
    _check_prose(text)
    # Formatting only, after the data-plane check. Never transform input,
    # a tool observation, a credential or a signed native card.
    text = text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(2)
    if short:
        # Preserve punctuation without creating an image introducer under
        # compatibility normalization. Complete media markup stays blocked.
        if not re.search(r"[!！]\[[^\n\]]*\]\s*[\[(]", unicodedata.normalize("NFKC", text)):
            text = text.replace("！[", "！ [").replace("！［", "！ ［")
        # Keep the channel's URL, path, credential and attachment checks unchanged.
        text = _FILE_EXAMPLE.sub(_show_filename, text)
    return text.strip()


# Only host-created, per-turn aliases cross the inference boundary. A quotation
# may be resolved back to a literal identifier, never to a principal or grant.
_BUSINESS_ID = re.compile(
    r"(?i)(?<![a-z0-9])(?:ALP|BRV)[-_][a-z0-9]+(?:[-_/][a-z0-9]+)+|"
    r"(?<![a-z0-9])(?:[jx][a-z2-7]{16}|[a-f0-9]{12})(?![a-z0-9])")
_RESERVED_REF = re.compile(r"〔本轮[^〕\n]{0,30}〕")
_PUBLIC_REF = re.compile(r"〔本轮(?:对象|编号)[A-Z]+〕")
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
# Keep one-character aliases stable for short turns. The limit also covers
# full history pages without reusing an identifier or truncating a message.
_SEQUENCE = (*_LETTERS, *(a + b for a in _LETTERS for b in _LETTERS))


class References:
    """Local to one request. Refuse collisions rather than guess a match."""
    def __init__(self, original, history, prior):
        data = json.dumps([original, history, prior], ensure_ascii=False)
        _require(not _RESERVED_REF.search(data), "消息中包含保留的引用格式，请换一种表述。", "invalid")
        self.map = {}
        for value in dict.fromkeys(m[0] for m in _BUSINESS_ID.finditer(data)):
            _require(len(self.map) < len(_SEQUENCE), "业务编号较多，请分批核对。", "size")
            category = "编号" if re.search(r"(?i)^(ALP|BRV)[-_](SO|PO|WO|WR|OUT|IN|LL|SQ|QT|SMP)[-_]", value) else "对象"
            self.map[value] = "〔本轮" + category + _SEQUENCE[len(self.map)] + "〕"
        self.inverse = {v: k for k, v in self.map.items()}

    def transform(self, item, *, reverse=False):
        if isinstance(item, dict):
            return {k: self.transform(v, reverse=reverse) for k, v in item.items()}
        if isinstance(item, (tuple, list)):
            return [self.transform(v, reverse=reverse) for v in item]
        if type(item) is not str:
            return item
        if reverse:
            def resolve(m):
                _require(m[0] in self.inverse, "本轮引用已失效，请重新指定对象。", "reference")
                return self.inverse[m[0]]
            return _PUBLIC_REF.sub(resolve, item)
        def alias(m):
            _require(m[0] in self.map, "本轮出现无法核实的业务编号。", "reference")
            return self.map[m[0]]
        return _BUSINESS_ID.sub(alias, item)


def scope_covers(args, result):
    """The only admissible narrowing is a role-filtered subset of all order types."""
    if result.state == "clarify" and result.effective == {} and result.evidence == {}:
        return True  # No data was returned by the fact-free question.
    if result.effective == args:
        return True
    actual = result.effective
    return (args.get("source") == "orders" and args.get("kind") == "all" and
            result.state == "partial" and result.evidence.get("restricted") is True and
            actual.get("kind") in ("sales", "purchase") and
            {**actual, "kind": "all"} == args)


_CONDITIONS = {
    ("availability", "short"): ("可用量不足", "具体品种、需要的量和用货日"),
    ("availability", "covered"): ("库存恢复充足", "具体品种和需要的量"),
    ("availability", "change"): ("库存发生变化", "具体品种和仓库"),
    ("dispatch", "late"): ("交期延误", "订单或交付安排"),
    ("dispatch", "aligned"): ("交期恢复正常", "订单或交付安排"),
    ("dispatch", "date"): ("交期变动", "订单或交付安排"),
    ("answers", "more"): ("有新回复", "要跟进的会话或事项"),
    ("answers", "all"): ("收到全部回复", "要跟进的事项和需要回复的人"),
    ("publication", "new"): ("发布了新资料", "资料来源"),
}


def prepare_office(tool, args, check):
    """Prepare conversation only. No saved watch, subscription or notification."""
    info = {}
    if tool == "reminder":
        key = (args.get("topic"), args.get("mode"))
        condition, target = _CONDITIONS[key]
        # A source from language is a suggestion, not an authenticated link.
        need = ["source"]
        if not args.get("through"):
            need.append("through")
        restriction = args.get("restriction", "")
        extra = "，还需核实附加条件" if restriction else ""
        until = "，以及要关注到哪一天" if "through" in need else ""
        text = f"你希望在{condition}时收到提醒{extra}。能补充{target}{until}吗？暂未登记。"
        info = {"topic": key[0], "mode": key[1], "missing": need}
    else:
        fields = {"subject": "待提醒事项", "at": "日期和时间"}
        missing = [k for k in fields if not args.get(k)]
        info = {"missing": missing}
        if missing:
            text = "请补充" + "、".join(fields[k] for k in missing) + "。暂未设置提醒。"
        else:
            text = "提醒草稿\n" + args["subject"] + "\n计划时间 " + args["at"] + "\n尚未设置提醒。"
            return ToolResult("preview", text, args, info, check, audit=info)
    return ToolResult("clarify", text, args, info, check, audit=info)


def _history_window(rows, safe, current, prior, calendar, aliases, constraints, tools, knowledge, history_room,
                    organizations):
    """One immutable context per inference lease. Keep whole statements only."""
    if not rows:
        return [], constraints
    dated = any(r.get("excerpt") or r.get("day") and r["day"] != calendar.today.isoformat()
                for r in rows)
    source = []
    for row in rows:
        piece = {k: row[k] for k in ("q", "a", "kind")}
        if dated and row.get("day"):
            piece.update(turn=row["seq"], day=row["day"])
            if row.get("excerpt"):
                piece["excerpt"] = True
        source.append(safe(piece))

    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    room = 12000
    if history_room is not None:
        # Optional host sizing receives one integer only. The model never
        # receives a quota, a private runtime setting or a callback here.
        titles = list(knowledge.index().values()) if knowledge and "knowledge" in tools else []
        payload = dict(current=current, context=dict(recent=[], last_scope=prior),
                       clock=calendar.today.isoformat(), tools={k: CAPABILITIES[k] for k in tools},
                       policy=calendar.describe()+aliases+constraints,
                       evidence={"reference_titles": titles} if titles else None,
                       budget=dict(effort="deep", tokens=768))
        # Prior activity and open questions need a bounded extra model hint.
        overhead = 64 if prior else 0
        if _pending(Turn(current, calendar, context=(rows[-1],), organizations=organizations)):
            overhead += 240
        available = history_room(size(payload) + overhead)
        _require(type(available) is int and available >= 0, reason="budget")
        room = min(room, available)
    if not dated and size(source) <= room:
        return source, constraints
    note = ("历史可能不完整。turn 是来源轮次，day 是当时的上海业务日期，excerpt 仅含本人原话。"
            "保留最近明确改口及未决条件，歧义先问。涉及旧相对日期时说明绝对日，动态事实重新核实。")
    if room < len(note.encode()):
        return [], constraints
    room -= len(note.encode())
    keep = []
    order = sorted(range(len(rows)), key=lambda i: rows[i].get("priority", len(rows)-1-i))
    for i in order:
        candidate = sorted([*keep, i])
        if size([source[j] for j in candidate]) > room:
            # Do not cut a long answer mid-qualification. For ordinary speech
            # a whole original question is still useful if explicitly marked.
            if rows[i]["kind"] != "chat" or not rows[i].get("day"):
                break
            source[i] = dict(source[i], a="", excerpt=True, turn=rows[i]["seq"], day=rows[i]["day"])
            if size([source[j] for j in candidate]) > room:
                break
        keep = candidate
    return [source[i] for i in keep], constraints + note


async def converse(ctx, calendar, knowledge, *, aliases="", constraints="", observer=None,
                   audit=None, office=None, timeout=55.0, history_room=None,
                   organizations=("A公司", "B公司"), org_codes=()):
    """One plan for both channels. ctx is a trusted per-request authority.

    The model has no access to ctx or the origin. The transport independently
    rechecks all captured proofs before exposing any data or native card.
    """
    prior_entry = next((p for p in reversed(ctx.prior) if p["tool"] in _READS), None)
    last = prior_entry["args"] if prior_entry else None
    rows = ctx.previous[-8:]
    # Earlier excerpts are never a source of tool arguments or aliases.
    previous = [{"q": item["q"], "a": item["a"], "kind": item["kind"]}
                for item in rows if not item.get("excerpt")]
    aliases_map = References(ctx.text, previous, last)
    safe = aliases_map.transform
    native = []
    consumed = []
    enabled = tuple(k for k in CAPABILITIES if k not in ("search", "source", "precedent") or office)
    history, constraints = _history_window(
        rows, safe, safe(ctx.text), safe(last), calendar, aliases, constraints, enabled, knowledge, history_room, organizations)
    turn = Turn(safe(ctx.text), calendar, tools=enabled, effort=ctx.effort, context=tuple(history),
                prior=safe(last), aliases=aliases, constraints=constraints, timeout=timeout,
                organizations=organizations, last_tool=prior_entry["tool"] if prior_entry else "",
                org_codes=org_codes)

    async def call(tool, args):
        if tool in ("reminder", "appointment"):
            if office:
                return await office(tool, args)
            return prepare_office(tool, args, ctx.recheck)
        if tool in ("preview", "receipt"):
            _require(not consumed and not native,
                     "请单独打开本次办理的核对或回执，其他查询不会触发业务操作。", "object")
            native.append(args["intent"])
            return ToolResult("preview", "请在本人原生核对界面查看，当前没有提交业务操作。",
                              args, {}, ctx.recheck)
        if tool not in _READS:
            _require(office is not None, "当前没有可核实的资料来源。", "unsupported")
            return await office(tool, args)
        consumed.append(tool)
        raw = safe(args, reverse=True)
        if tool == "stock":
            quote = ctx.text
            if not all(val in quote for item in raw["items"] for val in item.values()):
                # A ref to an earlier product is valid only if the same set was
                # read under current grants and its original exact quote survives.
                _require(last and raw["items"] == last.get("items"), "请确认要沿用的品种。", "reference")
                quote = next((r["q"] for r in reversed(previous)
                              if all(v in r["q"] for x in raw["items"] for v in x.values())), "")
                _require(quote, "找不到可复核的原品名，请再发一次完整品名。", "reference")
            raw["quote"] = quote
        response = await ctx.read(tool, raw)
        return ToolResult(response["state"], response["text"], safe(response["effective"]),
                          response["evidence"], ctx.recheck,
                          "V" + response["revision"][:10], response.get("audit", {}))

    planner = Planner(turn, ctx.infer, ctx.recheck, call, knowledge=knowledge, observer=observer, audit=audit)
    reply = await planner.run()
    result = {"state": reply.state, "text": reply.text}
    if _RESERVED_REF.search(reply.text):
        result.update(state="clarify", text="请核对引用的具体对象。未提交任何操作。")
    elif native and not consumed and reply.state == "propose" and len(planner.seen) == 1:
        result["native"] = native[0]
    return result
