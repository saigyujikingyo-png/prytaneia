# Hestia Desk 交资料协议 v1

仅使用现有已配对并打开的工作区会话，沿用 `POST /desk/team`，`home` 返回 `intake:true` 表示支持。未配对、旧服务或无项目权限不得改走聊天附件或企微。除 put 外原有 JSON 请求上限 1,500,000 UTF-8 字节。每个请求含 `op` 及表中全部字段，拒绝额外字段。例中时间均为 Unix 秒，id、nonce 为客户端各自随机生成的 32 个小写十六进制字符。员工 id 只在本人、本项目下有效。服务器单独维护不对员工展示的资料员批次号。

| op | 其他字段 | 成功返回 |
| --- | --- | --- |
| intake.projects | 无 | `{projects:[{id,label,receiver,route}],maxFile:262144000,maxFiles:500,chunk:4194304,types:["csv",...]}`，项目即公司，receiver 为员工代号，route 为绑定当前双方权限的 64 位小写十六进制串 |
| intake.begin | project,id,route,files,note,purpose,current | 完整批次。确认前在客户端保留 id、项目和 route。files 为有序数组 `[{path,size,digest}]`，digest 为原件全部字节的 SHA-256 小写 hex。说明、用途、已知现行版本可分别用空串。相同清单同号重试返回现状，内容变更须重新确认另开批次 |
| intake.mine | project,before | `{batches:[概览],next:null}`，首屏 before=null，next 非空时为末条 id，原样传给下一次 before。降序，每页最多 20 批 |
| intake.status | project,id | 完整批次。失败、重开、补交先查此接口，获取逐项真实状态及 offset |
| intake.put | project,id,position,offset,digest | `{id,project,item:逐件状态}`，二进制 body 为该块原始字节，metadata.digest 为当块 SHA-256 小写 hex。收到末块即整件复核，成功响应以 item.state 为准 |
| intake.note | project,id,nonce,note | 完整批次。追加非空说明，原文保留，相同 nonce 只记录一次 |
| intake.withdraw | project,id,position,nonce,reason | 完整批次。reason 可空。缺件、待整理、隔离件立即停止处理，已送审则保留 filed 和 correction=true，提示资料员按原流程纠正 |

概览为 `{project,id,receiver,created,count,bytes,received,missing,withdrawn,quarantined,filed}`，其中各项计数互斥。完整批次另含 `{note,purpose,current,notes:[{note,at}],items:[逐件状态]}`。逐件状态为 `{position,path,size,digest,state,offset,receipt,received,correction}`，position 自 0 开始，对应确认时数组顺序。已收或已送审两者分别为不透明的 64 位小写十六进制回执串及接收时间，offset=size。缺件与隔离项两者均为 null。隔离项 offset=size。撤回件保留此前的回执和接收时间，仅撤回缺件时将 offset 归零。state 为 missing、received、quarantined、withdrawn、filed。仅 missing 可续传。received 仅表示已收、未成正式资料，quarantined 表示格式或安全检查未过，隔离留存，禁止当作已收。历史回执保留，展示以当前 state 为准。

- 二进制沿用 application/octet-stream，Prytaneia-Metadata 为包括 op 的 UTF-8 JSON 经 URL-safe Base64 含填充，唯一 Content-Length。每次按 offset 顺序传 4 MiB 或不足 4 MiB 的全部剩余内容。断线查原批，按服务端 offset 续传原始同版字节，重选件须比对完整 digest。
- 单批 1 至 500 个合格文件，单件 1 字节至 250 MiB。同路径不同项可并存。格式沿用 archive 的 txt csv tsv md pdf docx xlsx pptx jpg jpeg png。path 仅可移植相对路径，按 / 分段，最多 16 段、全长 800 字符，末段 140 字符，单段 160 字符且最多 255 UTF-8 字节，禁止隐藏、临时、保留名、前后空白、反斜线和路径穿越。说明及原因最多 280 字符，purpose/current 最多 120 字符，均单行。客户端预先逐项提示跳过原因，仅提交明确确认的合格项。
- 401/403 表示未登录或已失权。404 表示当前有权但本人查无该批，复核项目与清单、经本人确认后可发原 begin。400/413 字段或容量上限错误，409 偏移、校验或版本冲突，507 空间不足，503 存储或状态不可确认。网络丢失和不确定错误不盲重传，先按原 id 回查。
- 资料员接口与提交人分离。提交人须具备本项目 reader、intake 及有效员工身份，接收人由本项目唯一有效的 editor、custodian 决定。资料员查看清单沿用 intake.queue(project,before) 和 intake.inspect(project,id)，这里的 id 仅为资料员内部批次号。无任意收件人、聊天转存、模型或自动发布。

## 同一原件适用于两个组织

沿用当前已授权的收件项目。提交时仅依据员工明确确认的初始说明，把一份待整理原件标为单方适用或双方共用。含糊或矛盾时保留为待核。标记不增加任何人的权限，后续留言、附件内容和模型生成的说明均不能更改原始证据。人工核对后另行确定正式发布范围。

[工作区追问与表格协议](docs/prytaneia/desk-answers.md)说明无需新建专门页面的交互方式，以及个人查询与收件之间的权限边界。

## 保全与恢复

- 本次只挂载在显式启用团队功能的 Desk 合成工作区。演练使用本机回环 TLS，未开放局域网、员工账户、企业微信或生产入口。沿用每人每分钟 240 次请求的现有限流，429 时等待后按原号查询。提交人或资料员换岗会使确认时的 route 失效。失去权限时立即停止。恢复授权后可以核对历史回执，原有未完批次不能沿过期 route 继续写入。
- 清单、顺序、来源、回执、备注、撤回和送审去向随 Office Git v17 写入本地事务账本。旧 v16 首次升级前会留下 `ledger.pre-v17.sqlite`，若需退回须同时还原升级前的一致备份，旧写入方拒绝打开 v17。不要用旧账本覆盖已有收件记录。
- 每家公司使用独立的私有 `collections/<项目>/objects`，对象名称只取服务端验证的内容摘要。传入路径只作来源标签。每个来源都独立核验、登记、计入公司额度，即使物理内容复用也不跳传。合成演练额度为每项目 16,000 MiB，另为合并分块保留一个最大文件的空间。暂存和数据库还需实际可用磁盘。未完成件撤回会释放其预留空间。已完整接收、隔离和撤回的原件保全至公司明确处置，未配置自动清除或七天到期。正式保留期限、误交处置和容量应在开通前由公司确认。
- 先隔离并校验字节，再执行静态检查。文本按 UTF-8，PDF 检查标识、结束标记与可疑动作，图片检查文件特征。Office 包需通过主部件、目录边界、压缩比、CRC、宏、外链和活动内容检查。当前 Office 包的静态检查上限为 32 MiB 压缩、128 MiB 展开、24 MiB 单部件及 2,000 个部件。不能通过检查时保留隔离副本，避免将文件标成已收。静态检查不能替代恶意软件扫描、隔离解析或人工认版。
- 只有已提交事务的块计入 offset。确认整件与清单不符时舍弃不可信的未完成分块，原清单保持不变。内容变化须经员工重新确认另开批次。收到 503 或发现损坏时，停止提交并校验原批次、独立备份与回执。无法确认前不要反复发送同一末块。
- 沿用 `office_storage.backup`，存在独立对象时生成格式 2 清单。备份同时覆盖完成件、隔离件、完整撤回件、仍需续传的分块及账本。保留独立可信的清单摘要。用 `restore` 恢复到全新目录，撤权状态随同回放，`RESTORE-FENCED` 保持生效。实际启用前须再次核对权限，并仅用可信的当前备份和摘要调用原有 `release_restore`。演练只对合成副本解除围栏。

## 合成验证

在源码目录执行以下命令。第一条使用临时身份和回环 HTTPS，生成聚合结果。第二条另测逐件撤回、同号冲突、进程在事务提交前后中断、错误字节、限额、回执响应途中撤权和恢复校验。模拟的第八天使用隔离副本上的测试时钟。

```sh
python3 -ISB qa_collection.py
python3 -SB -m unittest test_office_collection test_collection_review test_collection_evidence
```
