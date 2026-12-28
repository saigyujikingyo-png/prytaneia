"""Project typed ERP observations. No model-provided headings, HTML, URLs or expressions."""
from datetime import datetime, timezone, timedelta
import re

from office_business_scope import TITLES
from office_files import fail


# Keep the protocol keys independent of localized labels. A sum is emitted
# only once for a product and unit, never once for every observed lot.
LAYOUTS = {
    "stock": ("库存明细", "同一产品和单位的全仓净额仅列一次。各批可发上限不能相加，线边仓不可直接发货。",
              ("model", "batch", "warehouse", "balance", "available", "unit", "spec",
               "package", "product", "sku", "store", "total")),
    "transit": ("采购待到货", "按到货登记计算，未登记不代表已发运。预计日期不作承诺。",
                ("number", "line", "sku", "spec", "outstanding", "unit", "expected")),
    "production": ("生产进度", "按工单与仓库记录核对。", ("number", "spec", "stage")),
    "status": ("单据状态", "依据完整单号及本人岗位核对。", ("category", "number", "status")),
}
COLUMNS = {
    "product": "产品编码", "model": "型号", "sku": "SKU", "batch": "批次", "warehouse": "仓库",
    "store": "仓库编码", "spec": "规格", "package": "包装", "balance": "账面余额", "unit": "单位",
    "available": "发货可用上限", "total": "全仓净额（首行）", "category": "单据类型",
    "number": "单号", "line": "行号", "outstanding": "未登记到货量", "expected": "预计到货",
    "stage": "当前进度", "status": "当前状态",
}
STATES = {"empty": "未查到匹配记录", "inactive": "未启用", "partial": "仅列部分，请缩小范围", "ready": "已核对"}
AMOUNTS = {"balance", "available", "total", "outstanding"}
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,12})?")
TEXT = re.compile(r"[\w一-鿿 ()（）.，、#%㎏×+/·_—-]{1,120}")
PRIVATE = re.compile(r"http|密码|手机号|地址|银行|薪资|工资|价格|单价|原价|底价|成本|邮箱|保密|机密|密钥|指令|"
                     r"验证码|令牌|账号|账户|口令|客户信息|供应商名称|(?:\d[ ]?){11,}|password|token|secret", re.I)


def _require(value):
    if not value:
        fail(409, "Please query again")


def _exact(obj, keys):
    _require(type(obj) is dict and set(obj) == set(keys))


def _cell(key, value):
    if key in AMOUNTS:
        if value is None:
            return "待核实"
        _require(type(value) is str and (NUMBER.fullmatch(value) or (key == "total" and value == "")))
        return value
    _require(type(value) is str and value.strip() and TEXT.fullmatch(value) and not PRIVATE.search(value))
    return value


def compile_rows(table, intent, at):
    """Consume a server-side fixture or a separately approved employee read, never a client table."""
    _exact(table, ("schema", "kind", "coverage", "groups"))
    _require(table["schema"] == "hestia.rows/1" and table["kind"] == intent.kind
             and table["coverage"] == intent.coverage and intent.kind in LAYOUTS)
    sources = ("PRK", "JB") if intent.coverage == "BOTH" else (intent.coverage,)
    groups = table["groups"]
    _require(type(groups) is list and len(groups) == len(sources))
    title, note, fields = LAYOUTS[intent.kind]
    rows, states = [], []
    for section, company in zip(groups, sources):
        _exact(section, ("company", "state", "rows"))
        status, items = section["state"], section["rows"]
        _require(section["company"] == company and company in ("PRK", "JB")
                 and type(status) is str and status in STATES and type(items) is list and len(items) <= 5)
        _require((status == "partial" or (status == "ready") == bool(items))
                 and (status == "inactive") == (intent.kind == "production" and company == "PRK"))
        label = TITLES[company] + " " + company
        states.append(f"{label} · {STATES[status]} · {len(items)} 行")
        for item in items:
            _exact(item, fields)
            row = [label, *(_cell(k, item[k]) for k in fields)]
            if "number" in item and re.match(r"^(JB|PRK)-", item["number"], re.I):
                _require(item["number"].upper().startswith(company + "-"))
            rows.append(row)
    return dict(schema="hestia.sheet/1", title=title, note=note, states=states,
                headers=["公司", *(COLUMNS[k] for k in fields)], rows=rows,
                numbers=[i + 1 for i, k in enumerate(fields) if k in AMOUNTS],
                asOf=datetime.fromtimestamp(at, timezone(timedelta(hours=8))).isoformat(timespec="seconds"))
