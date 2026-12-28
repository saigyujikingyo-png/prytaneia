"""Offline fixtures only. Project explicit labels from one authorized packet.

This purity probe has no path, user, uploader, model, or business adapter.
All references are packet-local and remain external quotations. In a real
caller, scope, completeness, revision and shared subject must be independently
verified. Multi-source inputs here are grouped synthetic revisions only.
"""

from datetime import date
from decimal import Decimal
import re
from office_hestia import source_review_required

LABEL = re.compile(r"(?:[a-z0-9_-]{1,16}:)?(?:[LDP]\d+|S\d+![A-Z]{1,3}\d+|(?:T\d+)?R\d+C\d+)")
KEY = re.compile(r"(?:货号|料号|批号|SKU|LOT)\s*([A-Za-z0-9_][A-Za-z0-9._/-]{0,59})", re.I)
COORD = re.compile(r"(?:(S\d+)!([A-Z]{1,3})([1-9]\d*)|(T\d+)?R([1-9]\d*)C([1-9]\d*))")
FIELDS = {
    "unit_price": r"单价|unit price",
    "moisture_result": r"水分(?:的)?(?:实测|检验|检测)|moisture (?:value|result|actual)",
    "quote_expiry": r"(?:报价|见积|見積|quote)[^?？]{0,20}(?:有效|有効|expir)",
    "expected_arrival": r"预计.{0,12}(?:到厂|到货)|expected (?:arrival|to arrive)|\bETA\b",
    "actual_receipt": r"\breceived\b|签收日期|实收日期|实际到厂",
    "pack_net": r"每(?:一)?(?:袋|桶|盒|箱|包).{0,6}(?:净含量|净重|重量)",
    "sent_record": r"已发给|发送记录|已发送|already sent",
}
DATE = r"(?<![0-9])(?:\d{4}-\d{2}-\d{2}|\d{1,4}[/.]\d{1,2}[/.]\d{1,4})(?![0-9])"
PRICE = re.compile(r"(?:单价\s*)?(USD|CNY|EUR|GBP|JPY)/(kg|g|t|l|ml|件|桶|袋|包)", re.I)
MEASURE = r"(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,8})?"
AMEND = re.compile(r"更正[，,、 ]*原有效期作废[，,、 ]*新有效期至")
MARK = re.compile(r"取消|已撤回|作废|已废弃|旧版|已取代|superseded|cancelled|invalidated", re.I)
DOUBT = re.compile(
    r"待(?:核|确认|定|复核|审批|审核)|需(?:核实|确认)|大约|暂定|可能|尚未|没有|预计不|尚不|[？?]|"
    r"不确定|未确认|未实收|未收到|未收到货|未核实|未知|尚不明确|不详|待查|另行确认|无法确认|"
    r"not received|no confirmed|unverified|unconfirmed|pending|provisional|tentative|\bTBD\b|未定|未確定",
    re.I,
)


def project(question, cells):
    if type(question) is not str or not 0 < len(question) <= 300:
        raise ValueError("question shape")

    def result(state, refs=(), value=None):
        return dict(field=field, state=state, value=value, refs=sorted(set(refs)))

    targets = [k for k, p in FIELDS.items() if re.search(p, question, re.I)]
    field = targets[0] if len(targets) == 1 else "unknown"
    if (
        type(cells) is not dict
        or len(cells) > 256
        or any(
            type(k) is not str or not LABEL.fullmatch(k) or type(v) is not str or len(v) > 1200
            for k, v in cells.items()
        )
    ):
        raise ValueError("unexpected cells")
    if source_review_required(question) or any(
        source_review_required(v) for v in cells.values()
    ):
        return result("blocked")
    if field == "unknown":
        raise ValueError("ask which field")
    if field in ("unit_price", "moisture_result"):
        keys = KEY.findall(question)
        if len(keys) != 1:
            raise ValueError("ask for exact key")
        target = keys[0]
        tables = {}
        for loc, v in cells.items():
            prefix, _, coord = loc.rpartition(":")
            m = COORD.fullmatch(coord)
            if not m:
                continue
            sheet, row, col = (m[1], m[3], m[2]) if m[1] else (m[4] or "R", m[5], m[6])
            lines = tables.setdefault((prefix, sheet), {})
            lines.setdefault(int(row), {})[col] = (loc, v.strip())
        matches = []
        concerns = []
        for lines in tables.values():
            start = min(lines)
            heads = lines[start]
            kcol = r"(SKU|货号|料号)" if field == "unit_price" else r"(lot|批号|lot no\.?)"
            other = r"moisture (?:result|actual)|水分(?:实测值?|检测结果)"
            idx = [k for k, (_, v) in heads.items() if re.fullmatch(kcol, v, re.I)]
            valcols = [
                k
                for k, (_, v) in heads.items()
                if (
                    PRICE.fullmatch(v)
                    if field == "unit_price"
                    else re.fullmatch(other, v, re.I)
                )
            ]
            if len(idx) != 1 or len(valcols) != 1:
                if any(v == target for row in lines.values() for _, v in row.values()):
                    concerns.extend(loc for loc, _ in heads.values())
                continue
            ci, cv = idx[0], valcols[0]
            for rn, line in lines.items():
                if rn == start or ci not in line or line[ci][1] != target:
                    continue
                label, unit = heads[cv]
                source = line[ci][0]
                pos, number = line.get(cv, (None, ""))
                refs = [label, source] + ([pos] if pos else [])
                if not number:
                    matches.append((None, refs))
                    continue
                pattern = MEASURE + (r"\s*%" if field == "moisture_result" else "")
                if not re.fullmatch(pattern, number):
                    concerns.extend(refs)
                    continue
                if field == "moisture_result":
                    if Decimal(number[:-1].strip()) > 100:
                        concerns.extend(refs)
                        continue
                    value = number
                else:
                    value = number + " " + re.sub(r"^单价\s*", "", unit)
                matches.append((value, refs))
        if concerns or len(matches) > 1:
            return result("review", concerns + [i for _, r in matches for i in r])
        if not matches or matches[0][0] is None:
            return result("missing")
        return result("quoted", matches[0][1], matches[0][0])
    candidates = []
    concerns = []
    for pos, text in cells.items():
        chunks = re.split(r"[。；;\n]|(?<!\d)\.\s+", text)
        for raw in chunks:
            v = raw.strip().rstrip(".")
            if not v:
                continue
            if field == "sent_record":
                m = re.fullmatch(
                    r"(?:发件回执|发送回执|送达回执)[：: ]+([A-Z0-9_-]{4,40})[，, ]+(?:已送达|已发送成功)",
                    v,
                )
                if m:
                    candidates.append((pos, m[1], "", False))
                continue
            if field == "pack_net":
                per = re.search(r"每(?:一)?([袋桶盒箱包])", question)[1]
                pattern = r"(?<![\d.≤≥<>+\-])(" + MEASURE + r")\s*(kg|g|mg|mL|L)\s*/\s*" + per
                found = re.findall(pattern, v)
                if not found:
                    continue
                if DOUBT.search(v) or re.search(
                    r"限值|上限|下限|不超过|约|未定|[<>=≤≥~～]|建议|举例|样例|示例|示意|计划包装|毛重|已失效|作废",
                    v,
                ):
                    concerns.append(pos)
                    continue
                candidates.extend(
                    (pos, n + " " + unit + "/" + per, "", False) for n, unit in found
                )
                continue
            amendment = False
            if field == "quote_expiry":
                amendment = bool(AMEND.search(v))
                anchor = r"有效至|有效期(?:至|截止)?|見積有効期限|valid until|expires(?: on)?"
                subject = re.match(r"^([A-Za-z]+[-_]?\d+)(?:\s|，|,)", v)
                entity = subject[1] if subject else ""
            elif field == "expected_arrival":
                anchor = r"预计.{0,24}(?:到厂|到货)|(?:到厂|到货)预计|ETA\b|expected arrival"
                entity = ""
            else:
                anchor = r"\breceived by (?:the )?warehouse\b|仓库已签收|实收日期|实际到厂日期"
                entity = ""
            if not re.search(anchor, v, re.I):
                continue
            if MARK.search(v) and not amendment:
                continue
            if field == "actual_receipt" and re.search(
                r"\b(?:will|would|should|expected|to be|might|may|plan|estimated|ETA)\b|预计|计划|拟于|可能",
                v,
                re.I,
            ):
                continue
            if field == "expected_arrival" and re.search(
                r"实际到货|实收日期|实际到厂|签收日期", v
            ):
                concerns.append(pos)
                continue
            if (
                field == "quote_expiry"
                and not amendment
                and re.search(
                    r"交付日期|納品予定日|到货日期|交货期|交期|delivery date", v, re.I
                )
            ):
                concerns.append(pos)
                continue
            dates = re.findall(DATE, v)
            if not dates:
                continue
            if (
                len(dates) != 1
                or DOUBT.search(v)
                or re.search(r"草稿|出库|截止备料|dispatched|estimated receipt", v, re.I)
            ):
                concerns.append(pos)
                continue
            dt = dates[0]
            try:
                if date.fromisoformat(dt).isoformat() != dt:
                    raise ValueError
            except ValueError:
                concerns.append(pos)
                continue
            candidates.append((pos, dt, entity, amendment))
    if not candidates and not concerns:
        return result("missing")
    if not concerns and len(candidates) == 1:
        p, v, _, _ = candidates[0]
        return result("quoted", [p], v)
    if not concerns and len(candidates) == 2 and field == "quote_expiry":
        corrected = [c for c in candidates if c[3]]
        entities = {c[2] for c in candidates}
        if len(corrected) == 1 and len(entities) == 1 and "" not in entities:
            p, v, _, _ = corrected[0]
            return result("quoted", [p], v)
    return result("review", [c[0] for c in candidates] + concerns)
