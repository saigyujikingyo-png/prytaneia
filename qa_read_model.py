"""Only the fixed generated fixtures; no path, tool or uploaded-file argument."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from qa_read_bytes import TestReading
from qa_collection_evidence import book, pdf, document
from office_context import window, webpage


def examples():
    test = TestReading()
    for name, content, target, question in [
        ("thing.xlsx", book(), "S1!A2", "选择产品编号对应的值。"),
        ("memo.docx", document(), "T1R1C2", "选择保质期对应的值。"),
        ("info.pdf", pdf("title", "Shelf life: 30 months"), "P2", "选择包含保质期的原句。"),
        (
            "parts.csv",
            "物料,型号,规格\n合成物,XY01,10 kg/桶".encode(),
            "R2C3",
            "选择含有每桶规格的值。",
        ),
        ("intro.md", "简要说明\n示例储存条件为干燥处。".encode(), "L2", "选择描述保存环境的原句。"),
    ]:
        yield window(test.inspect(name, content)), target, question
    yield (
        webpage("synthetic", ["首页", "活动时间为周三。", "联系我们"]),
        "W2",
        "选择讲述活动时间的原句。",
    )
