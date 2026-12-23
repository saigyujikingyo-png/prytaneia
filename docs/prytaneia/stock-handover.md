# 下班时缺 8 kg，第二天谁来复核？

销售要为两份报价合计准备 50 kg 货，昨天仓库可用 42 kg。三位同事都有权看见这个缺口。小组里有人说「明早我来核一下」，其他两位就可以先做自己的事。

**Hestia 记住谁答应了复核、需要核哪几份报价、约在什么时候。** 仓库读数到期，缺口就从工作清单消失。第二天原负责人会看见一项「待复核」。打开它可以回到自己有权查看的报价。要知道今天还缺不缺，库管必须重新确认，后端也要重新收到这两笔的完整依据。

这一流程在 Prytaneia 后端完成。下文的「提醒」指工作清单的优先级和返岗前应办事项。没有给员工发消息，也没有把权限转给下一班。

## 十个人的一次交接

[合成演练](../../qa_stock_handover.py)使用十个不同的登录身份、两位各管一份原单的经办人和三个能协调全部报价的岗位。Office 与库存提供方各有自己的账本。员工通过本机 HTTP 工作，身份和来源核验走回环 HTTPS。业务时钟分两次推进，服务实际关闭并重开两次。

| 工作进展 | 谁优先看到这一项 | 仍须由人决定的事 |
| --- | --- | --- |
| 两张原单分别要求 30、20 kg，同批可用 42 kg | 三位有权的协调人 | 打开缺口和两份报价，商量由谁负责 |
| `lead` 接手，约 12 小时后复核 | `lead`，另两人仍可查 | 自愿接手。其余七人的工作日响应逐项不变 |
| 关闭服务，模拟过去 13 小时，重新登录 | 只有 `lead` 收到已到期的私人复核事项 | 原缺口和旧链接失效，打开工作区不会重新读库存 |
| 两张单用新授权重查，仍差 8 kg | 到期后，三位协调人都可重新接手 | `editor` 确认接手，原负责人看到已交给他人 |
| 库存变为 52 kg，只确认了一张 | 新负责人保留待复核项 | 不能按第一张的读数推断合计 |
| 两张都获准并核齐 | 新负责人看到可以确认本次复核 | `editor` 用当前证明确认后，该项退出清单 |
| 再过 24 小时，重新登录并核得可用 39 kg | 三人重新看见短缺 | 上次已复核的记录不会压住新问题 |

这次共用 8 次经办人主动确认。每次都与来源端实际消耗的授权标识和确认记录按顺序匹配。重启及查看清单没有额外消耗库存读取。没有扣库、锁货、改价、承诺交期或批准报价。

## 换班时的约定

- **先问有没有人接。** 负责人能在复核期限内提出交班，即使此时库存读数已过期。新同事只有在完整的当前缺口仍然存在、自己有权协调所有报价时才能接手。旧负责人不能替别人确认。换人时，前一条承诺和新承诺在同一次提交中更新。
- **相同的缺口不重复催。** 有效期内，同一组原单换了库存版本、两单复核后仍差 8 kg，原来的分工继续。若差额变为 9 kg，或者已提出交班、已经到期，所有有权协调的人重新看见优先提醒。旧预览和确认值一律重取。单笔本身缺货时保留该单的独立处理入口。
- **过期后只保留个人待办。** 没有完整证明时，其他人看不到这组的缺口或责任人。本人仍有报价权限时可以查看待复核的目标和约定时间，失去范围后只能在个人历史查看回执编号、时间和不可用状态。本人可以退出。重新授权不会让旧的身份披露自动生效。
- **结清只针对本次复核。** 两份及以上的需求同时有权、库存版本与明细一致且可用量确实足够时，当前负责人可以确认复核结果。提交前还会再查一次。库存证明在确认前失效时，待办回到待复核。正式审批、客户回执和已交付文件的更正各走原流程。

## 接入与权限

先按[跨订单库存联查](stock-groups.md)开通单次授权、独立核验、撤回同步及可信宿主。默认联查沿用旧范围和原摘要。要保留跨班义务，库存权属方还需批准这组需求在同一库存池、用途和交付期内连续复核，并审定哪些岗位能看到关联目标及复核状态。

```python
# 仅限可信宿主。entries 沿用原联查的完整 2 至 16 条登记。
group = port.stock_plan(team, entries, review_scope=approved_pool_digest)
# 来源方逐笔独立批准 group.pin，核对同一余额和不同的需求标识。
# 在确认批准已齐后才下发读取任务。
handles = port.offer_stock(group, entries)
```

`approved_pool_digest` 是上述业务范围的稳定摘要，64 位小写十六进制。由可信宿主按独立登记取得，不能只按货号、文件名或数量推断。每次重查都要用新登录下的有效工作区、原件、委托和批准，并由经办人逐项确认。普通联查的同意不能升级使用。

经办人在 `workspace.jobs` 看到 `stock_review.use=stock_followup`，披露项在原有目标、缺口及单位之外增加 `personal_review_targets` 和 `recheck_status`。调用方须向员工展示用途、接收团队和披露内容，并取得明确确认。后端只核对确认值与本次登录、任务和组合的绑定，不能由此证明人已经读懂说明。员工不能从 HTTP 自行指定复核组、扩权或代同事提交。

连续性要求同一范围、项目、来源权威及查询、原单版本及文件内容、已确认数量事件、需求标识、目标、字段位置和策略版本。数量即使一样，重新确认该字段也会开启不同的工作范围。新用途或新范围的充足读数不能结清旧承诺。旧事项由本人核对后退出。与需求无关的备注不改变匹配。

## 员工端如何调用

1. 从 `workday.get` 取自己的 `coordinate` 提示。只有带 `inventory=combined_shortfall` 和 `reviewable=true` 的条目可以接手。用工作日版本与提示编号调用 `workday.trace` 查本次缺口。用 `followup.preview` 查接手范围和实名可见对象。
2. 本人确认后调用 `followup.take`，保留私人 `case`。约定时间可以晚于库存证明的失效时间，必须早于本人任一目标协调资格的截止时间。`briefing.mark` 带上预计返岗时间后，系统可提前准备个人事项排序。届时仍要重新核权。
3. 需交班时，在 `followup.get` 里取得 `handoff_pin`，以 `pin` 提交 `followup.handoff`。其他人用各自的预览和登录接手。原负责人主动退出用 `followup.release`。退出不会把问题标成已解决。
4. 返岗时，私人的 `review_inventory` 条目可经 `workday.trace` 回到 `followup.get`。`unverified` 表示目前无法确认。只有 `verified` 带本次 `proof`，经本人同意后交给 `followup.finish`。结清后，`followup.mine` 保留历史结果 `reviewed`。完整字段见 [API](../alpha/api.md#cross-shift-stock-reviews)。

同一命令的响应丢失时先查个人历史或用完全相同的参数和命令号核对回执。旧回执不恢复旧权限。库存查询一旦领取便不能自动重发。

## 停服、失权和回退

沿用第 14 版数据库、原跟进记录和单写事务。每组同时只允许一名负责人。新增跟进记录保存目标与字段、权限代次、个人承诺、匹配摘要和进度。记录内没有库存数字、来源文件正文、活动令牌或可复用的读取凭据。原始来源审计按其原规则保留。摘要仍须按内部数据保护。仅凭摘要不能证明不同库存池同义，也不保证任意组合查询之间的隐私。

[故障演练](../../qa_stock_handover_recovery.py)在两类操作提交前后分别强制退出独立进程。四次响应均为 `UNKNOWN`，按原库和回执核实结果。

| 被中断的操作 | 提交前中断 | 提交后中断 |
| --- | --- | --- |
| 新同事确认接手 | 原负责人仍在，交班提议保留 | 只有新负责人在跟进，旧记录为已交接 |
| 负责人确认复核 | 待办仍在，重启后缺当前证明 | 已复核，无未结待办 |

重启均未重发业务读取。进程退出实验不覆盖断电。来源撤回与本地提交没有跨服务原子性，已发送的字节也不能追回。上线前还须验证实际 ERP 的授权、版本、撤回和期限口径。

旧程序能在副本上打开同版库，但会把这类新事项视为不可用。先停止新建、逐项核清责任，在备份副本上验证后再决定是否回退。部署步骤见[运行手册](../alpha/operations.md#carrying-a-review-across-shifts)。

## 同时返岗时的本机测量

[并发演练](../../bench_stock_handover.py)采用另一条交接顺序。原负责人在下班前提出交班，下一位同事主动接手。模拟 13 小时后，新负责人返岗。十个账号各自打开连接，同时请求个人工作清单，每个阶段重复十轮。

两版解释器各完成 700 次请求，分别有 700 次身份核验。七个阶段的清单刷新均未发起额外库存读取。准备业务情境时共用四次获准的库存查询。下表列出每组 100 次请求按时长升序的第 95 个数，单位为毫秒。

| 阶段 | Python 3.10.22 | Python 3.12.3 |
| --- | ---: | ---: |
| 尚无人跟进 | 68.186 | 53.110 |
| 有人接手 | 63.834 | 56.778 |
| 提出交班 | 65.720 | 47.219 |
| 重启后返岗 | 39.440 | 31.961 |
| 只核齐一单 | 37.595 | 34.152 |
| 两单齐，待确认 | 51.783 | 37.928 |
| 已确认复核 | 42.760 | 42.841 |

计时从客户端开始连接至收到并解析本次响应，使用本机单调时钟。业务时钟的人工推进不计入耗时。主机还有其他负载，结果只说明这次合成演练。真实 ERP、员工确认界面、企业网络、模型推理和目标设备均为 `NOT_RUN`。

## 复验

在 Linux 上用 Python 3.10 或以上、支持 `req -addext` 的 OpenSSL。以下命令只使用合成数据和回环服务，临时目录会保留。两版 Python 各通过 962 项全量回归。交班业务结果和中断结果分别逐字节一致。[验证底稿](stock-handover-samples.json)包含这两份结果、各工位每次请求的时长和相关源码摘要。复验比较业务结果和统计规则，不要求每次耗时相等。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp" CUDA_VISIBLE_DEVICES=""
python3 -SB -Werror -m unittest test_prytaneia_stock_handover
python3 -ISB -Werror qa_stock_handover.py > "$R/shifts.json"
python3 -ISB -Werror qa_stock_handover_recovery.py > "$R/recovery.json"
python3 -ISB -Werror bench_stock_handover.py > "$R/reads.json"
python3 -ISB - "$R" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
book = json.loads(pathlib.Path("docs/prytaneia/stock-handover-samples.json").read_bytes())
for path, pin in book["source_sha256"].items():
    assert hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == pin, path
assert json.loads((root / "shifts.json").read_bytes()) == book["exercise"]
assert json.loads((root / "recovery.json").read_bytes()) == book["crash"]
team = ["clerk", "editor", "lead"]
expected = [
    ("open", team, team, []),
    ("handling", team, ["lead"], []),
    ("offered", team, team, []),
    ("morning", [], ["editor"], ["editor"]),
    ("one_of_two", [], ["editor"], ["editor"]),
    ("verified", [], ["editor"], ["editor"]),
    ("reviewed", [], [], []),
]
for run in [json.loads((root / "reads.json").read_bytes()), *book["benchmarks"].values()]:
    assert run["order"] == [name for name, *_ in expected]
    assert run["simultaneous_desks"] == 10 and run["unaffected_on_take"] == 7
    assert run["source"] == dict(issued=4, recorded=4, revoked=2, spent=4, verified=4)
    for name, public, priority, private in expected:
        row = run["stages"][name]
        assert [row["audience"], row["priority"], row["private"]] == [public, priority, private]
        assert row["requests"] == row["verified_logins"] == 100 and row["extra_source_reads"] == 0
        series = row["desk_ns"]
        assert len(series) == 10 and all(len(v) == 10 for v in series.values())
        ns = sorted(x for batch in series.values() for x in batch)
        assert 0 < ns[49] == row["p50_ns"] and ns[94] == row["p95_ns"]
print("Verified", root)
PY
```

全量回归使用 `python3 -SB -Werror -m unittest discover -v`。竞态、到期、失权、单人 16 单、旧链接和 HTTP 输出前丢失原件等反例见[专项测试](../../test_prytaneia_stock_handover.py)。
