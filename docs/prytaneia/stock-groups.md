# 两张单都说够用，合起来却差 8 kg

销售正在准备两份报价。两份原单分别要求 30 kg 和 20 kg，仓库这次可供报价的量只有 42 kg。单看任何一份，预检都会通过。把两个都在争取同一份货的需求放在一起，才看出缺口。

**Hestia 在协调人的工作清单里增加一项。** 展开能看到缺口 8 kg 和两份受影响的报价。人可以逐单找同事核实，决定补货、分批或调整承诺。系统不替人分配库存、改变交期、发信或批准报价。

本文使用默认的单次联查。要让人自愿接手、换班、隔天复核，需要另行开通[跨日库存复核](stock-handover.md)。两种用途的批准摘要不同。

## 哪些岗位会看到变化

[十人演练](../../qa_stock_groups.py)让两个经办人分别把不同的 CSV 交给自己的工作区。Office Git 将各自的正式版本、已确认用量和接收端报价逐一对应。先做两次普通个人预检，再用新授权把两单放在一起。以下结果来自同一套合成业务。

| 时点 | 可见合计提醒的人 | 原因 |
| --- | --- | --- |
| 两次普通预检都通过 | 无 | 个人核对没有授权合计 |
| 经办人只完成第一单 | 无 | 第二份需求及库存证明还未齐 |
| 两单都确认，来源证明完整 | `clerk`、`editor`、`lead` | 同属指定协调组，同时有权协调两份报价 |
| 来源撤回其中一笔，撤回已同步 | 无 | 旧链接失效，未撤的个人核对仍按原权可读 |

从普通预检到合计提示，**其余七人的整份工作日响应和版本号保持相同**。只管第一张单的 `buyer`、只能读的 `viewer`、不在协调组的 `bookkeeper` 和不在接收组的 `manager` 都拿不到合计。经办人仅凭自己有权读源文件也拿不到另一张单。单笔本来就缺料时，普通提醒保持独立。对两种提醒都有权的人，同一报价同一输入只排一项，保留两条原链接。

**仓库只有一位同事也可以用。** 另一次演练从同一工作区核对 16 份订单，每份 2 kg。可用 30 kg。确认前 15 份时工作清单不显示合计。最后一份确认后出现 2 kg 缺口。16 次确认各自绑定一份原单，借用相邻单的确认值在换取凭据前即被拒绝。关闭该工作区，联查随之失效。

## 开通前，先解决两个业务歧义

1. **是不是同一份库存？** 合同要求来源方认定同一个可用余额及其版本。Office 还逐笔核对公司、资源、货号、仓库、单位、可用量和批次明细。两份恰好都显示 42 kg 的不同货堆不能合并。批次顺序或明细不同也会保守地停止联查。
2. **是不是两份独立需求？** 来源方须为每条尚待履行、确实应计入本组的需求提供稳定且不同的标识。一张订单转存为两份文件、同一需求重复查询或已经扣过的预留都不能作为新增需求。来源方还要确认各需求确实可在同一口径下相加，例如交付周期和库存用途相容。证据不足时保留单笔核对。

只有完整集合通过后，才用十进制计算 `Σ需求 − 可用量`，余额只扣一次。仅正缺口生成提示。**没有提醒不等于库存充足**，还可能是授权不足、证明过期、范围不一致或尚未凑齐。业务方不能从这个提示推导可发货量。

## 可信宿主怎么接

沿用 [Office Git 文件入库](intake.md)、[企业身份与工作区](enterprise-workspace.md)、[库存独立核验及撤回](service-recovery.md)和[单据来源验收](inventory-interop.md)。Office 数据库仍为第 14 版。普通 `serve --enterprise` 不装读取端口。联查入口只在可信宿主中可用，不给模型或员工开放建组、改组和指定库存参数的 HTTP 命令。

### 一、分别绑定来源和用途

先建每单正式文件、接收端报价和直接输入规则。每条规则对应一个具备授权的 `stock.required` 字段，单位与货号按可信目录核对。经办人须有原件读取、发布及相应团队职责。个人工作区的原件导入完成并确认用量后方可核对库存。

每人只有一个有效 ERP 工作区。单份目录沿用 `app.erp.workspace`。同一人承担多单时，在建立工作区前列明 2 到 16 个精确授权项，随后逐项 `delegate`。两种工作区任选一种。岗位或目标版本变动后按新权限重建。以下是嵌入路径，实际可运行的配置见[本机演练](../../qa_stock_groups.py)。

```python
# assignments 的每一项为 (source_doc, target_doc, slot, trusted_item)
desk = app.erp.stock_workspace(
    employee.token, company, policy_revision=policy, orders=assignments
)
scopes = [
    app.erp.delegate(
        desk, document=src, target=dst, slot=slot, purpose=purpose,
        resource=item.resource, view="inventory.available",
        expires=until, share_conflict=True,
    )
    for src, dst, slot, item in assignments
]
```

多单工作区锁定每项的源文档及版本、授权代次、目录、用途和目标规则。不能代办清单外单据、改投其他报价或把人工填入的库存当成独立核验。模型不会通过扩大目录获得这些权限。

### 二、取得来源方对整个组合的批准

可信宿主将 2 到 16 笔新委托交给同一个 [ReadPort](../../office_read_port.py)，必须已配置撤权同步和独立核验器。可以来自不同员工。每笔的源文档、目标文档、目录项、文件读取任务和委托都必须各自唯一，目标同属一个接收项目、主体和用途。

```python
# entries 中每项为 (session_ref, completed_drive_run, scope, trusted_item)
group = port.stock_plan(team, entries)
# 在下发前，来源方独立审核清单、各委托和 team 对应的披露范围。
# 只有批准后才执行下一行。该调用不代替来源方登记。
handles = port.offer_stock(group, entries)
```

[计划](../../office_stock_groups.py)按目标文档排序。`group.pin` 绑定整份计划，含接收组、库存范围、每个文件的摘要、正式版本、字段确认事件、委托及目标规则。输入排列本身不改变计算。`offer_stock` 按调用方顺序返回句柄。整批挂入原工作区任务队列，某一项冲突则清除本次新增的条目，不打断原来已在等待的任务。每笔业务读取和本地落账仍各自独立。

[来源端](../../office_inventory_source.py)在自己的事务中按委托取 `GroupRight`，含个人权利摘要、`inventory_scope`、当前正整数版本、`group_sha256`、`balance_sha256` 与 `demand_sha256`。后三项分别绑定批准的整组、同一可用余额及可见口径、该笔独立需求。稳定标识由所有者产生。不能从用户参数采信这些标识，也不能收到组合摘要后原样照签。合成试验的 `Trial.approve` 是独立测试账本的预置入口，实际业务审批与标识映射仍待对接。

- 在原委托交换的 `prytaneia_read` 内加入 `group_sha256`，签发方用 `bind(..., group_for=...)` 核对已登记原权。签出响应必须回显该组。普通库存委托完全保留原有字段集合。
- 实际取数、记录观察和独立证明分别用 `question`、`observe`、`proof` 重新检查当前 `group`。库存查询的业务正文不变。证明请求增传组摘要，来源方独立给出两个标识摘要及原版本、正文摘要和时限。更换标识、改变版本或把普通票与联查票混用都不能继承原批准。
- 需求、余额、权限或同意范围变化时，来源方须在同一事务中按影响范围撤回所有旧委托，再由原撤权流同步。[本地提供方](../../qa_inventory_partner.py)演示单张授权撤回。真实系统怎样识别某一次库存变化影响的全部授权，需要在接入前验证。

### 三、让经办人知道这次会披露什么

员工在 `workspace.jobs` 看到自己那一笔的 `stock_review`。客户端显示接收团队、用途和披露项，确认后用 `workspace.read` 提交 `job` 和本笔的 `accept_stock`。示例中的摘要和句柄为占位符。

```json
{"use":"combined_shortfall","team":"shortage-review","discloses":["targets","shortfall","unit"],"pin":"<本笔确认摘要>"}
```

```json
{"job":"<本笔任务>","accept_stock":"<本笔确认摘要>"}
```

缺失或错用确认摘要会在领取前返回 409。普通任务多交这个参数会返回 400。服务端验证确认值与登录、任务、组合的对应关系。客户端须负责实际展示和取得同意，单凭 HTTP 参数无法证明人读过说明。领取后中断的任务保持已消费。请先查个人 `erp.check` 和原始回执，禁止自动重发。

### 四、按个人工作清单协调

`workday.get` 的 `briefing.items` 出现 `action=coordinate`、`inventory=combined_shortfall` 和 `orders`。当前员工须同时满足指定组成员、各报价的接收组成员、可发现、可读、可编辑或可发布。用自己的工作日 `revision` 和 `ref` 调 `workday.trace`。

```json
{
  "kind": "inventory",
  "operation": "flow.get",
  "jobs": [{"doc":"<报价一>","slot":"product"},{"doc":"<报价二>","slot":"product"}],
  "shortfall":"8",
  "unit":"kg",
  "preview_only":true
}
```

逐份调用 `flow.get`，由原有联系人授权决定是否显示姓名。合计详情不返回单笔需求量、库存数、原文件、来源员工、批次或联系人。**缺口本身可能用于反推数字**，尤其是对已知某一需求的人。审批时须评估这一点，并限制组的组合及接收成员。此功能没有提供对任意多组差分查询的隐私保证。

## 失效和恢复

- 当前权限、原件状态、发布版本、用量确认和有效证明必须同时成立。任一变化后重读完整清单，不能从剩余几单重算。旧链接不自动转到新单。读取界面刷新不触发库存查询。
- 个人交班清单的 `before_return` 考虑库存预检、委托和本人协调各目标的权限期限。提前准备只缓存索引和优先级，返岗时重算。提前撤回或文件被替换仍会使提示消失。
- 建组时记录各份来源的扫描结果、文件身份和用量确认。领取另一张单之前，只复核这些记录和文件状态，不读取同事的文件正文。在原件被删除、替换为同大小文件或原地改写的演练中，另一张单均在换取凭据前停止。若已读的一张单需要人工复核，保留这份个人结果，尚未领取的关联查询停止。
- 同步撤回后，尚未发起的关联领取会被拦下。对外响应前再次检查有效视图。外部来源与 Office 没有跨进程原子事务，无法收回已经交付的数据，也无法保证远端撤销与本地得知之间零延迟。
- 来源端两次读数均已验证后，分别在第二次 Office 提交前后强制退出子进程。重启后分别只有一份、两份本地回执。两种情况下第二次回复都为 `UNKNOWN`，均未重发、恢复个人授权或重新提示。合计审计沿用 `tool_audit`，只增加组合、需求、余额和库存内容的摘要。
- 这项提醒不能启动已有的正式比较跟进、替代发布依据或建立外发。正式发布仍须走原审批。无可用证明时，员工可继续处理各自的文件。

## 合成验收与复验

单次联查版本在一台 Linux 主机上，分别用 Python 3.10.22 与 3.12.3 执行，每个版本的 938 项回归均通过。两个解释器输出的[业务演练](../../qa_stock_groups.py)逐字节相同。下面是[十工位并发读取](../../bench_stock_groups.py)的工作日查询耗时。每个阶段每人十次，十人每轮一起发起。每格按 100 次客户端本地连接、请求、核权、读取与解析的总时间排序，取第 95 个值，单位毫秒。

| 解释器 | 两单各自预检 | 只收第一份证明 | 两份齐全 | 撤回一份后 |
| --- | ---: | ---: | ---: | ---: |
| 3.10.22 | 29.918 | 27.584 | 38.740 | 29.236 |
| 3.12.3 | 23.972 | 24.470 | 31.892 | 23.422 |

每次运行 400 次请求，400 次身份核验，额外业务读取 0。测量时主机还在跑其他回归。该样本不用于比较解释器性能或承诺企业网络时延。真实 ERP 接入、生产授权、企业数据、发货与外发、模型推理、目标机器和物理掉电均为 `NOT_RUN`。此前[隔离应用的修订头缺失](inventory-interop.md)仍需解决。

[原始时长、业务输出与源码摘要](stock-groups-samples.json)均为合成数据。复验用[当前版本源码清单](stock-handover-samples.json)和原始业务样本。以下命令仅在本机回环运行，需要 Linux、Python 3.10 或更高版本和支持 `req -addext` 的 OpenSSL。临时目录留存便于复核。比较结果、分母和访问范围，实测耗时不要求相同。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp" CUDA_VISIBLE_DEVICES=""
python3 -SB -Werror -m unittest test_prytaneia_stock_groups
python3 -ISB -Werror qa_stock_groups.py > "$R/office.json"
python3 -ISB -Werror bench_stock_groups.py > "$R/reads.json"
python3 -ISB - "$R" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
book = json.loads(pathlib.Path("docs/prytaneia/stock-groups-samples.json").read_bytes())
current = json.loads(pathlib.Path("docs/prytaneia/stock-handover-samples.json").read_bytes())
for path, pin in current["source_sha256"].items():
    assert hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == pin, path
assert json.loads((root / "office.json").read_bytes()) == book["exercise"]
target = book["exercise"]["example"]["together"]
for run in [json.loads((root / "reads.json").read_bytes()), *book["benchmarks"].values()]:
    assert run["source"] == book["exercise"]["example"]["source"]
    assert run["changed_from_individual"] == target
    assert run["simultaneous_desks"] == 10 and run["rejected_stale_links"] == 3
    assert run["order"] == ["individual", "partial", "complete", "withdrawn"]
    for phase in run["order"]:
        row = run["stages"][phase]
        assert row["audience"] == (target if phase == "complete" else [])
        assert row["requests"] == row["verified_logins"] == 100 and not row["extra_source_reads"]
        samples = row["desk_ns"]
        assert len(samples) == 10 and all(len(series) == 10 for series in samples.values())
        ns = sorted(t for series in samples.values() for t in series)
        assert 0 < ns[49] == row["p50_ns"] and ns[94] == row["p95_ns"]
print("Verified", root)
PY
```

全量命令为 `python3 -SB -Werror -m unittest discover -v`。更多拒绝条件和失权模拟见[专项测试](../../test_prytaneia_stock_groups.py)。
