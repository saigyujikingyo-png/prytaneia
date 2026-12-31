"""Reviewed company vocabulary, independent of people, permissions and live data.

Static definitions are served only for complete, narrow questions. Queries
containing an identifier, a quantity or a free instruction use normal routing.
"""

import re
import unicodedata

REVISION = "food-ingredients.zh.2"

CONTEXT = """行业背景仅用于理解和措辞。演练甲公司和演练乙公司是两个独立核算的关联公司，向企业提供食品原辅料、食品添加剂及应用技术。业务涉及采购、配方研发、生产、质检、仓储和销售。同一品类可作产品或原料。
准确区分品名、型号、粒度（如30目）、包装（如20 kg/桶）、数量和实物批号。粒度不同不能直接当作同品，整桶数不等于重量。包埋指将芯材包覆或包容，不等于装桶。上光、防粘、调酸是应用功能。
账面结存、可用、占用、在途和已发货含义不同。线边仓计入账面总量，不能直接销售或借出。计划不代表已执行。不得由术语推断配方组成、技术参数、替料许可、合规、交期、两家公司权限或实时状态。与问题无关时不提背景。"""

_DEFINITIONS = (
    (
        (
            "账面",
            "账面余额",
            "账面库存",
            "账面结存",
            "库存",
            "库存余额",
            "总余量",
            "总库存",
            "可用库存",
            "可用量",
            "可用余量",
            "发货可用上限",
            "可发货上限",
            "可用",
            "库存占用",
            "占用",
            "可发量",
        ),
        "账面库存按已记账的出入库流水汇总。可用量还要看实际仓库、批次、质检、有效期和已有占用。线边仓计入账面总量，不能直接发货。仅凭总数无法承诺交期。",
    ),
    (
        ("成品仓",),
        "成品仓存放已入库的成品，是正常出货仓。发货前仍需核对成品仓本仓的可用批号、质检、有效期和占用。不能从成品仓直接发走仍在线边仓的实物。",
    ),
    (
        ("线边仓",),
        "线边仓用于生产衔接，里面的货计入库存总量并按仓单列。生产可以从这里领料，也可以把产出存入这里。要销售或借出，先核实实物并调到正常出货仓。",
    ),
    (
        (
            "采购在途",
            "在途",
            "未收",
            "未收货",
            "待收",
            "采购未收",
            "采购未到货",
            "到货",
            "入库",
        ),
        "采购未收表示还有数量未收齐。只有发运或承运依据才能确认在途。货到现场和正式入库分开记录，入账后才计入账面库存。",
    ),
    (
        (
            "目数",
            "目",
            "30目",
            "100目",
            "粒度",
            "包装",
            "包装规格",
            "规格",
            "型号",
            "20kg/桶",
        ),
        "30 目、100 目描述粒度。同一筛制下，目数越大，筛孔通常越小。20 kg/桶描述每桶净含量。型号、粒度和包装要分别核对，不能用其中一项推断另一项。",
    ),
    (
        ("品类", "品名", "物料", "原料", "产品", "成品"),
        "品名用来识别是什么，原料和产品描述它在本次业务里的用途。同一品类可以既是上道工序的产品，又是下一工单的原料。领用时仍要核对型号、包装、批号和仓库。",
    ),
    (
        ("包材", "包装材料"),
        "包材指用于包装的桶、袋、箱等材料。核对时区分包材自身的数量单位和桶、袋内的产品净含量。",
    ),
    (
        ("复配", "复配产品"),
        "复配指为达到特定应用效果，按一定组合使用多种成分。名称本身不能确定配方比例、适用范围或用量，要核对相应型号的有效技术资料。",
    ),
    (
        (
            "批号",
            "实物批号",
            "批次",
            "批次号",
            "生产批号",
            "生产日期",
            "生产批次",
            "工单",
            "工单号",
            "入库单号",
        ),
        "实物批号按标签核对，生产日期是生产时间，工单号对应生产任务，入库单号对应一笔入库记录。同日可以有多个批号，同批也可以分次入库。",
    ),
    (
        (
            "领料",
            "退料",
            "实际产量",
            "计划产量",
            "产出",
            "报产",
            "入账",
            "扣账",
            "过账",
            "复核",
        ),
        "领料是生产取用，退料是剩余物料退回。计划量、实际申报量和正式记账量分开核对。复核通过仍要看入账或扣账结果才能确认库存变化。",
    ),
    (
        ("调仓", "借货", "借还", "跨公司借货", "临时借还"),
        "同公司调仓只改变存放地点。借货会保留出借方、借入方和待还关系，归还时关联原单。跨公司借用要分开记账，不能只看合计。",
    ),
    (
        ("包埋", "包埋苹果酸", "包埋酸"),
        "包埋是让芯材被其他材料包覆或包容。包埋苹果酸是按这种方式处理的苹果酸。具体包覆材料、释放表现和适用条件要按对应型号的有效资料核对。",
    ),
)

_LABELS = {label: i for i, (keys, _) in enumerate(_DEFINITIONS) for label in keys}
_TERMS = "|".join(map(re.escape, sorted(_LABELS, key=len, reverse=True)))
_QUESTION = re.compile(
    r"(?:请问|麻烦|我想知道|请)?(?:你|您)?(?:帮我)?"
    r"(?P<verb>什么是|什么叫|怎么理解|解释(?:一下)?|介绍(?:一下)?|说说)?"
    rf"(?P<a>{_TERMS})(?:(?:和|跟|与|、|及|是|等于|就是|是不是|还是|算不算)(?P<b>{_TERMS}))?"
    r"(?P<ask>是什么意思|是啥意思|指什么|是什么|是什么关系|的意思|的含义|怎么区分|有什么区别|有啥区别|有什么不同|的区别|区别|一样吗|是一回事吗|吗|么)?"
)


def explain(question):
    """Never take a search term or an arbitrary sentence for a definition."""
    if type(question) is not str or len(question) > 72 or not question.isprintable():
        return None
    raw = unicodedata.normalize("NFKC", question).lower().replace(" ", "").strip("。?!，,:")
    m = _QUESTION.fullmatch(raw)
    if not m or not (m["verb"] or m["ask"]):
        return None
    if (m["ask"] in ("吗", "么") and not m["b"]) or (m["b"] and _LABELS[m["a"]] != _LABELS[m["b"]]):
        return None
    return _DEFINITIONS[_LABELS[m["a"]]][1]


# Profile choice never depends on a user-supplied role or permission.
# Ordinary translation, scheduling and office help need no company details.
_INDUSTRY = re.compile(
    r"演练甲公司|演练乙公司|行业|本行|我们公司|食品|糖果|巧克力|糖衣|涂层|包衣|包埋|芯材|壁材|包覆|复配|颗粒|粉末|成品|"
    r"辅料|原料|物料|品类|料号|包材|粒度|目数|\d+\s*目|包装|[桶袋箱罐]|黏度|粘度|水分|流动性|"
    r"上光|抛光|防粘|防黏|防潮|调酸|着色剂|被膜|乳化|挂壁|结块|吸湿|苹果酸|调节剂|"
    r"货架期|保质期|质检|留样|工艺|排产|领用|仓储|线边|投料|车间|分装|"
    r"(?a:\b(?:encapsulat\w*|ingredient\w*|confectionery|powder|mesh|granul\w*|glazing|coating)\b)",
    re.I,
)


def relevant(text):
    return type(text) is str and bool(_INDUSTRY.search(unicodedata.normalize("NFKC", text)))
