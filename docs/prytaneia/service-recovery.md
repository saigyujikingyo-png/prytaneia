# 断网后怎样把团队带回同一个工作现场

质检拿到一张要货 42 kg 的订单，库存查询只显示 9 kg。谁应该看到冲突，谁还可以引用这个数？如果下班后撤销了授权，第二天早上还能沿用昨天的判断吗？

这条流程用原 [Office Git 账本](record-review.md)、员工岗位和个人工作区回答这两个问题。身份服务、微盘、库存接口、库存核验服务分别在四个进程中运行。每个进程使用单独生成的 TLS 证书，所有请求都在本机回环，全部数据来自合成测试。

| 本次十人演练 | 质检 | 销售及负责人 | 计划和其余六人 |
| --- | --- | --- | --- |
| 订单已确认，库存和独立回证都确认 9 kg | 协调冲突 | 协调冲突 | 无此冲突提醒 |
| 库存读取授权被撤回，订单仍可读 | 重新核库存 | 等待依据 | 无此冲突提醒 |
| 后来单独撤回订单来源 | 该次取件和工作区原件失效 | 不能用这份旧依据放行 | 没有获得新权限 |

前两行按十个人各自的 `workday.get` 核对。第三行查来源、工作区记录与失效后的授权状态。库存依据被撤回后，Hestia 仍保留订单并指出谁需再核实。团队不会收到库存已经充足的错误暗示。

[原始数据、程序摘要与迁移结果](service-samples.json) · [十人流程](../../qa_service_recovery.py) · [大文件](../../qa_service_transfer.py) · [四个上游进程](../../qa_service_sources.py)

## 启动与恢复

**默认不联网。** 在隔离测试库完成[员工登记](workweek.md)和[企业登录配置](enterprise-workspace.md#操作员配置)后，向私有身份配置增加一个字段 `"revocation_stream": "office.team-1"`。仅在来源方支持下述有序协议且已有备份时启用。现有本地通知通道可以同用。未配置该字段的旧库保留原来的工作方式。

首次核实一整页后，即使这一页没有撤权，账本也会固定这条来源。重新启动时必须使用同一签发方、受众、后端客户端、员工应用和流名。密钥不进入来源标识。换密钥时要给受影响的员工签发新的登录标识。单纯切回本地登录、网关或改一个流名均不能重新开放该账本。没有自动换源或跳过历史的开关。

### 先处理积压

停掉旧服务，核验备份和版本，使用一份已有账本的隔离副本。以下命令只启动本地单一写入者，不开放员工 HTTP 服务，不启动模型。它会向配置的服务读取并提交真实撤销动作，因此示例只应指向已批准的合成环境。不要同时运行两份写入进程。

```sh
python3 -SB office_web.py sync-withdrawals --data "$STORE" --enterprise "$PRIVATE_CONFIG"
```

| 退出码 | 操作员能确定的事实 | 后续 |
| --- | --- | --- |
| 0 | 输出的 `complete` 为真，已收到一次当前末尾确认 | 可启动同一配置的服务，启动还会再检查 |
| 3 | 已处理一批，输出 `position` 和本次已知的 `goal`，`complete` 为假 | 沿用当前库和原配置，再执行一批。即使两个数字相同，也须取得最新末尾确认 |
| 2 | 参数、来源或撤权检查失败 | 保持关闭，检查实际来源和配置。早先成功的页仍可在下一次使用 |
| 其他非零或没有可靠退出结果 | 未确认完成 | 查原账和服务状态，先排除写入故障。不能凭进程退出推测最后一次提交的结果 |

```sh
python3 -SB office_web.py serve --data "$STORE" --port 8788 --model off --enterprise "$PRIVATE_CONFIG"
```

常规启动可直接用第二条命令。服务检查完当前撤权之前不会发出就绪消息。一次最多读 64 页，每页最多 16 项。一次刷新从请求开始计 10 秒的有效窗口，超窗即不能据此放行。这个时限不保证 DNS、网络等待或操作系统调度在 10 秒内结束。

### 取件与库存

命令行启动身份和撤权检查。提供员工取件还需由受信宿主在同一个 `Office` 上安装 [ReadPort](../../office_read_port.py)。员工端不能指定来源网址、库存问题、发给谁或读取预算。

库存核验方使用自己的配置。两个配置都只供服务用户读取，例如普通文件模式 `0600`，单一硬链接，放在代码、账本、备份和工作区外。密钥占位符故意不可用。

```json
{
  "issuer": "https://stock-check.example.invalid",
  "client_id": "office-inventory-check",
  "client_secret": "REPLACE_SEPARATELY",
  "resource": "https://inventory.example.invalid"
}
```

`resource` 必须和库存 API 源完全相同。两套客户端标识和密钥都必须不同。核验方、身份方、库存接口、微盘接口和所有下载源的主机名与端口组合两两不同。实际隔离还要核对谁能改两份记录、DNS 和服务的控制权。改用两个域名并不能证明管理权独立。

以下为受信宿主装配示意。`app` 是已打开的单一账本。私有参数、下载白名单和 CA 由部署侧提供。隶属身份配置的 `ca_file` 只用于身份源，核验配置也可单独指定 `ca_file`。其余取件流程沿用[按人审批与选件](enterprise-workspace.md#受信宿主接入)。

```python
from office_documents import Sandbox
from office_identity import Issuer, Workspaces
from office_read_port import InventoryVerifier, ReadPort
from office_web import Server, serve_api

issuer = Issuer.load(identity_config)
if not issuer.revocation_stream:
    raise ValueError("A withdrawal stream is required")
sessions = Workspaces(app, issuer)
reads = ReadPort(
    sessions,
    downloads=approved_origins,
    inventory_api=erp_origin,
    ca_file=business_ca_file,
    reviewer=Sandbox(),
    verifier=InventoryVerifier.load(proof_config),
)
server = Server(port, app, workspaces=sessions)
serve_api(server)
```

主线程调用 `serve_api`，私有业务逻辑按原约定在员工登录后通过 `sessions.for_host` 和 `reads.offer` 批准具体操作。[可运行的合成装配](../../qa_service_recovery.py)在自己的监听器外使用同一个 `sessions.sync.watch()`，只启动一次轮询。仅装微盘时可以省略核验方，启用撤权流后缺核验方的库存预检申请会被拒绝。不会改向原来的同一授权方请求确认。

## 服务对接协议

身份和访问令牌仍按[原有的令牌检查和交换](enterprise-workspace.md#身份服务协议)执行，沿用 [RFC 7662](https://www.rfc-editor.org/rfc/rfc7662.html#section-2) 和 [RFC 8693](https://www.rfc-editor.org/rfc/rfc8693.html#section-2) 的模式。下列两个固定端点是 Prytaneia 的自定义协议。拉取方式参考 [RFC 8936](https://datatracker.ietf.org/doc/html/rfc8936)，本接口没有采用 SET 的报文格式。真实服务需实现对接。

两个端点均使用 HTTPS、`POST`、各自的 Basic 客户端认证和 `application/x-www-form-urlencoded` 请求体。成功响应是 HTTP 200、单一 JSON 对象、UTF-8、上限 16 KiB，拒绝重键、跳转、压缩和含混的消息边界。以下 `H(x)` 表示 [encode(x)](../../central.py) 编码为 UTF-8 后的 SHA-256 小写十六进制。JSON 键排序、紧凑分隔、非 ASCII 字符直接编码。原始 HTTP 正文摘要则直接取字节，不能先重新格式化。

### 有序撤权

[读取器](../../office_withdrawals.py)向身份源 `/prytaneia/withdrawals` 发送两个表单字段 `stream` 和 `checkpoint`，后者为规范 JSON 字符串。每次请求使用新的挑战值。来源端须保留已公告历史，允许从已提交位置重读并查到此前公告过的边界。

| checkpoint 字段 | 精确含义 |
| --- | --- |
| `binding` | `H(["prytaneia.revocations.v1", issuer, audience, client_id, application, stream])` |
| `after` 和 `previous` | 最后已提交序号和对应链摘要。初始为 0 和 `binding` |
| `until` | 0 表示查当前末尾。大于 0 时要求完成以前公告的那个快照 |
| `limit` 和 `challenge` | 固定 16 和新的 UUID4 十六进制字符串 |

响应对象精确回显这六个字段，另含 `head`、`head_sha256`、`entries`、`page_sha256`。序号为非负 63 位整数，布尔值无效。`head` 不得后退。续读固定快照时，两个头字段均须与已记下的值相同。要求 `entries` 长度正好为 `min(16, head - after)`。每项只有 `sequence` 和 `notice`，从 `after+1` 连续排列。通知仅能包含下列一种操作。

| 通知 | 本地效果 |
| --- | --- |
| `{"jti":"example-session"}` | 撤销这次登录及其绑定来源。可早于登录到达，重复撤销不会重复执行 |
| `{"drive_feed":"example-feed"}` | 退役指定的文件来源、未完成进度和关联个人取件 |
| `{"inventory_scope":"example-scope"}` | 丢弃这个进程内的库存授权与比较，不会撤掉同一订单的其它独立依据 |

每个 `jti` 限 1–255 个无空格可打印 ASCII 字符。两个来源句柄用 [ident](../../central.py) 的 1–80 位规则。在订阅模式下，原令牌交换的 `prytaneia_read` 额外带 `withdraw`，值为本次的来源撤销对象。身份源应将它同已核准的员工和用途关联。句柄只用于撤销，不能据此授予权限。

从 `previous` 起，每条计算 `H([前一摘要, sequence, notice])`。最后的摘要必须等于 `page_sha256`。空页沿用 `previous`，到达末尾还须等于 `head_sha256`。先核完整页，再把持久权限变更、已处理位置和公告末尾写入[同一 SQLite 事务](https://www.sqlite.org/lang_transaction.html)。释放写锁前移除相关的进程内授权。重复或迟来的通知不会恢复权限。中断后从已提交位置继续。已知积压必须处理完，再向当时的最新末尾核实一次。若开始查询最新末尾时一页就读完，本轮不再额外请求。

**查询与排队。** 每次身份检查为肯定后，须等一次在该检查之后启动的撤权查询。并发等待者可以共用符合时间条件的一次查询。身份检查本身仍逐请求进行。网络等待在写锁外。仍有活动会话时，后台按上次轮询时点约每 3 秒检查一次，覆盖长传输。没有活动会话时允许空闲。已知缺页或失去刷新依据时不得继续使用先前结论。达到 10 秒有效窗口时，即使网络仍未返回，也不能再凭旧记录提交或继续输出。Linux 使用包含系统休眠时间的 `CLOCK_BOOTTIME`。

**中断恢复。** 来源不可核实时，停止使用旧的进程内会话、领取机会和预检依据。重新核对成功后，员工通过 `workspace.open` 再次登录，受信宿主重新核实来源。仍受同一授权的微盘任务才可按原流程重绑。个人 ERP 工作区在同一进程内不重复使用已消费的登录，需要新的登录标识。已确认的终止记录始终生效。发生数据库提交结果不明时，须停止该实例并重开核账。已发出的字节无法收回，收到短包必须整件丢弃。

### 库存核验

对接方可以先运行[库存来源端的隔离验收](inventory-interop.md)。下方复验沿用本节原始业务样本，程序摘要取[当前源码清单](stock-handover-samples.json)。

1. 库存 API 只接单次预检，成功响应须有且仅有一个 `X-Prytaneia-Inventory-Revision` 头，值为无符号、无前导零的正十进制整数，最大值为 `2^63−1`。
2. [独立核验客户端](../../office_read_port.py)向核验方 `/prytaneia/inventory-proof` 发送 `session`、`attempt`、`request_sha256`、`challenge`、`resource` 和 `arguments_sha256` 六个字段。前三个沿用已签发的读取，挑战值每次新建，后两个标识库存 API 源和实际请求体摘要。**不传库存答案、期望修订、期望响应摘要或员工令牌。**
3. 核验方必须有权取得该次读取的独立记录，核对已兑换的单次授权。响应精确回显上述六项，再返回自己的 `response_sha256`、正整数 `revision` 和 Unix 秒 `valid_until`。本机测试配套的 `/fixture/claim` 仅用于子进程验收。核验方离线、原文不一致、版本不一致、授权到期或中途失权时都不能据此形成新结论。
4. 两方匹配后，再核员工与来源权限、原件版本、已确认的订单字段和有效期。核验有效期不能越过读取凭据期限。比较结果只支持人的决策，不锁库存，也不会生成采购单。

同一库存问题按服务源、企业、来源账号、团队、用途和实际参数区分。不同可见范围各自维护依据。对同一范围，[预检记录](../../office_availability.py)与最新引用在同一事务内变更。

- 相同版本、相同字节可以共用依据。第二份报价确认相同结果时，之前的报价仍可在其原有权限和有效期内引用。
- 低版本即使双方都确认也不能回退。更高版本使旧的比较失效。
- 两次分别获得双重确认的结果如版本相同、字节不同，记入争议。两份报价均不能再使用该版本，重启后也不能。必须核到更高版本。仅一个接口的孤立错误不构成已确认争议。
- 这里要求库存服务提供同版稳定的字节。随机字段、每次变化的时间戳甚至 JSON 空格变化都会影响结果。如上游不能满足，须先约定可重现的回件格式并独立验证。

## 验收、边界和复验

每个 Python 版本各执行一遍下表。相同合成数据的两遍用来检查兼容性，分母不相加。

| 验收项 | 实际结果 |
| --- | --- |
| 人员与只读授权 | 10 个员工登录。目录、单件取件各 1 次，库存预检 12 次。14 个短期授权各兑换一次。没有跨员工领取或自动重试 |
| 库存的双重核验 | 4 次通过、8 次停止。有 11 份核验方回件，其中一份在等待期间失权。核验方离线的那笔没有回件 |
| 8 次停止的原因 | 正文不符 1、版本不符 1、同版本不同值 2、离线 1、回件前撤权 1、版本回退 1、重启后再次引用争议版本 1 |
| 中断两侧 | 从位置 3 到公告末尾 21。提交前强制退出仍为 3，提交后强制退出为 19。离线启动没有就绪信号。完成 21 后再取到 22，五个已撤登录均拒绝 |
| 备份和大批撤权 | 从 22 恢复到新目录。首批到 1046，公告为 1047，断网停止。重连取完旧末尾后又取到 1048。三次命令退出码依次为 3、2、0，合计核对 66 个成功页 |
| 250 MiB 双向撤权 | 暂停在已收 36 MiB 处并撤权，未生成可用文件，进度引用清空。以新授权独立收发整份 262,144,000 字节并核摘要。另一次出站在首块后暂停并撤权，只收到 16,384 字节，后续取件 404 |
| 旧流程 | 复跑之前的员工工作区、五日交班和文件管线共九条。除计时、内存和调度相关的统计外，结果与当时样本一致。五日工作记录整份 SHA-256 相同 |

### 本机观测

十个客户端每轮同时读取待办，各 10 次。只统计正常 `workday.get` 的客户端耗时，按排序后第 50 和第 95 个观测值计算。两次文件中止都在指定位置暂停并等待普通后台轮询，无第二个员工请求，也没有通过本机通知通道催送。撤权用时从测试端提交变更前到本地确认来源已退役，包含排队。

| CPython | 身份检查 | 撤权查询 | 待办 p50 / p95 | 文件收件 / 出站观察到撤权 |
| --- | ---: | ---: | ---: | ---: |
| 3.12.3 | 100 | 28 | 31.292 / 38.075 ms | 2.392 / 2.743 s |
| 3.10.22 | 100 | 26 | 32.649 / 38.168 ms | 2.310 / 2.756 s |

早期实现按固定间隔唤醒。若下一次唤醒早于应检查时点，会多等一轮。曾观察到收件约 5.36 秒、出站约 4.63 秒。改成按上次查询时点安排。单次本机观测不可外推成企业撤权时限或性能承诺。

### 复验方法

需要 Linux、Python 3.10 以上、带 `req -addext` 的 OpenSSL 命令行和约 2 GiB 空闲临时空间。在本版本源码根运行。测试只生成临时证书、账号、公司和文件，无真实地址。每次用新目录，保留实际测得的时延。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp" CUDA_VISIBLE_DEVICES=""
python3 -SB -Werror -m unittest test_prytaneia_withdrawals test_prytaneia_inventory_proof
python3 -ISB -Werror qa_service_recovery.py --out "$R/team.json"
python3 -ISB -Werror qa_service_transfer.py --out "$R/file.json"
python3 -ISB - "$R" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
sample = json.loads(pathlib.Path("docs/prytaneia/service-samples.json").read_bytes())
current = json.loads(pathlib.Path("docs/prytaneia/stock-handover-samples.json").read_bytes())
for path, pin in current["source_sha256"].items():
    assert hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == pin, path
for name in ("team", "file"):
    row = json.loads((root / (name + ".json")).read_bytes())
    timing = row.pop("observations")
    assert row == sample[name], name
    if name == "team":
        ns = sorted(timing["office_ns"])
        assert len(ns) == timing["requests"] == 100
        assert (ns[49], ns[94]) == (timing["p50_ns"], timing["p95_ns"])
        print(name, "p95 ms", ns[94] / 1e6)
    else:
        print(name, "full control bytes", row["delivered_control_bytes"])
print("Verified", root)
PY
```

完整套件用 `python3 -SB -Werror -m unittest discover -v`。升级验证用 [qa_upgrade.py](../../qa_upgrade.py)。先取各版真实写入程序，只在临时目录中创建合成旧库。例如检验紧邻的第 13 版时，在有完整 Git 历史的仓库中沿用上面的临时目录。

```sh
mkdir "$R/v13"
git archive --format=tar 91674d868b9d098a5312d8597307e25fc17b7652 -- '*.py' > "$R/writer.tar"
tar -xf "$R/writer.tar" -C "$R/v13"
python3 -ISB -Werror qa_upgrade.py --previous "$R/v13" --from-version 13 --out "$R/v13.json"
```

### 上线前仍需验证

- [升级与恢复](../alpha/operations.md#service-recovery-in-schema-14)保留现有单写和恢复封锁。必须从备份目录外取得最新可信的完整备份摘要。撤权流不能补回其它业务写入。旧版程序不会识别第 14 版。
- 序号和摘要可查缺页、旧回件和链路差异。身份服务仍是信任根，无法证明它公布了所有应撤销的权限。库存核验方必须有独立材料。测试的两方分别取值，仍使用同一合成报文构造函数。
- 跨进程没有原子撤回。最后一次检查后、实际传输前仍有窗口。来源端也需在兑换和实际读取时检查授权、限制重复使用。不要把响应摘要当成保密措施。
- 账本启动会重查历史库存回执与最新引用。长期数据量下的启动时间、夜间积压、代理和 DNS 故障、真实断电及备份保管尚未实测。没有未知结果的自动重发。
- 真实企业身份、员工和文件、企业微信微盘、现网 ERP、独立外部核验源、生产撤权时效、外发与库存写入均为 `NOT_RUN`。本轮没有调用 Gemma、双卡主机或任何训练环境。
