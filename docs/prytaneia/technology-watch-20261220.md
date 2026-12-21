# Prytaneia 技术观察 · 2026 年 12 月 20 日

面向 8–10 人团队的决策记录。沿用 [12 月 10 日调研的 O1–O4](../technology-watch-20261210.md) 和 [Office Git 原设计](../office-git-control-plane-20261210.md)。本轮用本机合成材料检验两件事。多人并行起草时，怎样减少失效的复核？两份材料看起来一样，能不能自动沿用旧决定？

**建议按同一张正式单据安排最后复核，起草和初步比对仍可并行。** 在[十人合成对照](record-merge.md)中，两个流程交付的六对最终单据逐字相同。把复核挪到轮到该份草稿发布之前，合并后新增复核从 66 次降到 36 次。另有三份合成表，打印结果相同，数量却分别是文本、数字和公式。版本判断必须回到原件。

**12 月 21 日补记。** 微盘分页、文档原件复核、库存只读预检和中断恢复已经完成[本机合成验收](office-pipelines.md)。下文保留 12 月 20 日的调研口径。

## 一、新闻里哪些变化值得跟进

| 日期与一手资料 | 可核实的变化 | 对 Hestia 的取舍 |
| --- | --- | --- |
| 12 月 18 日，[Nextcloud 社区年度回顾](https://nextcloud.com/blog/nextcloud-2026-wrap-up/) | 多家机构合作推出基于 Euro-Office 的 Nextcloud Office。 | 以后需要在线协同编辑时，可把编辑器作为工作副本入口。接入前先试旧版另存、断网重连、撤权后的迟到保存。现阶段不加第二套正式文件库。 |
| 12 月 16 日，[Google Workspace Business 更新](https://workspaceupdates.googleblog.com/2026/12/bringing-gemini-agent-and-new-admin-controls-to-Google-Workspace-Business-plans.html) | Standard 和 Plus 的公告把跨应用上下文、多步或定时工作与管理员批准的连接器放在一起。 | 晚间整理可延续至早间交班。前一晚读到的内容，交付前仍要检查当前收件人、版本和用途。共享上下文不能自动扩权。 |
| 12 月 15 日，[OpenAI 企业使用报告](https://openai.com/index/enterprise-ai-in-2027/)与 [Anthropic 内部研究](https://www.anthropic.com/institute/scaling-agents) | 前者统计的企业输出词元中，智能体产品占比半年从 38% 升至 76%。后者披露 10 月内部常用平台约 4.3 万个并发智能体。 | 两个分母不同，均不能推出团队收益。我们跟踪一张单据被几次重审、几次旧版提交被拦住、最终还有几件遗漏。 |
| 12 月 15 日，[Temporal Agent Kit](https://temporal.io/blog/temporal-agent-harness-durable-agent-infrastructure) | 以可恢复工作流承载多步任务和审批。发布时仍处在公开预览前。 | 复用[活动幂等原则](https://docs.temporal.io/activity-definition)，这次实测进程在提交前后分别退出。当前沿用单机账本，无需部署额外调度服务。 |
| 12 月 7 日，[SQLite 3.55.0 发布说明](https://www.sqlite.org/news.html) | 上游持续修复问题。另有[官方 WAL 重置缺陷说明](https://www.sqlite.org/wal.html)，触发条件包含同库多连接同时写入或做检查点。 | 本轮新建库实读为 DELETE 日志、独占连接。此结果不覆盖已有 WAL 部署。若切换模式，须核实际运行库、修复回补、备份与并发恢复。 |
| 11 月 10–11 日，[MCP 文件扩展讨论](https://blog.modelcontextprotocol.io/posts/exploring-file-uploads-and-downloads-in-mcp/)及[版本节奏](https://blog.modelcontextprotocol.io/posts/mcp-release-cycle/) | 探索小件内联、大件带外，并核对长度和摘要。下载结果如何表达仍有未决项。规范常规发布拟在 3 月和 9 月。 | 沿用 [250 MiB 二进制入口](../alpha/api.md#binary-file-transfers)。模型只取得获准的短引用。将来对接时固定协议版本和能力，缺少能力时不发正文。 |
| 11 月 6 日，[微软 Work IQ SharePoint 工具预览](https://devblogs.microsoft.com/microsoft365dev/work-iq-sharepoint-mcp-tools/) | 可发现列表、文件、版本和审批操作，在登录用户已有权限内运行。 | 工具应按当事人和任务列出。执行时由后端重新查权，员工分身不得沿用中央机器人的发信权限。 |

**如何检验组织层面的价值。** [Dillon 等的六个月随机现场研究](https://arxiv.org/abs/2504.11436)涵盖 66 家企业、7,137 位知识工作者。实验后半段，被提供工具并使用的员工每周用于邮件的时间少约两小时，研究未检出个人获得工具后任务数量或构成的变化。它没有证明使用 AI 必然加剧内耗。要检验本产品的主张，还得跟踪同一件工作的跨岗位结果。

## 二、可以直接复用的成熟机制

1. **按原件和共同起点核对。** 借鉴 [Git 三方合并](https://git-scm.com/docs/git-merge-file)和 [Dolt 单元格冲突](https://www.dolthub.com/docs/concepts/dolt/git/conflicts/)。每个登记字段按原字符串比较，冲突时整单停止。原始 XLSX、PDF、邮件维持整版处理。Git 只参加离线对照，服务不调用 Git，也不引入 Dolt。
2. **临发布再核对。** [GitHub 合并队列](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)针对更新后的目标分支复查。这里复用了核对次序。正式写入仍用[预期旧值](https://git-scm.com/docs/git-update-ref)和既有 [SQLite 事务](https://www.sqlite.org/lang_transaction.html)。本期比较了两种调用顺序，没有上线后台排队服务。
3. **分开保存原件和可重建的阅读材料。** [LibreOffice 无界面转换](https://help.libreoffice.org/latest/en-US/text/shared/guide/convertfilters.html)与 [Poppler 文本提取](https://manpages.debian.org/bookworm/poppler-utils/pdftotext.1.en.html)已用于自生成文件的离线测试。[Open XML 公式说明](https://learn.microsoft.com/en-us/office/open-xml/spreadsheet/working-with-formulas)区分公式与上次计算缓存。预览、检索和摘要可复用，审批依据仍要指回原文件版本和确切单元格。
4. **接入身份与员工分开。** [飞书 CLI 的公开说明](https://www.feishu.cn/content/article/7641519075810069471)区分用户授权和应用授权。企业微信与 ERP 仍须各自核对接口、收件范围和回执。本轮未验证企业微信的实际投递与去重，也未连接真实企业系统。

### 企业微信的两条可复用管线

逐份核对 WecomTeam 仓库，以下为源码口径。企业账号准入、实际消息、微盘原件及邮件收发均未测试。

- **微盘与文档的读取候选。** [wecom-cli 1.3.6](https://github.com/WecomTeam/wecom-cli/blob/e65c6a09421a5c24d6d539f104c5ea08c229d44f/README.md#L15-L32) 提供文档、邮件、微盘、待办等命令。[1.3.5 变更记录](https://github.com/WecomTeam/wecom-cli/blob/e65c6a09421a5c24d6d539f104c5ea08c229d44f/CHANGELOG.md#L11-L18)说明后续页失败可以留下前面已写入的 NDJSON。建议先只开放列举和取件，逐页记原对象、修订和游标。只有查到明确末页且完成授权复查，才能声称本次清点完整。查询中断、失权或缺页均不能推断源文件已删除。已获准的单件再走[现有收件流程](intake.md)。
- **中央 Hestia 的通知候选。** [Python 机器人 SDK](https://github.com/WecomTeam/wecom-aibot-python-sdk/blob/6bcb59a9a636c566f4c6ea5268b228e3def1611a/README.md)支持长连接、重连和模板卡片，仓库[版本字段](https://github.com/WecomTeam/wecom-aibot-python-sdk/blob/6bcb59a9a636c566f4c6ea5268b228e3def1611a/pyproject.toml)为 1.0.1。[主动发送](https://github.com/WecomTeam/wecom-aibot-python-sdk/blob/6bcb59a9a636c566f4c6ea5268b228e3def1611a/aibot/client.py#L286-L302)每次生成新的请求号，[等待确认超时](https://github.com/WecomTeam/wecom-aibot-python-sdk/blob/6bcb59a9a636c566f4c6ea5268b228e3def1611a/aibot/ws.py#L484-L530)会抛出异常。断线重连不能证明上封消息未送到。建议员工分身只提议，中央身份查权后发送。失去确认就转入待对账，禁止换号盲发。
- **先保内部交接。** CLI 对主动通知写明的对象是机器人最近交谈过的会话，不能从通讯录成员推断可达性。早间待办先落在受权工作区，企微做提醒。区分后端接受、平台回执与员工已处理。没有接通企业账号也能完成内部交接。

[后续实测](notification-receipts.md)已对原 SDK 的发送队列注入丢失与迟到确认，另在本地收件箱复现并修复更换申请编号造成的重复提交。没有调用企业接口。

上线前最小反例包括第二页断线、重复页、文件下载中断、转岗后旧会话、群成员变化、投递后确认丢失。当前[发件与对账](../../office_tools.py)只支持本地合成目标，不可直接用平台返回的成功码替代原回执。

## 三、值得试验，但还不作为上线依赖

| 管线 | 首个合成验收 | 暂停条件 |
| --- | --- | --- |
| 表格、PDF、扫描件 | 结构化源先读原字段。分别试 [Docling 的多格式读取](https://docling-project.github.io/docling/usage/supported_formats/) 与 [PaddleOCR 的版面和表格分析](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/PP-StructureV3.html)。准备中英日混排、跨页表格、前导零、合并单元格和旧公式值，逐格对原件。 | 金额、数量、日期、单位、币种或来源页任一不确定，交人复核。真实文件处理前须有隔离、限额、禁宏与外链、超时回收验证。本轮未对这两套工具做实测。 |
| ERP 只读核对与大文件入口 | 给原业务对象附外部修订和本地工作副本的来源，先测中断恢复与旧版本覆盖拒绝。可参考 [Graph 上传会话的条件请求](https://learn.microsoft.com/en-us/graph/api/driveitem-createuploadsession?view=graph-rest-1.0)。 | 外部版本缺失或权限失效先停。外部动作结果不明时对账，不能把本地草稿重试规则推广到邮件、付款或 ERP 写入。 |
| 本地模型上下文复用 | 维持 [Gemma 和当前服务配置](gemma.md)。另行验证相同授权前缀、不同员工、撤权再授权、满负荷与模型切换。 | [vLLM 官方说明](https://docs.vllm.ai/en/stable/usage/security/)明确共享进程的缓存盐不能充当租户隔离。当前关闭前缀缓存。本轮没有调用模型或占用目标主机。 |

## 四、稳定性怎么验

- 同单据分别数草稿、有效发布、版本冲突、失效复核和需人工判断的字段。最后按原单据号逐件核对，不能只比 API 成功率。
- 从接收、准备、复核到对外执行，每一步都应能指出原版本和当时权限。进程中断要区分未提交、已提交但回复丢失，以及外部结果未知。
- 试点再观察从第一次冲突到关联方知悉的时间、误提醒和漏提醒、对外交付错误、人工返工分钟。此次测试没有员工、真实消息或生产数据，无法估算这些指标。
