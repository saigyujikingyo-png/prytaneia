# 在隔离环境验证私聊、工具和关窗跟进

这里的例子使用本地合成身份、脚本化的推理回调、临时账本和模拟接收端。导入规划器不会加载模型、启动常驻服务或建立连接。运行示例不会获得员工身份、业务写入权或发送权限。脚本通过只说明协议与边界符合断言。模型理解质量、员工实际收到消息、生产性能和发布状态都需要独立证据。

## 一次合成对话的路径

从项目根目录运行。使用 Linux 和 Python 3.11 或更新版本。

~~~sh
python3 -SB -m unittest -v test_portable_semantic test_private_dialogue test_wecom_natural
~~~

[跨端测试](../../test_portable_semantic.py)在合成 Desk 留下一次完整答复，重开私聊账本后由模拟单聊回调继续。两端共用 [PrivateDialogue](private-dialogue.md) 的同一私人空间和当前授权。脚本把这一轮获准的原话及最近记录交给 [Planner](../../office_semantic.py)。再次重开账本时，只能看到已完整交付、目前仍有权查看的内容。替换回执里的请求编号，第二次答复就不会成为另一端的历史。这个测试没有启动实际客户端或连接消息平台。

1. 宿主先核实来源、租户、本人、通道、当前修订和保留规则。清除记录独立保管。解绑、撤权和停用记忆应立即影响取回历史及交付。原生控制和已授权的视图操作保持独立。
2. 每轮构造新的 `Turn` 和 `Planner`。目录缺省为空。`infer(profile, payload)` 仅接收经过筛选的内容。回复须满足[版本化结构](../../office_semantic_profiles.py)。计划可以直接作答、澄清、提议只读核实、准备核对或查询原回执。模型不能决定身份、授权、收件人或执行。编号演示仅使用 `ALP` 和 `BRV` 两组示例前缀。
3. 宿主按[范围约束](../../office_semantic_scope.py)核对字段、日期和历史条件。工具按当前身份独立鉴权，返回实际范围和最少证据。调用前、读回后、显示前分别核验。可见范围扩大、撤权或证据过期时停止。重复提议和超预算会停止该轮。审核日志只保留事件元数据，含提议细节的 `observer` 只供隔离合成测试使用。
4. 解释术语时使用[独立版本的定义](../../office_semantic_sources.py)。成品仓和线边仓有不同的来源。选取、说明和展示时的引用要一致。定义不能代替当次库存或履约数据。

## 单聊交付和兼容边界

[Runtime](../../office_wecom_service.py) 的自然语言接口默认关闭。显式开启语言策略、注入带 `negotiate` 和 `turn` 方法的受信适配器并通过既有接收策略，才可走新入口。`dialogue_ready` 记录本地条件。外部身份核验、签名、传输安全和端到端可达性由接入方独立验证。单元测试可直接向内存 `Host` 注入受控文本回调。

- [协商](../../office_wecom_natural.py)只给本轮绑定和活性检查，不给提问或历史。适配器验证身份与公告，精确返回 `hestia.dialogue/1` 后才处理自然语句。确认旧端未公告时返回 `None`，仅调用旧入口一次。未知版本或验证失败会暂停。已发起新请求后不会再投旧入口。
- 只允许受信的纯文本被动回复。发送前重新核对依据和授权。只有与原请求匹配的成功 ACK，才能触发一次 `record_delivery(stream_id)` 或兼容的 `delivered()`。两个回调互斥。传输受理与中央交付登记分别计数。登记失败、未知或断线时只查证，不重复投递。ACK 无法证明员工已读。
- 正式身份桥、原生卡片与后续操作、外部通知、签名发布和回滚均在独立宿主中维护。此处没有交付这些接入能力。停用时先拒绝新的推理和提议，保留清除代次、既有委托和未决回执。不得根据旧计划补发消息或重复办理。

## 草稿被拒后如何重新核对

[桌面演练入口](../../demo_view_flow.py)保留每个批次、每个动作的独立回执。只有本地草稿明确返回 `rejected` 时才允许为该步重新预览。修改正文或收件人后，必须用当前选择和最新预览摘要显式确认。取消新预览或尚未确认时可查到先前的拒绝回执。已经受理的提醒不会随草稿重试。中断或结果未知时只允许按原操作号查证。

~~~sh
python3 -SB -m unittest -v test_demo_view_flow
~~~

[测试](../../test_demo_view_flow.py)使用单独的临时账本。提醒已受理、初次草稿被拒、修订后草稿保存的例子中，合成接收端共记录一次提醒请求和两次本地草稿尝试，正式提交、外发和远程草稿写入均为零。

## 其他独立演练

| 范围 | 本地复核方法 | 可核实的行为 |
| --- | --- | --- |
| [只读与预览](intent-tools.md) | `python3 -SB -m unittest test_intent_tools` | 来源与权限、提醒条件、先例和网页目录。预览未登记或发送 |
| [视图选择](view-choice.md)与[原生核对](view-effects.md) | `python3 -SB -m unittest test_office_views test_office_view_effects test_office_view_choice` | 本人当前可见顺序、过期、改序和独立确认 |
| [合成回执](tool-receipts.md) | `bash qa_tool_receipts.sh --baseline` 和 `bash qa_tool_receipts.sh` | 需可用的 Bubblewrap 命名空间。旧视图对照与两端模拟回执分别核对 |
| [文档规划](../../office_document_planner.py) | `python3 -SB -m unittest test_document_planner` | 合成双语证据、跨页引用、单位与版本、表格字段对应 |
| [混合扫描页](../../qa_document_planner.py) | `python3 -SB -m unittest qa_document_planner` | 需 Poppler 和可独立创建命名空间的文档沙箱。页码可复制时仍会检查扫描正文。无可信 OCR 时标记不完整 |
| [关窗跟进](quiet-followup.md)与[事件回放](quiet-replay.md) | `python3 -ISB qa_inquiry_chain.py`，再按回放说明运行两个协议 | 受权发布、前台优先、合成跨日、重开与撤权。公开回放只核对可重建的脚本样本 |

使用个别测试的临时目录和合成夹具。不要把工作区原件、模型缓存、私有回执、实际凭据或员工消息放入这些程序。重启恢复和模拟时钟演练不涵盖无人值守的真实跨日运行。
