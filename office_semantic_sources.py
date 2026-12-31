"""Reviewed, static knowledge sources for local explanations.

The host may omit or replace a document. Index labels are for retrieval only.
No stock state, rights or live facts are inferred from these cards.
"""
from __future__ import annotations

from hashlib import sha256

import office_domain


class Sources:
    def __init__(self, entries):
        self._entries = {}
        for label, text, revision in entries:
            if not all(type(v) is str and v.strip() for v in (label, text, revision)):
                raise ValueError("empty source")
            key = "K" + sha256((revision + "\n" + label + "\n" + text).encode()).hexdigest()[:10]
            if key in self._entries:
                raise ValueError("duplicate source")
            self._entries[key] = (label, text, revision)

    def index(self):
        return {key: value[0] for key, value in self._entries.items()}

    def read(self, refs):
        return {key: {"title": self._entries[key][0], "text": self._entries[key][1],
                      "revision": self._entries[key][2]} for key in refs if key in self._entries}


def terminology(extra=()):
    return Sources([("、".join(terms), text, office_domain.REVISION)
                    for terms, text in office_domain._DEFINITIONS] + list(extra))


# General employee guidance only. Holds no grants and cannot select a workflow.
# Both channels use the same reviewed documents and immutable citation keys.
_GUIDES = (
    ("销售合同、交仓与分批发货",
     "先核对品类、包装、数量和单位。合同确认时可把选定的行交仓。仓库在统一调度核对仓库、实物批号和本次数量。"
     "确认合同、交仓和实物发运是不同节点。是否已记账应查正式出库单，是否已发运应核实发运凭证。"),
    ("采购合同、到货和入库",
     "核对采购单的品类、数量和单位。到货时登记本次实际到货，不以采购总量代替到货量。"
     "仓库在统一调度填写或核实实物批号、实际仓库和本次数量，核对无误再确认入库。"
     "在途需要发运依据，尚未全部到货不能直接认定延期。"),
    ("领料、退料及生产入库",
     "先核对工单和配方。仓库可按实际批号和数量准备领料，保存的待确认明细要与实物逐项核对。"
     "实际领料后再确认扣账。剩余原料按实退料，实际产量按工单申报后交仓核对，按实物批次确认入库。"),
    ("库存核对及其他出入库",
     "查库存时核对型号、包装、仓库和批号。其他出入库按实际业务用途选择，填写数量、单位和实际批号。"
     "每个实物批次要可追溯。未核实的期初实物需先核实来源、实际仓库和批号。"
     "销售、采购和工单任务先核对来源单据。"),
    ("单据更正、撤回、作废与冲回",
     "先核对单据状态、后续记录和岗位权限。未正式入账时在允许修改的原单或退回入口修订并保留原因。"
     "已入账的单据应查看相应的更正或冲回入口。销售已扣账但实物尚未发出时核实未发货、填写原因，再按原单冲回规则办理。"
     "已有发货、退货或账务冲突须另行核实，不能直接删除记录。"),
    ("办理进度、原回执与接办",
     "工作区与本人单聊可查本人办理进度。换端接办须核对原事项及最新版本，再由本人重新核对。"
     "未拿到结果时只查原操作的回执，不重复提交。文字或引用不替代原生核对。"),
)


def employee_guides():
    return terminology((title, detail, "workflow.zh.1") for title, detail in _GUIDES)
