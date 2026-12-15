# 资料交接与 Office Git 入库

一名销售交来新版清单、一份装箱单、一份已经生效的规范和一条私人备忘。四份都能进入销售的工作区。销售只把前三份与公司文档配对。系统发现规范的字节和正式版完全相同，确认后只产生两条草稿。采购可以复核这两条草稿，个人备忘留在销售自己的工作区。

**交接时要区分收到资料、确认已有同版、建立草稿和正式发布。** 任何一步都不会删除原件。现有 ERP 继续决定其业务事实。没有人能凭一份附件直接改变库存、订单、付款或客户承诺。

## 谁能做什么

| 经办人 | 动作 | 能核对的结果 |
| --- | --- | --- |
| 受信本机操作员 | 在服务停机时选定交接目录、收件人和逐件文件名，检查预演，按确认过的摘要执行 | 批次凭据、私件号、容量和到期时间。日志把操作员代收与员工本人上传分开 |
| 收件员工 | 从自己的简报查看新到计数，进入私人工作区，选定要交给团队的项目、目标文档和父版本 | 哪些文件会建草稿，哪些文件与指定正式版本逐字相同。可以不提交 |
| 获授权的复核人和发布人 | 沿既有分支检查内容、版本和授权，再决定复核与发布 | 新的正式版本，或仍未批准的草稿。受控文件保留原证据和用途检查 |

这是 Ubuntu 本地后端和授权 API。服务不会发现 Windows 目录，不接管个人微信、企业微信微盘、浏览器或邮箱。这里也没有文档转换、OCR、病毒扫描或语义等价判断。源目录的批准、文件筛查、备份、保留和原件处置仍由组织负责。当前只验证合成资料。

## 一次本机演练

使用全新的临时目录和合成账号。演练不需要模型。从仓库根目录运行，选择新的输出路径。

```sh
umask 077
R=$(mktemp -d)
mkdir -m 700 "$R/tmp" "$R/inbox"
export TMPDIR="$R/tmp" TEMP="$R/tmp" TMP="$R/tmp"
python3 -SB office_web.py init-demo --data "$R/office" --tokens "$R/tokens"
printf '%s\n' 'synthetic revision' > "$R/inbox/经办 清单.txt"
printf '%s\n' 'synthetic packing' > "$R/inbox/装箱单.txt"
printf '%s\n' '{"files":["经办 清单.txt","装箱单.txt"]}' > "$R/selection.json"
python3 -SB office_web.py capacity --data "$R/office"
python3 -SB office_web.py plan-import --data "$R/office" --actor alice \
  --approved-root "$R/inbox" --selection "$R/selection.json" --out "$R/plan.json" > "$R/estimate.json"
cat "$R/estimate.json"
python3 -m json.tool --no-ensure-ascii "$R/plan.json"
```

操作员先核对收件人、文件顺序、大小、内容摘要、目录来源和预算。把批准的 `pin` 独立保留。它校验规范化 JSON 的 SHA-256，持有值本身不构成身份认证或授权。下例在人工确认后读取上一步留存的值。真实流程需要可信的独立记录。

```sh
PIN=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pin"])' "$R/estimate.json")
python3 -SB office_web.py apply-import --data "$R/office" --actor alice \
  --approved-root "$R/inbox" --plan "$R/plan.json" --pin "$PIN" --nonce inbox-001
python3 -SB office_web.py import-status --data "$R/office" --actor alice \
  --pin "$PIN" --nonce inbox-001
```

- 每批一名已登记员工、一个已有私有目录、1 至 100 个显式文件。仅接收普通单链接文件。名称支持中文、空格及括号，长度不超过 160 个字符和 255 个 UTF-8 字节。拒绝路径、点开头、首尾空白、尾点、控制和方向格式字符、Windows 保留设备名与大小写或规范化后相撞的名称。不会递归枚举输入目录。
- 计划绑定账本和目录在当前文件系统中的设备号与 inode 摘要。换目录或换账本后，新导入需要重新预演。打包时会再次从文件描述符读取并核对全部内容。只承诺这批已核字节，不会跟踪源端之后发生的编辑。
- `estimate.duplicates` 的每对数字都是从零开始的文件序号。预演按逻辑字节、账本内小文件及独立大对象分别估算。预算空缺或空间变化需要处理。预演没有预留容量，文件系统空闲量也无法保证足够的数据库日志空间。
- 接收在一个事务内登记同批所有私件和一个回执。回件不确定时先用原收件人、`nonce` 和 `pin` 查询。`committed` 可凭原命令取回相同项目号。`no_receipt` 表示这份账本上没有该回执，先核实账本、备份和实际执行状态。不能靠换号猜测重试。
- 到期时间为导入后 24 小时。未确定收件人会及时处理时，应延后导入，特别是周末前。清理或过期后重取旧回执不会复活资料。`import-status` 中的 `private` 为 `active`、`expired` 或 `absent`。操作员离线查询时，另按收件人的当前权限列出 `visible_drafts`、`visible_publications` 和 `visible_matches`。匹配只记录员工已确认过的对应版本。旧版可见时用 `current=false` 标出。
- 同名、同内容都不能证明某一件已经发布。只认该私件实际产生的草稿及直接引用该草稿的发布记录。没有可见证据可能是未提交，也可能是已失权。查询不代替逐字节验收或恢复演练。

## 员工接手

重新启动原后端后，通过本人会话查看 `briefing` 和 `space.list`。详见[批量草稿 API](../alpha/api.md#employee-file-handover)。有可用代收件时，`intake` 只给当前本人件数、上次标记后新增件数及最早到期时间。标记已读不等于批准。到期后该件自动退出摘要。没有额外消息、独立机器人或后台扫描。

明确指定文件与公司文档的对应关系。确认前允许取消或减少选择。服务不会根据相似文件名猜测应覆盖哪份合同。每件只配一个目标，每个目标在同批中只出现一次。目标已换版、权限已改变或来源已失效时，整批停止。人可以在重新核对后调整，原草稿和已有正式版本均保留。

只有字节相同的对应正式版可以跳过。重新保存过的表格即使看起来相同，也可能新建草稿。业务字段是否继续有效由[按用途核对](record-review.md)另行决定。

## 容量与故障边界

默认对象库为 16,777,216,000 字节，即 15.625 GiB。使用[本机容量命令](../alpha/operations.md#object-capacity)可以显式调整。每人工作区仍按逻辑大小限制 500 MiB，每件上限 250 MiB。小于等于 2 MiB 的私件放在账本中，提交草稿后也进入对象库。大文件按内容去重，正式版本、草稿和私件各自保留权限及生命周期。多个文件共享正文不会省掉个人额度。

每个写者首次需要用量时盘点，之后随对象安装和移除更新。崩溃后重新盘点包含未引用的残件。操作员查询容量会强制刷新。对象目录由服务独占，不支持并行手工编辑。要给接收暂存区、数据库及其日志、历史版本、独立备份和恢复各留空间。工作区已过期的内容在清理前仍占额度。`gc` 先清过期工作区，再按原宽限期处理孤立对象。不会清掉草稿引用和历史版本。

## 可复验结果

在新的独立测试目录执行，`R` 和临时环境变量沿上例。大文件专项另需约 1.5 GiB 可用临时盘，建议至少预留 2 GiB。

```sh
python3 -SB -m unittest test_prytaneia_intake test_prytaneia_drafts
python3 -SB qa_intake.py --out "$R/ten.json"
cmp "$R/ten.json" docs/prytaneia/intake-samples.json
python3 -SB qa_intake_limits.py --out "$R/boundary.json"
```

[十岗位演练](../../qa_intake.py)从同一账本的离线代收、重开和个人简报开始。十个本机 HTTP 客户端同时确认各自的一批映射，再以同一命令号各取一次回执。[逐件结果](intake-samples.json)含 40 个合成输入。20 件实际由另一账号复核发布，10 件已确认同版，10 件备忘未进入任何团队版本。中途另有一次销售清单换版，旧确认没有写入任何草稿。40 件过期清理后，独立恢复库重查相同去向。这里没有使用真实员工资料或测量节省的工时。

[大文件专项](../../qa_intake_limits.py)实写两份内容相同、各 262,144,000 字节的文件。个人使用量为 524,288,000 字节，对象库增加 262,144,000 字节。只发布第一份，恢复后读回完整正文、摘要一致。单件和个人额度各超出 1 字节的反例分别返回 413 和 429。另见[本机传输与局域网边界](transfers-and-coordination.md)。
