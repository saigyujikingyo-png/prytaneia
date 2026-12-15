# Prytaneia · 共享认知基础设施

**One hearth. Many minds.**  一处共同的炉火，许多独立的思想。

销售希望在采购确认交期时收到答复。采购有权确认这份订单，销售有权读它。即使推理服务关闭，调用方也能断开连接，再按各自身份查询。交期更正会替代旧回执。旧依据失效时，之后的读取会隐去旧内容。两人的私人草稿仍由各自控制。

[产品原则](../alpha/overview-zh.md#产品原则)是让协作能力跟得上个人产出。先查清谁能确认事实，谁在用哪一版，发生冲突时谁需要协调。已有交接足够快时，额外审批可能只会增加负担。我们把误报、重复复核和无关岗位受到的打扰也列入验收。

## 产品边界

Prytaneia 只交付后端。业务调用通过受权 API 进入同一事务与权限体系。命令行用于服务管理和合成测试。工作区是按身份隔离的数据与操作，收件箱是按权限查询的持久回执。产品不提供页面、桌面客户端或静态站点。

| 名称 | 职责 | 边界 |
| --- | --- | --- |
| Prytaneia（原 Galatea Office） | 整个独立办公产品。维护组织文件、事实、授权、持续任务、工具和可替换的计算服务 | 保留人工工作流、专业判断、审批和申诉。仅处理明确交付或获授权的资料。禁止员工行为监控、按计算用量排名和扫描私人桌面 |
| Hestia（Ἑστία） | 组织内逻辑统一的持续智能体。按同一套制度服务获授权的员工和管理人员 | 任务、工作区、提示和回执按权限隔离。模型不得自授权限、改写制度或把生成内容当成已执行的事务。本分支仅实施其中有明确合同的流程 |
| Galatea | 独立的具身认知、神经状态、感知、记忆和学习研究 | 研究环境、身份、数据和硬件实验与这里分开。产品没有依赖该项目的运行时 |

共享意味着对当前有权事实和任务负责的逻辑权威只有一个。每位参与者可以选择不用模型。人类发布的确认记录表明谁在什么正式版本上作了陈述。它不能证明供应商已经发货。Prytaneia Git、Runtime、Workspace、Constitution 仍是描述性的工作名称。

## 名称及仓库映射

GitHub 仓库已于 2026-12-13 更名为 [saigyujikingyo-png/prytaneia](https://github.com/saigyujikingyo-png/prytaneia)，数字 ID 仍为 `1475769088`。旧址 [galatea-office](https://github.com/saigyujikingyo-png/galatea-office) 保留跳转。已有克隆可在确认原远端指向同一仓库后执行以下命令。

```sh
git remote set-url origin https://github.com/saigyujikingyo-png/prytaneia.git
git ls-remote origin HEAD
```

产品命名沿用[原决议](https://github.com/saigyujikingyo-png/prytaneia/blob/6d7b4ec3134836e738370573bc33d9e82ed11ec3/docs/ADR-prytaneia-hestia-20261210.md)。[命名提案 #5](https://github.com/saigyujikingyo-png/prytaneia/pull/5) 记录了当时的迁移状态。本分支从 [Alpha #4](https://github.com/saigyujikingyo-png/prytaneia/pull/4) 的 [2c267aa](https://github.com/saigyujikingyo-png/prytaneia/commit/2c267aabbd84ba039fc102a3836fa24ba76a1924) 继续。原始任务书、评测数据与引用保留各自时代的名称。使用历史环境的调用方仍须遵守以下约定。

| 兼容面 | 当前约定与检查 |
| --- | --- |
| 项目入口 | 保留旧仓库、PR 和提交链接，保留许可和署名。原仓库 ID、原始实验记录和历史引文保留 |
| 运行入口 | `office_web.py`、`office_*.py`、导入名、部署参数及工作目录不随称呼改变。旧示例使用原有命令 |
| 认证与协议 | 签发者 `office-gateway`、受众 `galatea-office-alpha` 和已认证的 API 继续严格校验。别名不得扩大受众或放宽权限 |
| 持久状态 | `ledger.sqlite`、内容寻址对象、命令标识、任务版本与回执保留。后续的结构升级单独执行和验证，不能靠改文件名完成 |
| 推理与实验 | 权重锁、缓存隔离、容器标签、原测量与工件目录按原合同。不同机型或模型的结论不可互换。发布、分发名、域名和部署各自另行决定 |

## 这一版可以实际验证什么

- [订单提前预警](order-signals.md)让销售、生产、采购和仓库在相关的两项依据都有效时看见交期或库存问题。核对只在已放行的项目内发生。员工可以展开一条提示，无须拉取整单信息。

- [资料交接与 Office Git 入库](intake.md)用十个岗位把 40 件主动交付的资料送进各自的工作区，再由员工选择团队草稿。另验同版跳过、过期、提交中断和大文件恢复。

- [Office Git 按用途核对](record-review.md)对照交付前的复核和交付后的更正。员工可以在原期限内保留未受影响的决定。来源负责人能查看哪一项条件发生了变化。

- [一张订单的对照实验](coordination-window.md)把相同交期变更放进 11 组配对流程，逐件核对过期承诺、送达后更正和额外复核。十人试验另查最小权限和交接。

- [交接与两级放行](continuity.md)验证一条跨三个项目的工作链，从下班标记到次日更正。另见[ERP 接口合成约定](erp-contract.md)。

- [跨主体协作](coordination.md)用同一个后端跑工贸报价、设计交付和咨询报告，验证按岗位放行、同父草稿分支、交接、更正和未知回执处理。文中有十人同时读待办的本机对照。

- [纯后端验收](../../qa_backend.py) 在推理关闭时启动本机服务，用三个合成身份通过 HTTP 验证授权、发布、跟进、重启后取件、更正与撤权。另见[启动与恢复](../alpha/operations.md)。
- [API 与权限](../alpha/api.md) 说明事项键、版本和预期记录的比较、回执替代、任务衍生草稿、临时权限与交付边界。每次查询都重新核对当时的版本与权限。已合法送达并另行保存的副本无法远程收回。
- [订阅成本实测](confirmed-field-trial.md) 用 128 个任务检验一次变更影响了哪些订阅。观察范围限于合成 CPU 环境。没有换算组织生产率。
- 硬件目标为双 RTX PRO 4000 Blackwell。按 [Gemma 4 31B 和 Qwen 27B 的候选记录](model-selection.md)核对权重索引和实际文本模板。公开合成输入已在 CPU 上分词。双卡推理、真实业务和生产部署仍待独立验证。[历史硬件数据](../alpha/hardware.md)保留原口径。
