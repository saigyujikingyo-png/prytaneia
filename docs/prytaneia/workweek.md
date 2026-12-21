# 接手一份缺料订单，第二天谁来核对？

周二下班前，质检把一份订单的跟进工作交给计划岗位。订单要求 42 kg，最后一次库存预检只有 9 kg。销售要知道还有风险。接手人需要知道下一步查什么。两人都不应得到原经办人的私人文件、外部登录凭据或历史查询权限。

[五日演练](../../qa_workweek.py)用一个合成组织、十个独立身份、同一个 Office Git 账本和两个本机 HTTPS 服务来验证这次交接。每天重开后端，时钟按逻辑工作日推进。表中的动作直接取自四个人各自的 `workday.get` 回件。

| 时点 | 原经办人 qa | 接手人 planner | 编辑 editor 和负责人 lead |
| --- | --- | --- | --- |
| 第 1、2 天，预检仅有 9 kg | 协调缺料 | 无此待办 | 协调缺料 |
| 第 2 天交接提交后 | 无此待办 | 核对库存 | 等待依据 |
| 第 3 天，接手人重新取证仍为 9 kg | 无此待办 | 协调缺料 | 协调缺料 |
| 第 4、5 天，新预检为 42 kg | 无此待办 | 作决定 | 等待依据 |

**库存够了也不能自动放行。** 当天得到的只读预检没有正式放行凭据。每次重新开工后，前一天的个人预检都不能直接沿用。系统没有替人承诺、发信或更新正式版本。

同时，文员一直在跟进订单需要多少材料。交接和修改包装备注均没有改变这个已确认数量，任务在前四天保持修订 2。第 5 天撤掉字段后，任务回到等待。重新确认同一个值后，修订变为 4。这样可以同时保护员工的注意力和证据的连续性。

## 如何办理交接

由负责本机账本的操作员在私有目录办。组织接口只向员工展示本人的视图。安装时已有的账号可以逐个纳入管理。先停原写入进程，备份账本和对象，在隔离副本上完成[版本 13 升级](../alpha/operations.md#staff-and-source-bindings-in-schema-13)。运行中的可信宿主也可以在原 Office 实例调用相同的方法。禁止开第二个写入进程。

以下内含合成账号。示例要求已有 `works` 项目、`quality` 岗位组、组织归属和相关文档权限，见 [initialize](../../qa_workweek.py)。不能直接拿去更新已有员工。

```json
[
  {"person":"qa","active":true,"projects":["works"],"teams":[],"retain":[],"sources":[]},
  {"person":"planner","active":true,"projects":["works"],"teams":["quality"],"retain":[],
   "sources":[{"team":"quality","provider":"wedrive","subject":"member2"},
              {"team":"quality","provider":"inventory","subject":"member2"}]}
]
```

一行给出一名员工变更后的**全部**归属。未列出的员工保持原归属。`retain` 中每个文档保留该人的全部既有直授权限及原期限，不能借此授予新权限。其他直授一律收回，仍可通过独立有效的组权限访问。停用必须明确写 `active=false` 且四个列表全空。员工 ID 不得转给另一个人，历史记录和个人工作区仍归原身份。

```sh
# D 是已有服务数据目录，R 是同一操作员的独立私有目录
umask 077
python3 -SB office_web.py staff-current --data "$D" --actor qa > "$R/qa.json"
python3 -SB office_web.py staff-current --data "$D" --actor planner > "$R/planner.json"
# 查完原归属后准备 change.json。移除只读字段 revision
python3 -SB office_web.py staff-plan --data "$D" --file "$R/change.json" > "$R/plan.json"
# 核对影响后，将本次已批准的 pin 和唯一 nonce 传给提交命令
python3 -SB office_web.py staff-apply --data "$D" --file "$R/change.json" \
  --pin "$PIN" --nonce "$NONCE" > "$R/receipt.json"
```

- 预览列出实际增减的文档权限、保留的例外、到期时间、受影响的登录、来源、申请及待发件。`unmanaged_after` 提醒哪些文档会失去最后一名能管理授权的人。通常应同时安排有权接手的同事。紧急停用仍可进行，回执保留风险。该提示只检查 `grant` 权限，具体授权还须具备对应操作权限。
- 核对后如原登录被换掉，即使会话总数一样也要重新预览。提交使用原账本的单一事务。丢失回执时用**同一份变更、同一 pin、同一 nonce**恢复原回执。旧回执仅说明原动作已经提交。查看当前岗位请重新读取 `staff-current`。
- 调整过的员工须重新登录。本人提出的未决访问申请关闭，待审和已批准未提交的外发提案记为 `not_submitted`。在途件和结果未知的件保留原状态，须查原收据。没有自动转发、补发或撤回已交付字节。
- 交接不会转交旧微盘授权、原件、库存细节或凭据。操作员预览及原始配置含第三方账号等私有资料，须按账本等同保护。不得交给模型或放进通用日志。

## 谁能连接外部系统

[只读连接器](../../office_connectors.py)供同一受信宿主显式调用。服务默认不联网，员工 HTTP、模型和上传内容均无指定网址、选择账号或签发凭据的入口。员工可在 `org.mine` 看到本人已登记的岗位和连接类型。登记不能代替外部服务的实时授权。

| 所需条件 | 由谁提供 |
| --- | --- |
| 当前登录、员工修订、项目、岗位、业务主体、外部账号和文档权限 | 原 Office 写入者。每个主体内，同一服务的账号只能映射到一人，大小写视为相同。一个人的同一主体和服务限绑一个岗位 |
| 目录授权、独立原件清单、已确认字段、个人库存核查范围 | 原[微盘和库存流程](office-pipelines.md)。独立清单须有原件 ID、版本线索、大小和 SHA-256 |
| 当前读取凭据 | 来源授权方实现 `issue(read)`。核实 `Read` 中的本人、岗位版本、服务账号、主体、单据、用途、目标服务、操作和参数。通过后返回 `Lease(read.fingerprint, credential, expires, live)` |
| 当前库存修订 | 来源方实现 `witness(read, response_sha256)`。独立核验本次返回字节与真实业务修订，返回 `Evidence(read.fingerprint, response_sha256, revision, valid_until)`。编造本地计数或回填响应摘要均不能证明修订 |

`live()` 是快速的本地授权检查，只有明确返回 `True` 才可继续。凭据截止时间不得晚于本次委托，库存证明不得晚于凭据。撤权时还须让宿主调用原 `drive.withdraw` 或 `erp.revoke` 等失效入口。传输中会检查授权，但来源端与本地账本没有分布式事务。无法确认撤权消息完整时应暂停该范围并重新核验。

```python
# 仅展示受信宿主的调用边界。参数由原账本与独立授权方提供。
from office_connectors import Inventory, WeDrive

drive = WeDrive(issue, downloads=approved_https_origins)
state = drive.resume(app, token, scan, limit=1)
# 清点完成，核准原件并得到独立的读取任务后
state = drive.resume(app, token, job, reviewer=sandbox, limit=64)
# 收件已完成，经办人核实正式字段并获准进行一次库存预检后
preview = Inventory(issue, witness, api=erp_https_origin)
fact = preview.check(app, token, scope, job, item)
```

这是三个独立步骤。只有前置条件齐全才能使用相应调用。`job` 是选定原件的读取任务，`item` 是获准核对的库存目录项。详见[从授权到预检的可执行例子](../../qa_workweek.py)和[测试服务](../../qa_provider.py)。合成服务中的签发函数不得用于企业。

### 微盘

仅处理指定目录的 `wedrive/file_list` 和按文件 ID 获取的 `wedrive/file_download`，参数形状参考[目录请求示例](https://s.apifox.cn/apidoc/docs-site/406014/api-10061425)和[下载示例](https://s.apifox.cn/apidoc/docs-site/406014/api-10061427)。这些是接口镜像，租户实测仍缺。当前要求带受权的 `userid`，适配结果取决于租户权限和接口版本。

[HTTPS 实现](../../office_https.py)显式使用 [Python HTTPSConnection](https://docs.python.org/3/library/http.client.html#http.client.HTTPSConnection)，验证证书和主机名。只允许操作员列出的精确 HTTPS 来源。微盘令牌留在接口请求，下载 Cookie 只给另行批准的下载来源。授权方需审查来源的 DNS、出口和日志策略，尤其要屏蔽带令牌的请求路径。拒绝重定向、压缩、范围响应和含混长度。JSON 最多 1 MiB。套接字超时与读取循环中的时限不能保证操作系统级总时限。

每次推进最多处理约定的步骤数。每个文件至多 250 MiB，每块 4 MiB。若下载中断，下次经批准重开连接，从零核对已提交前缀，随后继续。前缀不符时停止。原件全量摘要一致才能进入私有工作区。工作进度从断点恢复，网络流量仍含重复前缀。新一轮下载需要新凭据，系统不保存 URL、Cookie 和外部令牌。

### 库存

只向固定服务发送 `POST /api/inventory/availability/preview`。参数限 `company_code`、`sku_code`、`warehouse_code`、`required_quantity`、`unit`。使用独立的限权凭据。验证失败会结束该次授权，必须重新获准才能再查。没有订货、锁库或发信接口。

目前尚未获准在真实服务上验证最小权限委托、独立修订及撤权时效。若服务只接受通用管理凭据或没有独立修订证明，就保持关闭。参见 [ERP 接入约定](erp-contract.md)。

## 怎样复验

Linux、Python 3.10 或以上、支持 `req -addext` 的 OpenSSL 命令行。建议临时目录可用空间至少 2 GiB。验收只使用本机回环和临时测试证书。在源码根执行。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
python3 -SB -Werror -m unittest -v test_prytaneia_staff test_prytaneia_connectors
python3 -ISB qa_workweek.py --out "$R/week.json"
python3 -ISB qa_workweek_recovery.py --out "$R/recovery.json"
python3 -ISB - "$R" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
sample = json.loads(pathlib.Path("docs/prytaneia/workweek-samples.json").read_text())
assert json.loads((root / "week.json").read_text()) == sample["week"]
recovery = json.loads((root / "recovery.json").read_text())
for data in (recovery, sample["recovery"]):
    for key in ("process_peak_kib", "elapsed_ms"):
        del data["https_boundary"][key]
assert recovery == sample["recovery"]
PY
```

[验收记录](workweek-samples.json)包含五日四次交班、两名员工的调岗、故障与恢复结果、源码摘要。448 次后端 HTTP 检查中含 135 次其他员工尝试取私件、40 次隔夜登录过期、调岗时两次旧登录和六次重查旧资料，均按预期被拒。另有 21 次合成 HTTPS 请求。两个接口的请求数与员工人数分开统计。

[恢复演练](../../qa_workweek_recovery.py)在第一个员工更新后、事务提交前、提交后分别强制退出。前两次回滚，末次找回已提交回执，三次恢复分别只留下一个变更事件。大件演练在收到 36 MiB 后掉线，再读取完整的 250 MiB，共接收 286 MiB 文件正文。63 个本地块验证通过。合成文件仍需人工复核。耗时和进程峰值包含测试服务及本机运行开销，不能推算企业网络吞吐。

[从版本 12 升级](../alpha/operations.md#staff-and-source-bindings-in-schema-13)还覆盖了两个只收到 4 MiB 的文件。旧程序写入断点，升级失败回滚后断点仍在。升级成功后必须重新核权才能查看。一个任务用本机读取器补齐最后 113 字节并核对完整摘要。随后停用账号，已收的私件和另一未完成任务均失效。这项演练用可按偏移读取的本地源，HTTPS 下载仍要复核完整前缀。

生产租户、真实员工文件、身份服务、现场撤权延迟、硬断电、目标主机与模型均为 `NOT_RUN`。这些流程不依赖 Gemma 生成内容，没有实发消息、预留库存或修改外部系统。
