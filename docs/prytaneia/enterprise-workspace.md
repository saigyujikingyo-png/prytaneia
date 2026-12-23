# 员工登录、授权取件与撤权

质检在自己的工作区读到一张 42 kg 的订单。库存预检返回 9 kg。质检、销售和负责人都需要协调，其他同事无需跟进。库存依据一旦撤回，原来的冲突提示也必须失效。销售只需知道目前缺少可用依据。

[十人演练](../../qa_enterprise.py)在同一个 Office Git 账本上检查这条路径。十个合成账号各自登录。身份服务、微盘接口、文件下载和库存预检分别使用四个本机 HTTPS 地址。推理关闭，所有决定来自现有岗位、授权和业务规则。

| 同一订单的变化 | 质检 | 销售和负责人 | 其他七人 |
| --- | --- | --- | --- |
| 有效的预检显示短缺 | 协调 | 协调 | 无此协调提示 |
| 单独撤销库存预检 | 重查库存，仍能读原订单 | 等待依据 | 无此协调提示 |
| 再撤销质检的登录 | 当前登录不能再取原件或预检 | 先前的协调提示不授予取件权 | 无权代取 |

这次演练没有锁库、承诺交期、发信或改正式版本。单独使用模型、客户端缓存或某个管理员的登录都不能满足这条业务链。旧版本和在途事务沿用原有[工作流程](workweek.md)。

本文记录原企业入口。若需要断网期间追收撤权或由独立服务核对库存，请接着读[第 14 版对接流程](service-recovery.md)。下文的同源库存回证仅适用于未启用撤权流的原模式。

## 接口和职责

**员工入口**使用原[后端 HTTP API](../alpha/api.md#enterprise-workspaces)。员工在受信客户端取得企业访问令牌，每次请求都带同一份 `Authorization: Bearer <access token>`。Prytaneia 不接收员工密码。优先使用企业已有的交互式登录流程。企业模式只接受为本服务签发、可在已配置身份源检查的访问令牌。

1. `workspace.open {}` 关联一个当前岗位。返回 `session`、`principal`、`staff_revision`、`expires`。会话编号可用于关联记录，单独拿它不能登录。
2. 使用 `org.mine` 和 `workday.get` 读取自己的岗位和待办。旧的个人草稿、正式版本和工作任务继续按原权限判断。
3. 有受信宿主安装读取端口时，`workspace.jobs {}` 只会列出当前登录获准领取的读取任务。员工通过 `workspace.read {"job":"…"}` 领取一件。若条目带 `stock_review`，须按[跨订单联查约定](stock-groups.md)同时提交这件任务的 `accept_stock`。员工不能指定目标地址、来源账号、文件编号、库存参数或他人身份。
4. 回执与原任务结果分开。目录和文件用 `drive.status` 检查进度。文件完成后查看 `drive.report`，按权读取 `space.get`。库存用 `erp.check` 读个人预检。看见协调提示不会取得原文件、其他人的预检或凭据。
5. `workspace.close {}` 结束当前登录。其他工位和其他登录仍按自己的授权工作。主动退出后要向原身份服务申请新的授权标识。相同的旧标识不能重开。

从员工登录到文件取回的过程有三道独立判断。

| 问题 | 核实方 | 失效时的行为 |
| --- | --- | --- |
| 谁在访问 | 企业身份源逐请求检查令牌，Office 匹配在职员工与岗位修订 | 不接受无效令牌。身份服务不可达时返回 503，不能沿用前一次成功 |
| 能否做这项工作 | Office 现有文档、项目、业务主体、岗位、账号和来源范围 | 旧授权、跨登录、过期、被取消或版本不符时停止 |
| 此次能否到外部系统读取 | 受信宿主批准具体任务。来源授权服务按本次请求签发短期凭据。库存另查独立修订 | 不接受通用管理凭据。来源拒绝、租期不足或回证不符时不给出有效结论 |

**默认安装不接企业。** `office_web.py serve --enterprise …` 仅启用员工身份入口。远端只读功能需要可信的同进程宿主显式安装 [ReadPort](../../office_read_port.py)。命令行不会自行安装它。`workspace.jobs` 和 `workspace.read` 在未安装时返回 404。受信宿主和服务使用同一个 `Office` 实例，不另起数据库写入进程。

## 操作员配置

先在隔离环境完成[岗位登记](workweek.md)和原有文档权限核对。员工编号不得回收。私有 JSON 文件须由服务的有效用户拥有，仅所有者可访问，使用普通文件且只有一个硬链接。放在账本、代码、模型输入和员工工作区以外。下例使用无效域名，秘密占位符故意不能启动。

```json
{
  "issuer": "https://identity.example.invalid",
  "audience": "urn:example:prytaneia",
  "client_id": "office-backend",
  "client_secret": "REPLACE_SEPARATELY",
  "application": "employee-client",
  "subjects": {"issuer-user-17": "employee-17"}
}
```

`issuer` 是固定的 HTTPS 源，限小写主机名，可附端口，不含路径。`client_id` 和 `client_secret` 属于后端客户端。分别允许 1–128 和 32–512 个字符，字符集为 `A-Z a-z 0-9 . _ ~ -`。`application` 是另一个已准入客户端的内部标识。`subjects` 为该签发方下的精确一对一映射，区分大小写，最多 2,048 人。可另设 `ca_file` 指向运维控制的私有 CA 文件。不要把密钥放入命令参数、仓库或日志。

```sh
python3 -SB office_web.py serve --data "$STORE" --port 8788 --model off --enterprise "$PRIVATE_CONFIG"
```

原本地登录、`--gateway-key` 和 `--enterprise` 三种入口互斥。监听器只绑定 `127.0.0.1`。本服务没有公网登录页面。网关和客户端须另行保护从工位到本机的传输，保持原有 Host 和来源检查，关闭请求头、URL 参数、Cookie 与正文的敏感日志。真实部署须验证 TLS、时钟、出口限制、DNS 和客户身份映射。

### 身份服务协议

员工身份采用 [RFC 7662 的令牌检查](https://www.rfc-editor.org/rfc/rfc7662.html#section-2.2)。以下是本产品的受限配置。固定路径、额外字段和有效期需要对端配合，不保证任意标准身份服务可以直接接上。

- 每个获准路由的有效员工请求先发 `POST /oauth2/introspect`。后端以 Basic 客户端认证，表单包含 `token` 和 `token_type_hint=access_token`。身份源回件须为 HTTP 200、单一 `application/json`、UTF-8、最多 16 KiB 的单个 JSON 对象。拒绝重复键、含混长度、跳转和压缩。
- `active=true`，`token_type=Bearer`，`iss` 精确等于配置源，`aud` 为目标受众字符串或仅含该值的数组，`client_id` 等于 `application`，`scope` 仅为 `prytaneia.workspace`。不接受带 `cnf` 的令牌，本入口未实现其持有证明。限定目标与用途遵循 [RFC 9700 第 2.3 节](https://www.rfc-editor.org/rfc/rfc9700.html#section-2.3)。
- `sub` 与 `jti` 各为 1–255 个无空格的可打印 ASCII 字符。`sub` 只在固定 `iss` 下查找，依据[主体标识的稳定性约定](https://openid.net/specs/openid-connect-core-1_0.html#ClaimStability)。姓名、邮箱与请求头不能代替主体标识。每个授权使用唯一 `jti`，不得复用。
- `iat`、`exp` 和可选 `nbf` 为整数 Unix 秒，最长八小时。`staff_revision` 为当前有效员工的正整数修订。没有有效岗位的账号无法进入。签发方必须从受信登记取得修订，不能从员工转交的数字推定权限。
- `active=false` 对已登记登录产生持久撤权。相同令牌的在途旧肯定答复不能使它恢复。其他格式错误、网络故障或认证失败均停止本次访问。仅观察到服务故障不能推定已撤权。无正向身份缓存。

[登录实现](../../office_identity.py)复用 schema 13 的 `auth`、`receipts` 和变更记录，不新增员工目录或另一套任务库。登录材料只以摘要参与持久绑定。企业会话的内部凭据不被本地或旧网关入口接受。重启须重新 `workspace.open`，经有效授权才可找回原登录。更改客户端密钥、用户、岗位或令牌时请签发新 `jti`。不能把轮换密钥当作历史授权已由来源方撤销的证明。

## 受信宿主接入

企业管理员控制来源范围。连接器只接受宿主按当前会话给出的有限任务。授权服务需要从自己的记录验证委托、用途、受众、操作和参数。若只能给出全局应用凭据、没有实时撤权来源，或无法独立确认库存修订，保持连接器关闭。

[合成示例的工作区装配](../../qa_enterprise.py)和[大文件恢复](../../qa_enterprise_transfer.py)展示了在同一个进程里使用真实入口的方法。以下是逐次调用的位置。`app` 是唯一写入者，`issuer` 使用 `Issuer.load` 加载。`session_ref` 来自已核对的登录回执。`folder`、`original` 和 `item` 由受信宿主按[原取件约定](office-pipelines.md)分别核对。实际接入必须先完成对应步骤，不能盲目顺序执行。

```python
from office_documents import Sandbox
from office_identity import Workspaces
from office_read_port import ReadPort
from office_web import Server

sessions = Workspaces(app, issuer)
reads = ReadPort(sessions, downloads=approved_origins, inventory_api=erp_origin,
                 ca_file=approved_ca_file, reviewer=Sandbox())
server = Server(port, app, workspaces=sessions)

# 员工登录后，在受信宿主中为其绑定已核对的来源范围
login = sessions.for_host(session_ref)
feed = app.drive.authorize(login.token, folder, expires)
scan = app.drive.scan(login.person, feed, scan_nonce)["run"]
directory_job = reads.offer(login.ref, scan)

# 目录已读完，宿主独立核对原件清单后
run = app.drive.select(login.person, feed, scan, original, select_nonce)["run"]
file_job = reads.offer(login.ref, run)

# 文件审阅完毕，员工已确认正式字段，宿主已授权一次对应的库存预检后
stock_job = reads.offer(login.ref, run, scope=personal_scope, item=item)
```

由同一可信进程在主线程运行 `office_web.serve_api(server, revocations=channel)`，受信业务回调逐项执行上面的批准步骤。员工通过 HTTP 触发已批准的任务。不要把 `for_host`、签发、授权、`offer` 或原始读取参数开放成通用 HTTP 工具。

- 已批准任务仅在本进程有效，使用一次。绑定会话、运行编号、原处理修订、有效期、可选的个人库存范围和目录项。目录默认最多 64 页。文件默认按尚需的数据块、合并和审阅计算。显式 `steps` 可限制一次读取的工作量，范围 1–256。库存固定一步。读取阶段发生变化后，旧任务无法推进新的一页。
- 一个文件至多 250 MiB，每块 4 MiB。员工领取成功只说明本次任务已有回执。状态仍为 `read`、`assemble` 或 `inspect` 时要核对进度并新批任务。完整性核验通过后仍可能需要人工审阅。审批、发布和库存预检相互独立。
- 重启先重新打开工作区，原待领任务消失。只有原登录、原授权代次、到期时间、文档版本、权限和原件清单仍匹配时，宿主才能重新绑定同一个来源并继续。文件传输从头下载，已提交前缀会逐块重验。中断不自动重试。预检不跨进程恢复。
- 多次请求共享现有 `Office` 写锁。网络等待在事务外。临近提交时再查本地授权和租期。一个文件流只用本次取得的下载授权。过期后不能用旧授权接收余下的数据。

### 受限签发与独立回证

`POST /oauth2/token` 使用同一身份源和客户端认证，按 [RFC 8693 的令牌交换](https://www.rfc-editor.org/rfc/rfc8693.html#section-2)发送表单。令牌类型使用 `urn:ietf:params:oauth:token-type:access_token`。`grant_type` 为 `urn:ietf:params:oauth:grant-type:token-exchange`。提供 `subject_token`、`subject_token_type`、`requested_token_type`、`resource`、`scope`，以及自定义的 `prytaneia_read` JSON 字符串。此扩展和库存回证需要配套的授权服务。

| 授权范围 | 固定读取路径 | 原有保护 |
| --- | --- | --- |
| `prytaneia.directory.list` | `/cgi-bin/wedrive/file_list` | 当前企业账号、目录、页位置、授权代次 |
| `prytaneia.file.read` | `/cgi-bin/wedrive/file_download` | 选定的 ID、版本、大小和独立原件 SHA-256 |
| `prytaneia.inventory.preview` | `/api/inventory/availability/preview` | 已确认数量、单位、单据、目录及个人预检范围 |

`resource` 绑定精确 API 源。身份源、两个 API 和各个下载源须互异。微盘业务接口限定原服务地址，合成测试另允许回环。下载仅向显式准入的下载源提供本次 Cookie。企业账号令牌只交给身份源。微盘业务令牌按其接口放在查询串中，须在网络代理和日志处屏蔽。库存凭据只进库存接口的 Bearer 头。

- `prytaneia_read` 提供 `session`、本次唯一 `attempt`、`request_sha256`、`provider`、来源账号 `subject`、`company`、`team`、`document`、`purpose`、`staff_revision`、`arguments_sha256` 和 `until`。前一个摘要取 [Read](../../office_connectors.py) 完整字段的规范 JSON，后一个取实际请求体。文件正文和库存查询明文不进授权请求。摘要仍可能关联到已知数据。仅知摘要不足以证明有权读取。
- 签发响应只接收 `access_token`、`token_type=Bearer`、`issued_token_type`、`resource`、`scope`、`expires_in` 以及原 `session`、`attempt`、`request_sha256`。有效期为整数 1–60 秒，从本地开始申请时计，不得超过使用授权。拒绝附带刷新令牌。每次都向授权方申请，真实服务如何限制单次使用需要另验。
- 库存收件后向同一授权方 `POST /prytaneia/evidence`，表单携原关联三项和原始响应体 `response_sha256`。要求授权方在另一个可信记录上核实，再原样回显这四项和正整数 `revision`、当前有效的 `valid_until`。截止时间不得超过读取凭据的有效期。测试发行者与测试库存服务共享合成底稿，独立的企业证据系统未接入。

## 撤权和恢复

**需要中途撤权的环境必须接入可信通知。** 每次登录检查只能反映检查时的上游状态。在途请求可以在本地检查时发现失权、过期和来源变更。未送达 Office 的上游事件无法凭空生效。

[撤权入口](../../office_revocation.py)只接本机受信监督进程传入的匿名 Linux `AF_UNIX/SOCK_SEQPACKET` 配对套接字。两端有效用户必须相符。监督者持有一端，启动时只继承另一端，传 `--revocation-fd N`，`N` 至少为 3。使用 `subprocess.Popen(..., pass_fds=(fd,))` 后，父进程要关闭传给子进程的一端。完整子进程例子见[退出与恢复演练](../../qa_enterprise_recovery.py)。

每个包最多 4,096 字节，使用单个 UTF-8 JSON 对象。每次只发送下表一种通知。不要给同一描述符配置其他读者。

| 通知 | 作用 |
| --- | --- |
| `{"issuer":"https://identity.example.invalid","jti":"test-17"}` | 按原授权标识封住一次登录。可先于首次登录到达。回收该登录的取件授权、在途任务资格和个人库存范围。保留需要归档的历史 |
| `{"drive_feed":"<feed>"}` | 结束一个已发来源范围及其读取任务，删除活动文件和进度引用。底层对象按引用和既有回收策略处理 |
| `{"inventory_scope":"<scope>"}` | 清掉一个已发个人预检范围。独立的文件授权不随之撤销 |

- 回执 `{"processed":true,"notice_sha256":"…"}` 绑定收到的完整字节，含任何空白。它只表示已处理。重复撤销同一范围不会再创建同一撤销事件。若某个取件或库存编号根本不存在，回执不证明先前有过授权，也不能预留该编号。登录标识的预先撤销会持久记录。
- 通知通道断开、报文非法或回执写入失败时，服务停止接纳，封住本进程企业登录，等待请求退出。恢复前要向可信来源核对最新状态。**没有收到回执时不能推定事务未提交。** 故障演练分别在事务提交前、后强制退出，两次都没有回执。重开后前者保留原登录，后者拒绝旧登录。用原始通知和账本核对未知结果。不要重发结果不明的外部写入。
- 员工响应在发头和每个 16 KiB 输出块之前复查本地权限。头已发出后失权，服务关闭连接。遇到短读，客户端必须丢弃整个未完成响应。发出过的内容无法远程收回。本机检查和对端收包之间没有跨系统原子性保证。
- 备份和恢复沿用[原运维流程](../alpha/operations.md)。恢复前须在恢复副本之外单独确立最新可信备份摘要。测试中用当前摘要检查撤权前的副本，旧副本保持锁定。当前副本恢复后，原登录无法重开，新授权可以登录。拿旧副本自己的摘要冒充最新摘要会丢失后来的变更。
- 逐次检查的原则见 [OWASP 授权指南](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html)。企业身份提供方由部署方另行指定。实网授权传播时间、传输保护、网关配置、恢复时的最新权威和租户侧最小权限须由现场另验。

## 实测与复验

[原始数表与源码摘要](enterprise-samples.json)对应提交 `91674d8` 的合成测试。Linux、CPython 3.12.3 和 3.10.22 各 850 项通过。两版的十人业务和进程恢复结果分别逐字相同。耗时与内存为单机观测值。

| 验证 | 已观察结果 |
| --- | --- |
| 十人协作 | 156 次员工 HTTP 请求、156 次身份检查。45 次跨人尝试和 3 次重复领取被拒。三次新签发分别用于列目录、读文件、预检。另有一次独立回证。九人退出，一人被撤权，结束后的 12 次访问均被拒 |
| 并发与故障 | 每轮十人同时申请，100 次正常工作日读取，随后身份服务不可用时 10 次均返回 503。恢复过程中撤销一人，其余九人继续读。含首次登录和再次登录检查共 131 次请求、131 次核验 |
| 服务进程 | 正常停机三次。两次在 SQLite 提交边界强制退出。一次在登录检查中收到撤权。一次断开控制通道，服务停止 |
| 250 MiB | 63 个已提交块。连续取件预算 65 步。另一次在 36 MiB 处中断，服务重开后先重验前缀，余下预算 56 步。两条路径均从员工 HTTP 接口读回完整数据，摘要相同。两份合成二进制均判 `review`，撤销来源后再取均为 404 |
| 原流程 | [五日交班](workweek-samples.json)逐字相同。旧 250 MiB 恢复与 [CSV 流程](pipeline-samples.json)剔除计时和内存字段后结果相同 |

### 合成身份服务的排队

仅改变本机测试签发方请求的监听队列容量，按 5、24、24、5 的顺序各跑一轮。Prytaneia 自己的并发上限保持 24。每轮都在十个独立客户端同步后发起请求。以下分位数取 100 笔健康的 `workday.get`，包括身份服务调用，不混入故障或登录样本。

| 测试签发方队列 | 客户端连接后端 p95 | 工作日读取 p50 | 工作日读取 p95 | 超过 500 ms |
| ---: | ---: | ---: | ---: | ---: |
| 5 | 1.265 ms | 10.367 ms | 1023.743 ms | 16/100 |
| 24 | 1.177 ms | 11.484 ms | 15.148 ms | 0/100 |
| 24 | 1.049 ms | 10.042 ms | 14.188 ms | 0/100 |
| 5 | 1.177 ms | 10.412 ms | 1024.016 ms | 18/100 |

两轮小队列都出现约一秒的尾延迟。真实部署要把上班时集中登录、凭据检查和应用 API 一起压测。这里没有测真实企业网络或身份服务容量，未跟踪内核事件。不能据此规定企业队列大小、承诺毫秒数或跳过实时身份核验。

### 在干净目录重做

需要 Linux、Python 3.10 或以上、支持 `req -addext` 的 OpenSSL 命令行和约 2 GiB 可用临时空间。以下命令只使用临时生成的账号、证书、数据和回环地址。当前分支用[新版程序摘要](stock-handover-samples.json)核对源码，业务结果仍逐项与原样本比较。会留下私有结果目录。`--simultaneous 5` 可复测较小的测试签发方队列。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
python3 -SB -Werror -m unittest -v test_prytaneia_enterprise test_prytaneia_read_port
python3 -ISB -Werror qa_enterprise.py --out "$R/team.json"
python3 -ISB -Werror qa_enterprise_recovery.py --out "$R/recovery.json"
python3 -ISB -Werror qa_enterprise_transfer.py --continuous --out "$R/continuous.json"
python3 -ISB -Werror qa_enterprise_transfer.py --out "$R/resumed.json"
python3 -ISB -Werror qa_enterprise.py --simultaneous 24 --out "$R/concurrent.json"
python3 -ISB - "$R" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
sample = json.loads(pathlib.Path("docs/prytaneia/enterprise-samples.json").read_bytes())
current = json.loads(pathlib.Path("docs/prytaneia/stock-handover-samples.json").read_bytes())
for path, pin in current["source_sha256"].items():
    assert hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == pin, path
for name in ("team", "recovery", "continuous", "resumed"):
    actual = json.loads((root / (name + ".json")).read_bytes())
    actual.pop("observations", None)
    assert actual == sample[name], name
actual = json.loads((root / "concurrent.json").read_bytes())
reference = sample["concurrency"]["runs"][1]
for k, v in reference.items():
    if k not in ("sha256", "observations", "over_500ms"):
        assert actual[k] == v, k
print("Verified", root)
PY
```

完整套件可用 `python3 -SB -Werror -m unittest discover -v`。这些回执覆盖本地后端和合成授权服务。真实员工资料、企业身份源、企业微信和 ERP 租户、外部写入、生产撤权时效、实际断电、Gemma 和双卡目标机均为 `NOT_RUN`。企业上线仍需独立审查及现场准入。
