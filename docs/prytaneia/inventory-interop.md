# 库存预检如何验收

订单需要 42 kg。仓库里有 542 kg，其中 500 kg 留在线边，能用于报价的只有 42 kg。另一张草稿占用 33 kg 后，可用量变成 9 kg。草稿撤销后又回到 42 kg。第一次和最后一次的响应体可以**逐字相同**。销售如果只看缓存里的数字，无法判断中间发生过什么。

Hestia 只给获准协调的人显示缺料提醒。展开具体数字仍需个人授权。依据失效，质检重新核数，销售和负责人等待新依据。即使预检足量，系统也不会占货、放行或代为承诺。

## 早期原始接口与参考来源验收

后续的[双仓合成联调](inventory-delivery.md)在受限的测试提供方接入一次性预检、独立核验和撤销流，并验证缺料对交期的影响。下表保留早期直接访问原接口时的实测结果。原接口和生产权限未变。

**生产库存入口保持关闭。** 现有 Office Git 账本仍是第 14 版。普通启动没有新增外部连接、数据库或登录入口。

| 分开验证的层次 | 实测结果 | 能得出的结论 |
| --- | --- | --- |
| 隔离 ERP 应用、迁移后的 PostgreSQL、合成账号和库存 | 13 组各读两次，组内正文全部相同。7 组可比，6 组须复核。26 份均没有所需的修订头 | 报文可解读，`wire=INCOMPLETE`。无法据此出具当前库存证明 |
| 工作区接隔离应用，三处各自独立试验 | 委托交换收到 401，一次测试票直接查库存收到 401，单独交给工作区一份 200 的原库存响应时缺少修订。工作区分别返回 403、403、502 | 0 份独立证明，0 个库存结论。原订单仍可查，三个旧任务都不能再次领取 |
| 本机三个 HTTPS 测试端点和十人工作区 | 12 次受限读取，4 次形成预检，8 次停止。替换为上述隔离应用的三份原始合成报文再试，判定相同 | 一次性领取、交接与停止路径可复现。授权、版本、撤权和证明由测试端提供 |
| 对接方的生产租户和外部动作 | `NOT_RUN` | 未登录真实企业系统，未向 ERP 写入，未做模型或硬件测试 |

第一、二行使用本机应用测试客户端。测试库存的准备、占用和撤销都在隔离测试库内完成。不同用户、数据库和 OAuth 注册的行为需要另证。下方仓库命令可重做第三行的公开合成对照和报文验收。隔离 ERP 的源码、原始响应和登录资料都不随包提供。

## 一、独立检查库存报文

[离线读者](../../qa_inventory_probe.py)的 `plan` 命令先固定每个场景应发的请求。仅允许向 `/api/inventory/availability/preview` 发送 `POST`。请求是用 [encode](../../central.py) 规范化的 UTF-8 JSON，恰有 `company_code`、`sku_code`、`warehouse_code`、`required_quantity`、`unit` 五项。需求量用正十进制字符串，最多六位小数。员工不能用表格里的文字改写授权范围。

| 场景 | 合成准备 | 预期 |
| --- | --- | --- |
| `exact`、`fraction`、`excess` | 上例仓库。需求分别为 42、42.000001 和 40 kg | 可用均为 42，只有第二项短缺 |
| `line`、`no_sku`、`other_unit` | 分别只查线边仓、查不存在的 SKU、把单位改成 box | 均待复核。没有可比较的正数批次 |
| `reserved`、`restored`、`all_reserved` | 在 `exact` 同一库存上占用 33、撤销该占用、再占满 42 | 可比 9、可比 42、待复核。三次都要有新版本 |
| `two_lots`、`debt` | 新库中两批各 9 和 12，随后产品净额度减少 5 | 默认依次按到期日、生产日、批号分配。先后合计 21 和 16。按原批次顺序可能是 9+7 或 12+4 |
| `only_line`、`only_line_side` | 只有受保护的 500 kg。普通仓与线边仓各查 0.000001 kg | 都待复核 |

每次改变库存后等提交完成，再做两次独立读取，中间不改库存。不要复制同一份回包充当重复。测试程序会核对两个请求体、两个状态码、各自的批号与产品身份、批次可用量和缺口、整份原始响应以及单个修订头。它检查两条同源变更链的修订严格递增，不要求不同问题的修订可相互排序。`restored_same_bytes` 单列回归原值时的正文比较，不作为版本证明。

对接方在获准的**合成环境**先固定 `Names`。用 `plan(names)` 取各场景问题。下面的 `response` 代表本次真实收到的结果。库若使用不同的响应对象，须保留原始请求字节、原始响应字节和所有同名头。每次追加一行，不保存凭据。

```python
from qa_inventory_probe import Names, plan, capture, audit
from office_connectors import INVENTORY_REVISION

names = Names()  # 私有测试可在发请求前换成已确定的五个合成标识
questions = plan(names)
rows = {name: [] for name in questions}

def retain(name, sent_bytes, status, received_bytes, headers):
    rows[name].append(capture(
        sent_bytes, status, received_bytes, headers.get_all(INVENTORY_REVISION, [])
    ))

# 两次采集完全部场景后再调用 audit(rows, names=names)
```

`capture` 保存 `question`、`status`、`body` 和 `revisions`。其中 `body` 为 Base64，`revisions` 是所有同名响应头的值列表，缺失时为 `[]`。保留采集原文在隔离环境。CLI 的 `check` 从标准输入接收最多 2 MiB 的 JSON，只认默认测试标识。自定义标识用上面的 Python 函数核对。输入不能自行指定期望值。

| 退出码 | 报告 | 解释 |
| --- | --- | --- |
| 0 | `PASS` | 仅说明这组报文、数值、顺序和修订格式符合约定 |
| 3 | `INCOMPLETE` | 至少一组两次都缺修订，且没有其它错误 |
| 2 | `FAIL` 或 `INVALID` | 条件错配、单边缺头、重复头、同版读值变化、错误分摊、版本倒退或输入结构错误等 |

报告只列预定的场景名和判定。`invalid_or_unstable` 给出失败环节。委托、独立证明、撤回在报文报告里永远是 `NOT_RUN`。报文样例带有编造的测试修订，不能用来补齐实际回件。

## 二、如何让员工拿到一份可信的答复

[来源端核对函数](../../office_inventory_source.py)只处理已认证输入和当前授权。[本机参考事务](../../qa_inventory_partner.py)用专用、临时的 SQLite 展示写入顺序。它只存在于验收进程中。生产对接要由来源方使用自己的权威记录。这里没有为 Prytaneia 增设第二个业务账本。

1. **核准委托。** 按[受限签发](enterprise-workspace.md#受限签发与独立回证)先验证客户端，再用 `read_form` 解析原表单。拒绝空值、重名、非法编码。核验并移除 `subject_token`。用来源方认可的员工、公司、岗位修订、团队、用途、单据和批准查询的摘要构造 `Authority`。会话摘要、资源、授权代次和到期上限也由来源方核实。切换公司、撤销或重新授予都要换代，即使后来恢复原来的主体和权限。无法取得当前记录时拒绝。
2. **原子签出。** `bind(current, fields, now=...)` 只接剩余六项。签发方将 `Permit` 连同 `attempt`、撤权用的 `inventory_scope`、新凭据摘要在一个事务内登记。两个标识各自唯一。撤权标识只能用于定位和作废。给 `permit.claims()` 加上本次不透明的 `access_token`，有效期最多 60 秒且不越权。每次只许查一个明确的公司、SKU、仓库、需求量和单位组合。
3. **先消费再读。** 库存端原子地将一次票置为已领并提交。另在权威事务中重新核对未撤销、当前代次和 `permit.question`。在同一一致快照中判定行列权限、计算可用批次、读取业务修订，用 `permit.observe` 记录该次响应的原字节摘要和有效期。提交成功后才把响应发出去，附唯一的 `X-Prytaneia-Inventory-Revision`。取值为 1 到 `2^63−1`，不带符号、空格或前导零。影响判断的占用、释放和可见性变化都必须可追溯。只凭正文哈希、进程计数或查询时间无法恢复业务版本。
4. **单独核验。** [库存核验方](service-recovery.md#库存核验)用不同的服务认证，从已提交记录取回 `Observation`，复查活权、代次、期限和当前修订。`proof` 只接受本次读取的六个查询字段。客户端不能提供期望的答案、摘要或版本。核验方原子登记已确认后回给工作区，工作区再逐字对合、核对个人许可和订单版本。跨进程不能保证撤销和交付同时发生，已交出的内容无法追回。
5. **失败与恢复。** 先提交后失联的领取与核验均保留原消费状态。结果未知时先查原记录，禁止自动重试或凭旧证明继续。后续核对需要新授权和新任务。在影响已出具证明的库存或可见范围变更事务里登记[有序撤回](service-recovery.md#有序撤权)。按受影响的授权范围通知，即使之后数量或权限恢复，旧依据也须保持失效。离线重开先补撤权，再开放依赖库存的工作。一次预检不授予收货、发货、改价或消息发送权限。

### 不发第二张任务，单看第一份答复还能否使用

需要单独验证这一点。新任务本身也可能让旧委托失效，若提交了新任务后才检查，就会漏掉来源端没发撤回通知的情况。

在独立的 PostgreSQL 合成副本上，先用原预检函数读出 9 kg。释放占用后，来源方未登记通知时，工作区在证明有效期内仍能读到旧缺料判断。另一次切换公司再切回，旧足量判断也仍可读。让变更和撤回记录在同一事务内提交后，两例在工作区下次同步并查询时均返回 404。故意使撤回记录写入失败，变更也回滚，原判断仍可用。

这个对照使用一个合成员工、一种库存范围和本次临时添加的修订、出证及撤回逻辑。它没有给原应用补签版本或开通正式接口。多员工、多仓库和跨公司还需验证无关授权不受波及。已发给人的内容无法追回，跨进程提交和读取之间仍存在时间差。

### 公开合成演练结果

[十人合成演练](../../qa_inventory_interop.py)使用独立临时证书、账号和回环端口。签发、查询、核验证明共用一个测试进程和测试方数据库。同一张测试授权表同时保存一次票与撤回序号，接入端每次从已提交的序号重建通知页。它验证协议与事务顺序，无法证明企业侧已有独立审计机构。

| 路径 | 工作区收到的结果 |
| --- | --- |
| 足量、占用后、没有正数批次、重新授权后的新读 | 4 份预检，对应足量、冲突、待核、冲突。待核没有可供比较的数值 |
| 领取后或核验前撤销再授、核验前占用或占用再释放、核验后撤回 | 分别停止，共 5 次 403 |
| 多一个空格、无修订头、修订越界 | 各 1 次 502 |
| 没有新任务的三个检查 | 占用、撤权再授、释放占用后，旧答复在下一次同步查询时均不可见 |
| 冲突通知 | 只进入编辑、负责人和质检的协调清单。权限变更或释放占用后原提醒为零，原订单仍在 |

12 次签出均被领用，11 次记录原响应，6 次提交证明。两份证明在工作区因报文不符或撤权被挡下。测试方按序撤回 8 张授权，包含未出具证明的旧授权。领取、证明提交后的进程退出试验均保留已消费状态。库存变更已提交、通知还未送出时强制结束测试进程，重开能补读原撤回序号。撤回记录写入失败时，库存和权限两种变更分别回滚。六个并发领取者和六个并发核验者各只有一个成功。

## 三、在干净目录复验

在仓库根执行。需要 Linux、Python 3.10 以上和支持 `req -addext` 的 OpenSSL 命令行。仅启动本地回环服务。临时目录保留本次合成文件。业务结果仍与[原合成底稿](inventory-samples.json)核对，源码摘要见[当前清单](stock-handover-samples.json)。跨单联查的额外授权见[独立说明](stock-groups.md)。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp" CUDA_VISIBLE_DEVICES=""
python3 -SB -Werror -m unittest test_prytaneia_inventory_source test_prytaneia_inventory_probe test_prytaneia_inventory_proof
python3 -ISB -Werror qa_inventory_probe.py plan > "$R/plan.json"
python3 -ISB -Werror qa_inventory_probe.py sample > "$R/sample.json"
python3 -ISB -Werror qa_inventory_probe.py check < "$R/sample.json" > "$R/report.json"
python3 -ISB -Werror qa_inventory_interop.py > "$R/control.json"
python3 -ISB - "$R" <<'PY'
import hashlib, json, pathlib, subprocess, sys
root = pathlib.Path(sys.argv[1])
book = json.loads(pathlib.Path("docs/prytaneia/inventory-samples.json").read_bytes())
current = json.loads(pathlib.Path("docs/prytaneia/stock-handover-samples.json").read_bytes())
for path, pin in current["source_sha256"].items():
    assert hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == pin, path
for name in ("plan", "sample"):
    body = (root / (name + ".json")).read_bytes()
    assert hashlib.sha256(body).hexdigest() == book[name + "_sha256"], name
for name in ("report", "control"):
    assert json.loads((root / (name + ".json")).read_bytes()) == book[name], name
cmd = [sys.executable, "-ISB", "-Werror", "qa_inventory_probe.py", "check"]
rows = json.loads((root / "sample.json").read_bytes())
for pair in rows.values():
    for row in pair:
        row["revisions"] = []
missing = subprocess.run(cmd, input=json.dumps(rows).encode(), stdout=subprocess.PIPE, timeout=10)
assert missing.returncode == 3 and json.loads(missing.stdout) == book["no_headers"]
rows["exact"][0]["revisions"] = ["1"]
bad = subprocess.run(cmd, input=json.dumps(rows).encode(), stdout=subprocess.PIPE, timeout=10)
assert bad.returncode == 2
assert json.loads(bad.stdout)["invalid_or_unstable"] == {"exact": "revision"}
print("Verified", root)
PY
```

完整回归用 `python3 -SB -Werror -m unittest discover -v`。旧版覆盖的[十人业务](enterprise-workspace.md#在干净目录重做)和[恢复流程](service-recovery.md#复验方法)继续按各自的业务底稿验收。测试程序和本机结果不授予真实环境准入。启用前须由上游在隔离环境单独交付受限签发、当前库存修订、独立核验和撤回四项证据。无法确认时保留原单、提示人工复核，禁止降级为员工网页令牌或全局账号。
