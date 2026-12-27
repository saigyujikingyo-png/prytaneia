"""Offline classification hints from a pinned CPU encoder, never an authority.

Only an already accepted, authorized page is examined. No tool invocation or
generation. No text or embedding cache, personalized training or public label.
"""

import hashlib
from pathlib import Path
import sys
import threading

from office_storage import regular

MODEL = "BGE-small-zh-v1.5-q8"
PINS = {
    "sort.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}
ANCHORS = {
    "spec": (
        "产品规格说明书 型号 技术参数 包装规格",
        "原材料质量标准与物性指标 产品技术资料",
        "原辅料成分 应用场景 包装和储存条件",
        "产品使用说明 规格书",
    ),
    "quality": (
        "产品检验报告 检测结论 样品合格",
        "管理体系认证证书 认证范围 有效日期",
        "资质证明 生产许可证 营业执照",
        "检测机构 出厂检验报告和质量合格证明",
    ),
    "process": (
        "标准操作规程 作业指导书",
        "生产流程 工艺操作步骤 质量控制",
        "设备清洗维护 生产车间操作指引",
        "岗位工作流程和操作手册",
    ),
    "template": (
        "采购订单空白表格 填报模板",
        "销售合同模板 报价单样本",
        "空白申请表 模板 示例",
        "发货清单空表 登记表模板",
    ),
    "review": (
        "未整理 新建文档 会议记录 其他往来资料",
        "备份 资料 文件 附件 图片",
        "未知内容 无题 个人笔记",
        "其他 临时 暂存 待人工判断",
    ),
}


class Sorter:
    def __init__(self, folder):
        root = Path(folder)
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("Invalid sorter path")
        for name, pin in PINS.items():
            with regular(root / name) as f:
                if hashlib.sha256(f.read(30_000_000)).hexdigest() != pin or f.read(1):
                    raise ValueError("Invalid sorter installation")
        old = sys.path[:]
        try:
            sys.path.insert(0, str(root))
            import numpy as np
            import onnxruntime as ort
            import tokenizers

            if any(
                not Path(mod.__file__).resolve().is_relative_to(root)
                for mod in (np, ort, tokenizers)
            ):
                raise ValueError("Untrusted CPU runtime")
        finally:
            sys.path[:] = old
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.lock = threading.Lock()
        self.net = ort.InferenceSession(
            str(root / "sort.onnx"), opts, providers=["CPUExecutionProvider"]
        )
        self.token = tokenizers.Tokenizer.from_file(str(root / "tokenizer.json"))
        self.token.enable_truncation(max_length=128)
        self.np = np
        self.centers = self.encode([s for group in ANCHORS.values() for s in group])

    def encode(self, texts):
        np = self.np
        vectors = []
        with self.lock:
            for offset in range(0, len(texts), 8):
                ids = [self.token.encode(t).ids for t in texts[offset : offset + 8]]
                data = np.zeros((len(ids), max(map(len, ids))), dtype=np.int64)
                masks = np.zeros_like(data)
                for i, row in enumerate(ids):
                    data[i, : len(row)] = row
                    masks[i, : len(row)] = 1
                value = self.net.run(
                    ["last_hidden_state"],
                    dict(
                        input_ids=data,
                        attention_mask=masks,
                        token_type_ids=np.zeros_like(data),
                    ),
                )[0][:, 0, :]
                vectors.extend(
                    value
                    / np.maximum(1e-9, np.linalg.norm(value, axis=1, keepdims=True))
                )
        return np.stack(vectors)

    def classify(self, texts):
        if not texts:
            return []
        if len(texts) > 50 or any(type(t) is not str or len(t) > 1024 for t in texts):
            raise ValueError("Classifier input limit")
        similarities = self.encode(texts) @ self.centers.T
        out = []
        for row in similarities:
            scores = sorted(
                (
                    (float(max(row[i * 4 : i * 4 + 4])), label)
                    for i, label in enumerate(ANCHORS)
                ),
                reverse=True,
            )
            best, label = scores[0]
            out.append(
                label
                if label != "review" and best >= 0.57 and best - scores[1][0] >= 0.055
                else None
            )
        return out


def suggest(a, actor, page):
    engine = getattr(a, "local_sorter", None)
    if not engine:
        return
    from office_archive import original

    selecting = []
    for item in page["entries"]:
        if item["filed"] or item["conflict"]:
            continue
        _, _, obj = original(a, actor, page["id"], page["pin"], item["position"])
        name = Path(item["path"]).name
        source, content = "name", ""
        if name.lower().endswith((".txt", ".md", ".csv", ".tsv")) and obj.size <= 64000:
            with a.store.verified(obj.digest, obj.size) as chunks:
                body = b"".join(chunks)
            try:
                if b"\0" not in body:
                    content = body.decode("utf-8-sig").strip()[:700]
            except UnicodeDecodeError:
                pass
            if content:
                source = "text"
        selecting.append((item, source, Path(name).stem + " " + content))
    try:
        labels = engine.classify([s for _, _, s in selecting])
    except (RuntimeError, OSError, ValueError):
        return
    for (item, source, _), label in zip(selecting, labels, strict=True):
        if label in ANCHORS and label != "review":
            item["hint"] = dict(category=label, source=source, engine=MODEL)
