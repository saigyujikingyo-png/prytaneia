# Hestia Views 的三个独立核对流程

这是离线 P1 演练。全部身份、原单、附件目录和回执均为合成夹具，使用单独的临时 SQLite 文件。程序没有网络、模型、邮箱写入或真实 ERP 执行能力。只读卡的 `detail` 权限仍只允许查看。下面的演练不修改卡协议或现有业务接口。

| 员工希望办理的事 | 宿主须另行核实 | 目的端得到什么 | 回执含义 |
| --- | --- | --- | --- |
| 核对已有 ERP 原单 | 库存读取、岗位核对权、独立原单、版本、公司和所选行 | 原单号和版本、品类、实物批号、仓库、规格、原单数量及单位、前后状态和风险 | 原单、版本和流水关联全匹配才标记 `committed`。只有草稿或材料不一致均待核对 |
| 请中央 Hestia 提醒采购 | 本人有申请提醒权限且收件人在当前可用目录内 | 固定中央身份、所选的一名采购和“请回到 Hestia AI 工作区，打开「今日待办」核对。” | `accepted` 仅表示模拟服务已受理。无送达声明 |
| 写一封询价邮件 | 已验证的合成邮箱、个人邮件只读权、所选供应商在目录内 | 固定本地账号、单个目标、选定的询价短句和可选的合成附件名及版本 | `local_draft` 只表示工作区保存了本地副本。没有远端草稿或发信动作 |

## 宿主如何演练

从仓库根目录用 Python 3.11 或以上版本运行 `python3 -BS -m unittest -v test_office_view_effects`。测试只使用标准库。

```python
from tempfile import TemporaryDirectory
from pathlib import Path
from office_view_effects import Effects, Grant, Order, StockRow

with TemporaryDirectory() as temp:
    effects = Effects(Path(temp) / "synthetic.db", clock=lambda: 100)
    grant = Grant("member1", "AA", "desk1", "desk", 1, 1, 160,
                  ("stock.read", "erp.review", "wecom.remind", "mail.read"))
    row = StockRow("a" * 32, 1, "SYN-42", "0007", "合成仓", "20 kg/箱", "41.125", "kg", "AA")
    native = Order("SYN-ORD-1", 1, "AA", row.ref, "5.30", "kg")
    effects.bind(grant, row, order=native)
    p = effects.prepare(grant, row.ref, "wecom", recipient="buyer1")
    # 员工看到本次预览并对这一项作出明确选择后，宿主才进入确认。
    effects.confirm(grant, p["ticket"], p["digest"])
    assert effects.recover(grant, p["operation"])["state"] == "accepted"
    assert effects.counts() == {"erp": 0, "wecom": 1, "mail": 0}
```

- 受信宿主按当前会话解析员工、公司、通道、连接代次、授权版本、期限和能力。从当前展示顺序定位行后须向原业务端重新核实。把已核实的行句柄传给 `StockRow.ref`，保留批号前导零和精确十进制。宿主需要将授权期限限制在来源与会话中较早的截止时间，提供同一时间基准。连接或授权变化须先刷新绑定或撤权。此离线夹具无法自行察觉外部业务变化。
- `bind`、`configure`、`allow_recipient`、`revoke`、`pause`、`reserve` 和 `dispatch` 只给合成宿主。禁止把客户端、文件或模型提供的字典构造成授权或业务记录。缺少独立原单时省略 `order`，ERP 动作保持关闭。库存查询中的可用量不填入原单数量。
- 独立试验入口 `request(grant, raw, verify_only=False)` 接收一条 JSON 字符串，`grant` 来自连接。只接受整数 `v=1` 和下表各事件的完整字段。拒绝重复键、额外字段、任意插件、外部地址、文件路径和正文。不得将此消息附加到既有业务路由。核对票据与内容摘要留在宿主，模型没有确认接口。
- `prepare` 返回单项预览，宿主向本人展示 `preview`，目的端只处理 `payload`。合成编辑仅支持两种审核过的短句和两版固定附件元数据。重新选择收件人、短句或版本会使旧预览失效，最长有效期 60 秒。需要真实附件、自由正文、外部消息、非目录目标或原生强认证时，继续使用原工具。

| event | 除 v、event 外的字段 |
| --- | --- |
| prepare | ref、action、recipient、wording、attachment。空选项传空字符串。erp 无收件人，wecom 仅 buyer1 或 buyer2，mail 仅 supplier1 或 supplier2。仅 mail 可选 lead_time、guide1 或 guide2 |
| confirm | ticket、digest。只接受一次本人核对的一个操作 |
| cancel | ticket。仅停止尚未交给模拟目的端的操作 |
| recover | operation。只读原关联，不创建提案或票据。verify_only 仅接受此事件 |

## 回执及中断恢复

SQLite 写事务同时消费票据并登记唯一待投递记录。最后交付前再次核对当前权限、原单和数据版本、目标、内容摘要和过期时间。合成接收端在同一个本地写锁内记录一次调用，回执随后单独结算。可以在两步中间模拟进程中断。单机模型无法证明远程服务的事务或幂等行为。

`prepared` 可核对，`confirmed` 已登记但尚未提交，`submitting` 已开始交付。双击只读已有状态。中断后用 `recover` 查原操作，证据不足停在 `unknown` 并交人工核实。新卡和更换收件人不能绕过待核实的效果。员工看不到另一人的回执。已受理或保存完毕时，取消不会改写已发生的事实。

`configure("mail", enabled=False)` 单独暂停该分支。全停用 `pause()` 同时撤回三个分支未提交的预览和待投递项。重新启用也不恢复旧票。仍有权限时可核查原结果。断开连接用 `online=False`，只在恢复连接后查证未知回执。权限撤销用 `revoke(grant)`。审计只包含脱敏追踪号、动作、来源版本和状态。SQLite 夹具另含合成原件和本地草稿，测试结束销毁，不作为日志或提交物。

## 逐项验收

下表的次数是进入假接收端的预期调用数，也计入超时或明确拒绝的尝试。三列顺序为 ERP、中央提醒、本地草稿。每项均在 [自动化测试](../../test_office_view_effects.py) 中独立验证，所有真实业务写入、远程邮件和消息调用均为零。

| 题号 | 本项可观察结果 | ERP | 提醒 | 本地 |
| --- | --- | ---: | ---: | ---: |
| V13 | 预览无库存明细，收件权限撤销后不能确认 | 0 | 0 | 0 |
| V14 | 修改附件或短句后仅新预览可保存 | 0 | 0 | 1 |
| V15 | 换端后旧卡作废，新端逐单复核一次 | 1 | 0 | 0 |
| V16 | 八个并发确认共用一个原操作 | 0 | 1 | 0 |
| V17 | 仅草稿保持未知，单独查原回执一次 | 1 | 0 | 0 |
| V18 | 只显示已受理 | 0 | 1 | 0 |
| V19 | 邮箱只读权下只保存本地草稿 | 0 | 0 | 1 |
| V20 | 重启后仅查超时的邮件分支一次，不重发 | 0 | 1 | 1 |
| V21 | 仅核查模式拒绝准备、确认和取消，保留原结果 | 0 | 1 | 0 |
| V24 | 禁用写后仍可查原受理，旧预览不可复用 | 0 | 1 | 0 |
| V27 | 确认与交付间库存修订使原票失效 | 0 | 0 | 0 |
| V28 | 两个连接断开时明确显示离线 | 0 | 0 | 0 |
| V29 | 伪造动作、重复键和额外字段全部拒绝 | 0 | 0 | 0 |
| V30 | 收件人变化后仅新票可用 | 0 | 1 | 0 |

其他测试包括两人核对同一原单、双端竞态、原单版本变化、停用后恢复、事务失败、权限撤销、过期、丢回包、取消与错误单号。生产环境的原生授权、真实回执、实际投递和外部平台限额仍需另行验证。
