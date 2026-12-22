# 从微盘里的订单到 Hestia 的缺料提醒

销售准备给客户答复，质量岗位核对订单。合成单号 `001257` 的 D2 要求 42 kg，指定仓库只返回 9 kg。受托员工核过原件，独立确认正式版本上的数量后，Hestia 向三个相关岗位显示需要协调。另两人可以跟进冲突，无权借此打开该员工的原件、解析报告或库存明细。原件被移除后，依据随之失效，旧提醒从当前交班中消失。**消失不代表库存补齐。** 再做判断要有新的有效依据。

[十人验收程序](../../qa_office_pipelines.py)分别用 CSV 和 XLSX 走完整条路径。每次运行有 61 次本机 HTTP 检查、27 次越权取件被拒、一次合成库存预检、零次放行。正式单据版本不变。这里的岗位和数据全是合成的。全程不需要模型、真实账号、外部通知或 ERP 写权限。

[下一次演练](workweek.md)让两名员工跨日交接同一份工作，使用受托账号和本机 HTTPS 连接器。以下单日演练保留独立的本机读取方式及原验收记录。

## 四个环节共用一个账本

| 环节 | 可验证的结果 | 不确定时如何处理 |
| --- | --- | --- |
| [微盘](../../office_wedrive.py) | 指定目录本轮的分页记录、修订线索、变化和获准原件的独立摘要 | 等完整末页。缺页、消失、明确删除分别处理 |
| [文档](../../office_documents.py) | 文件字节摘要、页码、单元格坐标、原生类型和交叉阅读结果 | 有歧义时保留原件，交人核对，清空订单候选 |
| [库存](../../office_availability.py) | 与正式字段、同一原件和用途绑定的一次只读预检。允许通过既有交班机制提示冲突 | 缺修订或不可信的库存不能当作零。重新授权才可再查 |
| [接续](../../office_drive.py) | 已提交的页、分块、最终原件和报告可从 SQLite 与私有对象库恢复 | 重新核权后只续未完成的工作。任何外部写入的未知结果仍须单独对账 |

沿用 [Office Git 正式版本](record-merge.md)、[个人委托](erp-contract.md)和[交班](followup.md)。新表和对象引用由现有 Office 进程持有。独立工作区中的原件有时限和来源约束，不直接复制为普通草稿。员工端只能查自己的清点、进度、报告和申请取消。可信宿主决定可接入的身份、目录、原件和只读适配器。没有新增后台调度服务。

### 1. 清点、重扫和取件

宿主在本机完成账户对应与权限核查后，以 `Folder(employee, company, document, purpose, userid, space, folder, generation, mode)` 调用 `app.drive.authorize(token, folder, expires)`。本地许可至多八小时，受员工会话、正式版本和读权约束。外部 owner 须在操作时核实当前源权限，变动时调用 `withdraw(feed)`。登录凭据留在宿主，账本只保存登录摘要和必要的业务绑定。元数据、文件名、目录标识和报告仍是敏感内容。

- `directory` 只列一个获准目录，调用方用 `scan(actor, feed, nonce)["run"]` 启动。读取口只接 `Request`，核对其 `operation`、请求范围与分页参数后，用 `Reply(request.fingerprint, raw_bytes, exit_code)` 关联本笔返回。指纹防串件，来源真实性须由受信的连接器确认。按 [WeDrive 接口资料](https://grep.cpanauthors.org/source/QQ-weixin-work/lib/QQ/weixin/work/wedrive.pm?offset=880&q=JSON)的 `wedrive/file_list` 形状实现严格子集，每页最多 100 项、最多 256 页。要求文件的空间和父目录都对、下一页连续、文件号不重复、有明确末页。实际租户若返回不同分页语义须先复核。
- `recent` 仅读 [wecom-cli 1.3.6 微盘](https://github.com/WecomTeam/wecom-cli/blob/e65c6a09421a5c24d6d539f104c5ea08c229d44f/skills/wecomcli-disk/SKILL.md) 最近列表，用于发现。只留目标目录，不能当全量清单或据此发起取件。两种模式都没有自动递归、远程监听或跨页一致性承诺。
- 重扫逐项与先前登记的元数据对比。明确删除单列 `removed`，本次不见的条目单列 `not_seen`，再现记 `reappeared`。目录正在扫描时旧清单暂不可用。修订变化、消失及撤权都使相关旧件失效。目录 `sha` 和 `same_metadata` 不能替代独立 SHA-256。相同元数据下如果新核得的原件摘要变化，重选会退役旧件。
- 对普通文件用经独立核准的 `Original(remote, revision, size, sha256)` 实例调用 `select(actor, feed, scan, original, nonce)["run"]`，其中第二项是目录返回的 `edition`。允许 1 B 至 250 MiB。在线文档、目录、空文件及超限文件只列举。下载适配器 `Download(store, folder, original, root, name, receipt, exit_code=0)` 只打开操作员批准目录内的既定文件，核对完成状态、路径与长度。不能从返回文本自行决定打开的路径。分块恢复针对已交付本机的完整下载件，未假定供应商支持远端 Range。

### 2. 文件能证明什么

[父进程](../../office_documents.py)在解析前后验证原件字节，还会检查阅读结果中的坐标、类型和可见内容。能提交复核的订单候选仅限下面两行。单号、SKU、仓库、单位按标识符校验，单号保留前导零，交期使用完整日期。数量是正十进制，金额有小数位限制，币种限 CNY、USD、EUR、JPY。

```csv
单号,SKU,仓库,数量,单位,交期,金额,币种
001257,P-01,C2,42,kg,2030-01-02,420,CNY
```

- CSV 用标准库严格读取 UTF-8，允许 BOM。解析上限 128 KiB。文件接收上限和解析预算独立。
- XLSX 以原始 OOXML 为准。D2 与 G2 必须是数字，其他格需要文本。对照 [Docling](https://docling-project.github.io/docling/usage/supported_formats/) 网格、LibreOffice 打印和 Poppler 分页文字。要求 16 格逐一相符、单页呈现相符。文本数字、公式或缓存、合并或隐藏、外链、分页和数字格式歧义均交人复核。测试中旧缓存是 42，原公式算出 43。没有把缓存当库存需求。
- DOCX、PPTX、ODT、ODS、PDF 与 PNG/JPEG 只提供阅读线索。对缺少文本的 PDF 页面及图片使用本地 [PaddleOCR](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/OCR.html)。扫描文本即便识别到数量也不生成订单候选。超出预算、未知后缀、没有可靠布局时，员工可在有权范围查看原件，不能获得自动确认。报告最多 512 KiB。
- [文档子进程](../../office_document_worker.py)在 Linux Bubblewrap 隔离空间内运行，无网络和宿主用户目录，单件只读挂载，独立临时目录 512 MiB。限制进程地址空间、文件大小、CPU 时间、文件描述符，默认墙钟上限 120 秒。每个 Office 进程只接一个解析任务。隔离或工具不可用时停止，禁止自动退回宿主直接打开。生产环境还须单独验证恶意输入隔离、进程组总资源限制、更新和可删除性。本次没有做生产安全认证。

### 3. 有权查询的员工怎样触发协调

1. 通过 `drive.report` 取得 `candidate`。解析器没有发布权。员工核对原件后，另按现有 `field.set` 规则确认正式版本的 `stock.required`。任何未确认的数量、不同订单、SKU、单位、仓库或用途，均不能据此发起预检。
2. 从独立批准的业务目录构造 `Item(company, resource, order, sku, warehouse, unit)`，将 `item.catalog` 绑定到员工 ERP 工作区，使用现有委托接口新建一次性的 `inventory.available` 范围，指向登记的目标和槽位。本人须有读权与发布资格，不能在这次授权里夹带转交或发信。是否共享冲突由委托单独指定。
3. 可信宿主调用 `office_availability.check(app, token, scope, run, item, read)`。先重读原件并核全件摘要，释放数据库写锁后才调用只读口。只向预检传递 `company_code`、`sku_code`、`warehouse_code`、`required_quantity`、`unit`。宿主带回 `Snapshot(request.fingerprint, revision, valid_until, raw_bytes)`。必须有可核的业务修订与时限，不能用本地计数或时钟假造外部版本。
4. 按十进制复算分批数量、汇总和缺口，核验仓库、单位与预检状态。没有批次、单位争议和未确认流转均留待复核。回包缺失、串件或过期使本次授权失效。数据只供本人查看，允许分享时才向相关人员显示协调事项。每次再读检查原登录、版本、字段事件、文件状态、当前清单和时限。重扫后需要新预检。即使库存足够，`anchor` 仍为空，不能给履约、锁库或发货背书。

最初对照了五组合成实例。后续在隔离 AegisCore 应用中实测了[13 组库存变化及委托边界](inventory-interop.md)。获准员工能读取部分预检结果，工作区仍缺少专用委托和独立修订证明。仓库不含企业源码或账号。生产预检入口保持关闭。

### 4. 中断后从何处接手

[可运行范例](../../qa_office_pipelines.py)中的 `start` 和 `exercise` 包含从开库、重新绑定到预检及撤回的全部次序。下表是可信宿主每次继续工作的最小输入。

| 当前状态 | 可继续执行 | 提交内容 |
| --- | --- | --- |
| `page` | `drive.step(actor, scan, reader=list_page)` | 一页和下一游标在同一事务，末页完成后开放目录 |
| `read` | `drive.step(actor, run, reader=download)` | 4 MiB 或剩余尾块的字节、摘要、偏移与下一步 |
| `assemble` | `drive.step(actor, run)` | 按顺序校验各块和整件大小、摘要，建立限时个人原件并解除分块引用 |
| `inspect` | `drive.step(actor, run, reviewer=sandbox)` | 绑定原件的阅读报告 |
| `complete` | 读取目录或报告 | 不再执行 |
| `blocked`、`retired`、`cancelled` | 查原因并重新核权，确需再做时使用新申请 | 不复活旧任务 |

每次先在事务中认领步骤并记录尝试，再在锁外读输入，返回后重核本次身份、权限和步骤。单步最多三次尝试，验证错误可以立即停止。读到一半失权会停止接收，已经交付给用户的字节无法追回。短读与传输中断保留最近完整断点。业务端可用 `resume(..., limit=64)` 有界推进，遇到错误、缺少适配器或达到预算即停。250 MiB 需要 63 块，另有组装和检查，不能假定一次调用结束。没有自动重发器。

进程重开后需要外部 owner 重新核权，再以相同登录、作用域、代次、有效期、正式版本和权限版本调用 `authorize`。用 `mine` 列举当前任务，`expected_original(token, run)` 只向可信宿主提供尚在 `read` 的清单，用以重新匹配各自的已验证文件，不存原下载路径。旧登录、不同权限代次或过期时不能用原进度绕过新授权。上述恢复只适用于确定的只读步骤。企业微信主动发送或其他外部动作丢失确认时，仍按[原收件规则](notification-receipts.md)处理。

## 复验和部署

[合成原始记录](pipeline-samples.json)包括分项计数、报告标志、程序摘要、复核用版本和单次耗时。用独立空目录，用户数据不得进入样例。按[账本升级和恢复](../alpha/operations.md#drive-intake-in-schema-12)先验证副本。普通启动不会自动登录企业服务或安装模型。

### 仅标准库

Linux 上在本次提交的源码根执行，建议预留至少 2 GiB 可用空间用于大件演练。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp" "$R/home"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp" CUDA_VISIBLE_DEVICES=""
python3 -SB -m unittest test_prytaneia_drive test_prytaneia_document_evidence test_prytaneia_availability
python3 -ISB qa_office_pipelines.py --out "$R/csv.json"
python3 -ISB qa_pipeline_recovery.py --out "$R/recovery.json"
```

### 可选 CPU 文档环境

测试机为 Ubuntu x86-64，系统 CPython 3.12.3。需要可用的非特权 Bubblewrap、util-linux 的 prlimit、LibreOffice Writer / Calc / Impress、Poppler 工具、Noto CJK 字体和 uv。以下命令延用上段的 `R`。只在准备依赖时联网，生产部署应使用审批过的镜像或离线轮包。两个版本清单锁定测试组合，不提供轮包供应链认证。OCR 取自 [PaddleOCR 模型清单](https://www.paddleocr.ai/main/en/version3.x/model_list.html)，准备程序先验两个归档和六个文件的摘要。仓库不含项目外的模型或二进制。

```sh
mkdir "$R/archives"
for p in doc ocr
do
  uv venv --python /usr/bin/python3 "$R/$p"
  uv pip sync --python "$R/$p/bin/python" "tools/office-$p-cpu.lock"
  uv pip check --python "$R/$p/bin/python"
done
base=https://paddle-model-ecology.bj.bcebos.com/paddlex/official_inference_model/paddle3.0.0
for p in det rec
do
  name="PP-OCRv5_mobile_$p"
  curl --fail --location --proto '=https' --proto-redir '=https' \
    "$base/${name}_infer.tar" --output "$R/archives/$name.tar"
done
python3 -ISB tools/prepare_office_ocr.py --archives "$R/archives" --out "$R/models"
(
  export HOME="$R/home" GSETTINGS_BACKEND=memory HF_HUB_OFFLINE=1
  python3 -ISB qa_pipeline_documents.py --doc "$R/doc" --ocr "$R/ocr" \
    --models "$R/models" --out "$R/documents.json"
  python3 -ISB qa_office_pipelines.py --doc "$R/doc" --out "$R/xlsx.json"
)
```

在受信宿主里使用 `Sandbox(doc=Path(...), ocr=Path(...), models=Path(...))`，由运维选择只读环境。不要让 API 请求传入目录或命令。文档样本生成程序会在私有目录中调用 LibreOffice 制作测试件，仅使用程序刚创建的文件。实际收件走隔离的解析器。

| 复验项目 | 该版在合成数据上的结果 |
| --- | --- |
| 基础库、旧库 | Python 3.10.22 与 3.12.3 各 777 项通过，八个旧版写程序从 v4–v11 分别升级到 v12，旧程序均拒开新库 |
| 10 人两种交接 | 两次分别在第 1 页后重启，第 2 页超时一次。每次页起点为 0、1、1，成功后 3 人收到冲突提示，撤件后 0 人仍见旧提示 |
| 19 个真实生成的文件 | 1 个 XLSX 候选，18 个只供复核。跨页报价的单号与日期分别回指第 1、2 页。PNG、JPEG、扫描 PDF 实跑 OCR，三者都保留人工判断 |
| 进程中断 | 页、块、合件、解析四步分别在认领后、提交前、提交后退出，另测解析私有副本写完时退出。13 个子进程均按计划退出 71，重开后均完成。演练不涵盖物理掉电或磁盘损坏 |
| 大件 | 262,144,000 B 分 63 块，36 MiB 断点重开，一次短读。最终摘要与合成源一致。运行进程 `VmHWM` 为 38,432 KiB，未计整机页缓存和其他进程 |
| 实网与现场 | 企业微信租户、真实 ERP、外发、生产并发、目标主机、模型与硬断电均为 `NOT_RUN` |

重建的 Office 压缩包可能带不同时间戳。校验每次新原件自己的摘要和语义结果，不要求重建件与历史 ZIP 摘要相同。单次解析、传输的耗时包含本机调度条件，不能推算网络性能或服务等级。
