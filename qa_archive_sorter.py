"""Synthetic CPU classification trial for the optional first-delivery hint column."""

from pathlib import Path
import sys
from time import perf_counter

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_sorter import Sorter, MODEL

SAMPLES = {
    "quality": [
        "食品安全体系审核证书，有效期至年底",
        "成品批次化验结果合格",
        "生产许可证副本",
        "独立实验室样品检测报告",
        "出口产品检验结论",
        "出厂合格证",
    ],
    "spec": [
        "合成原料S02的技术参数与规格",
        "按桶包装，每桶十公斤，储存于阴凉处",
        "型号示例及使用说明",
        "复配原料技术指标表",
        "合成粉料堆积密度与外观",
        "乳液储存温度上限",
    ],
    "process": [
        "灌装车间岗位操作规程",
        "设备消毒流程及注意事项",
        "搅拌作业指导书",
        "生产顺序与清洁操作步骤",
        "操作手册试行版",
        "车间换线工作指引",
    ],
    "template": [
        "空白采购合同范本",
        "费用报销申请表模板",
        "销售报价模板",
        "物料领用空表",
        "出货单模板",
        "客户回访表模板",
    ],
    "manual": [
        "会议纪要",
        "附件 004",
        "新建文档 2",
        "暂存旧版",
        "照片 145",
        "周五出差车票",
    ],
}


def run(folder):
    start = perf_counter()
    sorter = Sorter(folder)
    boot = perf_counter()
    rows = [(cat, s) for cat, items in SAMPLES.items() for s in items]
    results = sorter.classify([s for _, s in rows])
    decisions = []
    for (expected, sample), actual in zip(rows, results, strict=True):
        if actual not in (None, "quality", "spec", "process", "template"):
            raise ValueError("Unexpected authority")
        decisions.append(
            dict(sample=sample, expected=expected, suggestion=actual or "manual")
        )
    return dict(
        model=MODEL,
        cpu=True,
        synthetic=True,
        examples=len(rows),
        proposed=sum(bool(v) for v in results),
        correct_suggestions=sum(
            bool(v) and v == r[0] for v, r in zip(results, rows, strict=True)
        ),
        manual=sum(v is None for v in results),
        auto_published=0,
        load_seconds=round(boot - start, 3),
        classify_seconds=round(perf_counter() - boot, 3),
        cases=decisions,
    )


if __name__ == "__main__":
    print(encode(run(Path(sys.argv[1]))))
