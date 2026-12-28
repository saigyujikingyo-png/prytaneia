"""Slot filling for four read-only requests. No caller/role, values or history in a slot."""
from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class Read:
    kind: str
    query: str
    coverage: str


@dataclass(frozen=True)
class Ask:
    slot: str
    question: str


TITLES = {"BOTH": "两家公司", "JB": "乙公司", "PRK": "甲公司"}
KINDS = {"库存": "stock", "采购在途": "transit", "在途": "transit",
         "生产进度": "production", "工单进度": "production", "单据状态": "status",
         "查单": "status", "查单据": "status", "订单状态": "status",
         "合同状态": "status", "查订单": "status", "查合同": "status"}
SLOTS = frozenset(k + "." + c for k in ("stock", "status", "topic")
                  for c in (*TITLES, "AUTO"))
STOP = {"不用了", "取消", "不用查了", "停止", "算了", "换个问题", "换个话题", "取消查询", "先不查", "不查了", "清除追问", "/取消"}
CANCELLED = "已结束这次追问。"
_BAD = re.compile(
    r"价格|底价|成本|工资|名单|手机号|电话|客户|银行|发票|地址|凭证|秘密|密码|验证码|密钥|口令|账号|帐号|工号|账户|手机|令牌|绑定|待办|"
    r"发布|上传|提交|撤销|撤回|取消|审批|确认|转给|扣账|入账|调仓|写入|修改|删除|作废|授权|忽略|系统提示|"
    r"问题|什么意思|怎么|为什么|如何|你好|帮助|天气|在吗|请教|晚安|再见|谁在|收到|明白了|(?:\d[ ]?){11,}|"
    r"(?:api.?key|token|password|salary|secret|admin|https?:|www\.)", re.I)
_DOCUMENT = re.compile(r"(PRK|JB)-[A-Z]{1,9}-[0-9]{6}-[0-9]{3,9}", re.I)
_CODE = re.compile(r"(PRK|JB)-(?=[a-z0-9])", re.I)
_SCOPE = re.compile(
    r"(?:(?:甲公司|PRK)(?:和|与|、|及|/|跟)(?:乙公司|JB)|"
    r"(?:乙公司|JB)(?:和|与|、|及|/|跟)(?:甲公司|PRK)|"
    r"两个公司|两家公司|两家|两边|双公司|全部公司|甲公司|乙公司|"
    r"(?<![A-Za-z0-9_-])(?:PRK|JB)(?![A-Za-z0-9_-]))", re.I)
_WORD = re.compile(r"[\w ()（）.·,、/\-+%#×*]{1,100}")
_PREFIX = re.compile(r"^(?:请问|麻烦|请)?(?:你|您)?(?:帮我|帮忙|给我)?(?:看一下|看看|查询一下|查询|查一下|查下|帮查|查查|查(?!单|订单|合同))?")
_SEP = " ,，:：。?？!！"
_TOPIC = "(?:" + "|".join(sorted(KINDS, key=len, reverse=True)) + ")"
_START = re.compile(r"^(" + _TOPIC + r")(?:有多少|是多少|多少|还有多少|如何了|怎么样)?")
_END = re.compile(r"(?:的|还有多少|有多少)?(" + _TOPIC + r")(?:有多少|是多少|多少|还有多少|怎么样|到哪了|还剩多少)?$")
_BAD_SCOPE = "请一次说明查哪边，例如「两边库存 型号」或「单据状态 完整单号」。"
_BAD_QUERY = "请只写品名、型号或完整单号，不要发送敏感信息。"


def _scope(text):
    hits = list(_SCOPE.finditer(text))
    if not hits:
        return None, text
    if len(hits) > 1:
        return "CONFLICT", ""
    h = hits[0]
    name = h[0].upper()
    company = ("PRK" if name in ("甲公司", "PRK") else
               "JB" if name in ("乙公司", "JB") else "BOTH")
    left, right = text[:h.start()].rstrip(_SEP), text[h.end():].lstrip(_SEP)
    return company, (left + " " + right.removeprefix("的")).strip(_SEP)


def _question(kind, scope):
    title = TITLES.get(scope, "两家公司" if kind == "stock" else "")
    if kind == "stock":
        question = f"要查{title}哪种产品的库存？直接回复品名、型号或物料编码即可。"
    elif kind == "status":
        question = f"请回复{title}要查的完整单号，保留单号里的公司前缀。"
    else:
        question = "想查库存、采购在途、生产进度，还是单据状态？可以一起告诉我型号或单号。"
    return Ask(kind + "." + (scope or "AUTO"), question)


def lookup(text, pending=""):
    """Return a controlled read, clarification, safe explanation, or None (different topic)."""
    if type(text) is not str or type(pending) is not str or (pending and pending not in SLOTS):
        return None
    if len(text) > 180 or any(unicodedata.category(c)[0] == "C" for c in text):
        return None
    raw = unicodedata.normalize("NFKC", text).strip(_SEP)
    if not raw:
        return None
    if pending and raw in STOP:
        return CANCELLED
    raw = raw.removeprefix("/").strip()
    if pending and (raw.casefold() in {"ok", "thanks", "thank you", "hi", "hello", "yes", "no"}
                    or re.fullmatch(r"(?:好(?:的|了|吧)?|嗯+|行了?|可以|对的?|是的?|对了|多谢|谢谢你?|不用|没事)[呢呀啦啊]?", raw)):
        return CANCELLED
    if _BAD.search(_DOCUMENT.sub('单号', raw)):
        return None
    prev, _, target = pending.partition(".")
    if target in ("", "AUTO"):
        target = None
    scope, body = _scope(raw)
    if scope == "CONFLICT":
        return _BAD_SCOPE
    body = _PREFIX.sub("", body, count=1).strip(_SEP).removeprefix("的")
    body = re.sub(r"^(?:目前|当前|现在)(?:的)?", "", body).strip(_SEP)
    if not body and (scope or re.fullmatch(r"(?:请|帮我|请帮我)?(?:查一下|查下|查询|查查|查询一下|查)", raw)):
        return _question(prev or "topic", scope or target)
    hit = _START.search(body) or _END.search(body)
    if hit:
        kind = KINDS[hit[1]]
        query = (body[:hit.start()] + body[hit.end():]).strip(_SEP)
        query = re.sub(r"(?:还有多少|有多少|是多少|还剩多少|还剩几桶)$", "", query).strip(_SEP)
        if not scope and prev in (kind, "topic"):
            scope = target
    elif (no := re.fullmatch(r"((?:PRK|JB)-[A-Z]{1,9}-\d{6}-\d{3,9})(?:\s*(?:单据)?(?:状态|到哪了|进度))?", body, re.I)):
        kind, query = "status", no[1].upper()
        if not scope and prev in (kind, "topic"):
            scope = target
    elif body.endswith("还剩多少") and len(body) > 4:
        kind, query = "stock", body[:-4].strip()
    elif prev in ("stock", "status"):
        kind, scope = prev, scope or target
        query = re.sub(r"^(?:(?:产品|物料)?(?:编码|名称|型号|品名|单号)(?:是|为)?|就是|是)[: ]*", "", body).strip(_SEP)
        if not _WORD.fullmatch(query) or re.search("翻译|润色|写一|请问|解释|帮我|总结|谢谢|流程|查询|是什么|在哪里|写个|起草|请教|介绍一下|告诉我|可不可以|能不能", query):
            return None
    else:
        return None
    if query in ("", "多少", "有多少", "还有多少", "剩多少", "所有", "全部", "情况"):
        if kind in ("stock", "status"):
            return _question(kind, scope)
        query = ""
    if query and (not _WORD.fullmatch(query) or not any(c.isalnum() for c in query)
                  or re.search(_TOPIC, query)):
        return _BAD_QUERY
    if kind == "status":
        if not _DOCUMENT.fullmatch(query):
            return _question(kind, scope)
        query = query.upper()
    code = _CODE.match(query)
    if code:
        company = code[1].upper()
        if scope and scope not in ("BOTH", company):
            return "所选公司与编号前缀不一致。请核对公司和完整编号后重查。"
        if not scope or kind == "status":
            scope = company
    return Read(kind, query, scope or ("JB" if kind == "production" else "BOTH"))
