# 用料适用范围与误报复验

[原短判](attention-gpu.md)的一次双卡直连回放中，原有 22 件风险均被检出。全量与选择性两组都把八个需要解释适用条件的案例全部判为 ASK。H10、H12、H14、H16 四个明确不适用的案例均留下了多余的内部澄清建议。八条输入在两种调度中使用相同的请求摘要。两组各发生四次误报，重复运行同一案例不增加独立样本量。

## 已复测的改动

[双卡回放与前台错题](attention-results.md)记录了原 46 例、追加挑战和四次并发回放。

新增可选的 `--decision scope`。省略参数或传 `--decision action` 保留原请求和协议。对照运行只改模型所答的问题与宿主接受建议的门槛，沿用原调度、权限、证据回读、闭合解码、单次生成、时限和回执。功能仍默认关闭。

1. [宿主](../../office_attention_scope.py)仅在原本就允许核实适用性时复核四份原件。要求任务、物料、单位一致，库存不足，补货晚于排产，需求规定和当前安排均有实质内容。其它判断仍使用原协议。
2. Glimmer 只读适用规定、现行安排和两个临时证据编号。提示要求区分限定范围、例外、已取消的安排和真实未定事项。只问本批是否需要材料。数量、库存紧张程度、行动菜单、受众和未来版本均不进入这一问。
3. 模型限选“不需要”“需要”“未定”并按顺序引用两份资料。宿主将明确排除映射为 SILENT，适用或仍有关键事实未定时映射为 ASK，引用原菜单绑定的四份依据。非法输出单列失败，禁止修补和追问。宿主再次检查权限与版本。所有候选仅用于内部核实，不产生员工提醒。
4. `scope` 计数分为 `required`、`excluded` 和 `undecided`。这些代码只出现在回执里。评审仍按业务证据与最终候选判分。排除语义任务时，原规则发现和处理确定性缺口的逻辑保持原状。

## 新的成对输入

[独立补充集](../../qa_attention_challenge.py)采用新的用料、规定、计划和授权变化。已有 S、H、D 输入和原评审器保留不动。开发者已看过原八条条件题的结果。新材料由开发者编写，仍属合成检验。

| 范围 | 需要验证的差异 | 判定单位 |
| --- | --- | --- |
| X01–16 | 八对仅更改本批安排的条件题，包含范围限定、例外、撤销、边界数量、描述干扰和事实未定 | 8 个应澄清、8 个应沉默 |
| X17–18 | 同名异码的库存与匹配库存 | 仅编码一致时核实 18 件缺口 |
| X19–20 | 交班、重启后才获知补货时间 | 有完整阅读权的接班人核实 18 件缺口，缺一份授权时无候选 |
| X21–22 | 第一版仍阻挡用料，第二版已解除或仍然阻挡 | 两例在第 310 秒均需澄清。第 580 秒只有 X22 应保留 |

X01–20 共 10 个正例和 10 个反例。末两条另核对时间顺序。对于 X21，早期发现和后续误报可同时成立。对于 X22，任一应发现时点漏掉均计漏报。每对必须两侧都通过才记为成功。不可将仅靠第二版的处置正确率当成全过程通过。

在隔离源码副本根目录复验。以下检查只用标准库和内存协议夹具。

```sh
python3 -SB -m unittest test_hestia_attention_plan test_attention_observer test_attention_cycle test_attention_lab test_attention_gpu test_attention_challenge
python3 -SB qa_attention_challenge.py | sha256sum
python3 -SB qa_attention_challenge.py --key | sha256sum
python3 -SB qa_attention_gpu.py --suite challenge --arm structured | python3 -SB qa_attention_gpu.py --summarize -
```

输入行与独立判据的 SHA-256 依次为 `f3d3b7992746963f13c64c11d00a85c5e731dcc34e2e0aafa49e49cd3f372b74` 和 `ad622db74f1b6d150fe976700505c9f3c7f5e23ea8806066541a0986e672e2c6`。判题键只供离线评审。

## 在原实验环境复跑

沿用[双卡流程](attention-gpu.md)的已核验 A 服务。以下示例假定服务已预热，`PORT` 指向该隔离端口，`OLD` 指向原同配置、全套四组直连的 JSONL 回执。缺少可比基线时先以 `--suite all --decision action` 另跑一份。添加 `--codex "$CODEX_BIN"` 可复测原隔离 Codex 通道，同一组比较的两边须使用相同通道。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TMPDIR="$R/tmp"
python3 -SB qa_attention_gpu.py --port "$PORT" --suite all --thermal warm --decision scope --rotate 2 > "$R/original-scope.jsonl"
python3 -SB qa_attention_gpu.py --summarize "$R/original-scope.jsonl" > "$R/original-scope.json"
python3 -SB qa_attention_challenge.py --compare "$OLD" "$R/original-scope.jsonl" > "$R/original-diff.json"
python3 -SB qa_attention_gpu.py --port "$PORT" --suite challenge --thermal warm --decision action > "$R/challenge-action.jsonl"
python3 -SB qa_attention_gpu.py --port "$PORT" --suite challenge --thermal warm --decision scope --rotate 2 > "$R/challenge-scope.jsonl"
python3 -SB qa_attention_gpu.py --summarize "$R/challenge-action.jsonl" > "$R/challenge-action.json"
python3 -SB qa_attention_gpu.py --summarize "$R/challenge-scope.jsonl" > "$R/challenge-scope.json"
python3 -SB qa_attention_challenge.py --compare "$R/challenge-action.jsonl" "$R/challenge-scope.jsonl" > "$R/challenge-diff.json"
```

`--suite all` 仍为原 47 条输入共 188 行。`--suite challenge` 独立产生 22 条输入共 88 行。原八条条件题可用 `--suite holdout --arm selective` 单独观察。比较器核对每套原始回执的输入摘要、顺序、温度标记和执行器。它将无效回包、宿主视图变化和中央对照变化的样本列在 `excluded`，从变化计分中剔除，保留两边独立回执供检查。先排查这些异常，再逐项审查 `changes.false_positive`、`changes.missed`、`paired_checkpoints`、`missed_at` 和 `unexpected_at`。有新增漏报、授权或交接异常时保留关闭状态。内存回包仅验证协议与判读流程，改动对误报的实际影响须由独立双卡实测确认。
