# 交资料后的整理、答疑和认版

本页说明 Hestia Desk 在 Ubuntu 主机上的收件后端和合成演练。收件协议见 [交资料](wecom-pilot-handoff.md)，日常认版沿用 [Office Git](first-delivery.md)。本次只验证合成身份、隔离库和合成文件。没有连接真实员工、启用生产、请求模型或发送文件。

## 谁能决定什么

| 步骤 | JB 演练身份 | PRK 演练身份 | 权限边界 |
| --- | --- | --- | --- |
| 交件、查回执、申请撤回 | viewer、engineer | manager | 只查本人批次 |
| 核对原件、整理、移交草稿 | qa | editor | 仅本公司当前唯一的资料员 |
| 回答疑点、确认业务范围、决定启用基线 | clerk | buyer | 演练项目中唯一在职且不兼任资料员的编辑 |
| 复核、退回及发布 | planner | lead | 当前复核岗位，须有该文件的发布和查阅权 |

演练按现有岗位分配确定确认人。若出现多位非资料员编辑，系统会暂停业务确认。正式使用前须按公司确认实际岗位、数据权限、时区和保留政策。员工补充说明、文件名、修改时间、重复提交次数和外部建议均不会自动改变正式指向。库存、订单、付款等状态继续由 ERP 裁定。

## 收件快照与清洗

下列员工端操作都通过已配对的 `POST /desk/team` 进入。每个写操作提供单独的 32 位小写十六进制 `nonce`，同号同内容重查原回执。先查原操作，不能把超时当作失败。响应中的 `pin` 是本次决定对应的摘要。后一步的 `previous` 必须等于这一件的最新摘要，初次清洗传 `null`。分页首屏的 `cursor` 为 0，随后使用原样返回的 `next`，为空即结束。

1. 资料员用 `collection.planCut(project)` 核对来源数和例外。用 `collection.freeze(project,pin,nonce)` 一次冻结当时所有新增来源。两步之间有新收件或状态变化时，须重新核对。冻结记录保留截止事件号、时间、来源和当时状态。迟到件、上次未收到而后来补齐的件随下一次冻结进入增量。已封首批按增量办理，不重置旧库。旧首批若仍处于接收中，先按原流程处理完毕。
2. `collection.cuts(project,cursor)` 列快照。`collection.snapshot(cut,cursor)` 按 `seq` 列原路径、原件摘要、批次及位置、当时状态、当前状态、同名冲突和同内容份数。撤回、未收齐、隔离的来源没有清洗权限。已送审件的撤回申请进入纠正流程，暂停待审版本的复核和发布。已发布件由有权同事按原流程纠正。
3. `collection.clean(cut,seq,previous,hint,nonce)` 先按公司从受控原件库复验字节。只在同一公司项目、同一有效资料员授权、同一格式和摘要、同一解析器与策略版本下复用提取结果。旧建议不随副本复用。`collection.candidate(cut,seq)` 回读最近一步及其依据。`collection.discard(cut,seq,previous,reason,nonce)` 撤下这个候选，原件与决定记录保留。可从最新摘要重新清洗。解析隔离件须先解决格式或安全问题。
4. 主机可调用 `office_collection_review.clean_batch(a, actor, cut, cursor=0)`，每次处理至多 40 条来源。每件独立提交，主机重启或任务中断从原游标继续。已完成且权限与策略仍匹配的件直接跳过。已人工处理的件不自动重做。`groups(a, actor, cut, as_of=...)` 给资料员列出当前候选组、冲突字段和需提问的差异。外部推理默认关闭，本模块没有自动导出或调用模型的入口。

## 人工处理与交叉复核

- `collection.compare(cut,seq,other)` 仅比较同一快照内仍可用的两个清洗结果。表格可定位工作表和单元格，文本可定位行，PDF 可定位页。疑似相同和确实同字节分开呈现。翻译件数值冲突保留双方来源。
- `collection.resolve(cut,selection,answer,reason,nonce)` 中 `selection` 为由 `seq`、`previous` 组成的数组。可选均已作废 `obsolete`、暂不清楚 `unclear` 或转给负责人 `refer`。前两者可一起标记至多 32 件。转交最多选两件，需有位置依据，相同内容无需比较。
- 岗位负责人通过 `collection.proposals(cut,cursor)` 查看资料员明确提交的差异与范围。用 `collection.answer(cut,seq,previous,answer,selected,reason,nonce)` 回答问题。`choose` 选一个序号并留空客户，`customer` 为各项指定不同客户，`obsolete` 和 `unclear` 的选择数组留空。`selected` 各项仅含 `seq` 和 `customer`。任何一件已撤回或改版，旧问题都不能继续作答。
- 如有另行授权取得的建议，资料员可在清洗时用 `hint` 录入分类、标题、版本、疑点、问题和实际依据位置，字段为 `category,title,version,conflict,question,location`。平时传 `null`。建议不能改动原始提取结果。人工必须明确拒绝或采纳；拒绝后逐项填入核实结果。已识别为作废、历史或未批草稿的原件不能送审。
- 资料员执行 `collection.organize`。参数为 `cut,seq,previous,title,category,scope,effective,answer,location,decision,resolution,doc,parent,nonce`。`scope` 包含 `product,customer,region,purpose`，用途必填。按客户并行认版时分别选 `customer`、填写客户并给出不同标题，单独选版用 `choose`。生效日按 YYYY-MM-DD 输入，当前演练按 UTC 日界核对。`decision` 无建议时为 `none`，有建议时为 `adopt` 或 `reject`。记录处理依据和位置。新增时 `doc,parent` 传空，修订须绑定原文件和当前正式版。
- 岗位负责人用 `collection.confirm(cut,seq,previous,approve,reason,nonce)` 决定是否认可上述具体范围。通过后，资料员通过既有 `plan` 和 `commit` 的 `collect` 动作提交单件草稿，原件来源仅含 `collection` 一个字段，值为该次岗位确认的 `pin`。文件、标题、分类、客户范围和父版本均须匹配。仅在提交时把已验证原件写入 Office 的受控对象库，不经过七天私人移交副本。
- 另一位有权者在原团队资料流程中复核、退回或发布。资料员、确认人及复核人的权限会重新核验，撤权后恢复同名岗位也不会恢复旧授权。初始基线启用前不可发布。普通员工只能读取已发布且当前有权查看的资料。

## 基线及隔离恢复

资料员和岗位负责人使用 `collection.baseline(cut,cursor)` 查初始或增量清单。未决件显示“尚无已核准依据”。资料员可查原批次、位置、接收事件和摘要，负责人只看审查所需范围。已送审件列出处理决定、适用范围、日期、岗位确认人、复核人、正式版和历史发布记录。查看正式版时，资料员也可按 `collection` 引用回查来源。

首次启用须由本地维护流程调用 `office_collection_review.rehearse(a, actor, cut, backup_dir, restore_dir)`。指定两个未使用的独立私有目录，备份保留数据库、原件和回执，恢复目录保留 `RESTORE-FENCED` 标记。程序以只读方式在隔离副本重建清单，核对恢复对象、快照、版本、复核和当前授权，记录对账摘要、备份摘要和检查点。员工请求不能指定主机路径。

负责人用 `collection.activate(cut,pin,evidence,reason,nonce)` 明确确认该份清单。`pin` 和 `evidence` 取自同一次 `collection.baseline` 回读。对账后清单变化时须重新演练。启用只记录决定，正式发布仍须由复核人逐件执行。增量修订保留初始收件快照及 `atActivation` 所列当时状态。每个文件的当前正式指向仍由 Office Git 管理。

离线合成回归从源码目录运行 `python3 -SB -m unittest -v test_collection_review`。测试覆盖收件后的证据、审查、恢复、撤权、回执丢失、翻译差异与增量修订。员工交件页面和后台审查接口分别验收。合成脚本运行时长不能代表实际人工处理耗时。
