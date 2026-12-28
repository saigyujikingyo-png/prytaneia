# 合成注意力短判的双卡复验

[实验入口](../../qa_attention_gpu.py)只接受[内置回放](attention-lab.md)。没有后台常驻、员工入口、账户、凭据或业务写入。默认不发起推理。模型只能建议内部核实，原中央对照仍使用独立的临时目录和内存收件箱。

## 复现

在隔离的 Prytaneia 源码副本根目录执行。保留全部根目录 Python 源文件，合成宿主也要导入原有的 `test_office_workflow.py`、`test_office_reminders.py` 及其依赖。每次使用新的私有输出目录。先执行下列纯离线检查。

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TMPDIR="$R/tmp"
python3 -SB -m unittest test_attention_gpu
python3 -SB qa_attention_gpu.py --arm structured --case S07 > "$R/structured.jsonl"
python3 -SB qa_attention_gpu.py --summarize "$R/structured.jsonl"
```

[协议测试](../../test_attention_gpu.py)用内存字节流检查原 HTTP 和 SSE 解析逻辑。它不会启动 Codex、打开模型连接或测量双卡。

双卡复验使用已由原实验控制器持锁启动、验证并独占的 [#36 A 配置](glimmer-cache-lab.md)。要求 Glimmer 1.5 TP2、BF16 KV 8192、eager、关闭 APC 与自定义归约。引擎版本、快照及启动参数用控制器的启动回执核实。客户端只检查同一连接上的唯一模型修订、每帧所属模型和流编号。如果服务报告非零缓存命中，该次作废。未报告缓存用量时保留空值。仅凭服务名不能证明底层权重或参数。以下 `PORT` 为该隔离服务器的本机端口，客户端始终连接 `127.0.0.1`。

```sh
python3 -SB qa_attention_gpu.py --port "$PORT" --suite holdout --case H09 --arm selective --thermal unknown > "$R/check.jsonl"
python3 -SB qa_attention_gpu.py --summarize "$R/check.jsonl" > "$R/check.json"
```

先复核唯一短判的 `states.returned`、用量和 `transport_failures`。失败时核查原回执，禁止自动重发。确认服务已预热后，使用新的合成宿主比较三组和结构化消融。

```sh
python3 -SB qa_attention_gpu.py --port "$PORT" --suite all --thermal warm > "$R/direct.jsonl"
python3 -SB qa_attention_gpu.py --summarize "$R/direct.jsonl" > "$R/direct.json"
```

### 通过原 Codex 回合执行

在同一隔离测试机上准备[原运行器](codex.md)要求的 Linux x86-64 Codex 0.171.0 独立可执行文件、系统 Python、prlimit、支持用户命名空间的 Bubblewrap。`CODEX_BIN` 为该二进制绝对路径。原 [office_codex_runtime.py](../../office_codex_runtime.py)负责摘要和隔离校验，独立挂载 [office_codex_relay.py](../../office_codex_relay.py)。不接受 npm 启动脚本。缺少这些条件时单列为未测，程序不会回退到直连。

```sh
python3 -SB qa_attention_gpu.py --port "$PORT" --codex "$CODEX_BIN" --suite all --thermal warm --rotate 2 > "$R/codex.jsonl"
python3 -SB qa_attention_gpu.py --summarize "$R/codex.jsonl" > "$R/codex.json"
```

[原 Codex 控制器](../../office_codex.py)的 `Turn` 和 `drive` 处理一次临时线程。宿主固定安排一次 `hestia_read`，逐项核对返回依据之后才准许一次 Glimmer 生成。工具选择使用宿主编号，不消耗模型调用。须取回对应完成回执并验证进程正常退出。直连与 Codex 两条路径使用相同的模型请求。Codex 子进程不接收原文、收件人或模型答复。

## 计量及判读

- `--suite dev|holdout|day|all` 分别有 30、16、1、47 条输入。可用 `--case H09 --case H10` 选取子集，或用 `--arm rules|all|structured|selective` 单跑一组。默认四组轮换，全套 188 行。两个推理组相隔两位，`--rotate 0` 到 `3` 变更起始次序。D01 固定种子 3709，十名合成员工连续 41 次到达，单列于 `day`，不计入分类或增量发现。十路真实前台并发须另测。
- 已获准资料只投影到本轮临时编号、相对日期或正式日期、单位、数量、条件和排产说明。物料编码在本轮等值映射，排除显示名、任务编号和需求备注。短判沿用[原指令、闭合语法和证据复核](../../office_attention_cycle.py)。本实验限一次生成，禁用 ACT、THINK、RECALL 及续轮。模型与 Codex 都收不到分组、场景号、故障、未来输入或答案。规则已算出的缺口、单位冲突不计为模型发现。
- `calls` 保留单调时钟纳秒、请求和流摘要、用量及有限动作码。不会记录模型正文、源字段、完整提示、端口或文件路径。每次仅一次 POST。先用原连接校验模型，完整写出后计入 `model_requests`。写出中断单列 `partial_writes`，它可能已经到达服务。`confirmed_streams` 要有匹配的响应流。丢失、超时、无效选项、未发出、取消与主动沉默分别统计。用量不全时 `tokens` 为空，已知部分保留在 `measured_prompt` 和 `measured_completion`。没有发出的组用量为零。S30 在适配器返回后由宿主模拟回包丢失，传输成功和宿主 UNKNOWN 可以同时出现。
- `measurements` 按组，`family_measurements` 按组和家族，`thermal_measurements` 按启动状态统计。`--thermal` 由实验方注明，默认 unknown。cold 只标记新启动服务的第一个 POST，其余归入 after_first。已有预热回执才填 warm。不同启动、重复和执行器分别存档。仅对成功请求按最近秩统计 p50、p95、p99。`first_text_ms` 从开始 POST 到首个非空白正文，`post_to_done_ms` 至流结束，`turn_ms` 包括预检与可选的 Codex 进程。`all_attempts_ms` 包含失败回调。后端流关闭不能证明物理资源已释放。GPU 忙秒、释放时刻和前台延迟保留空值，需另附硬件和真实并发采样。
- 只在 `--summarize` 中读取原判题键。核对全套次序、输入摘要、账本回调、流号范围及用量后调用[原评审器](../../qa_attention_review.py)。不同运行不得拼接。用 `cases` 逐项审查漏报与越权回归，`families` 核对风险、提前量、建议和中央资格，`selective_vs.structured` 检查模型额外发现，`selective_vs.all` 在同一输入上检查新增漏报与调用差额。差额按选择性减对照组计算。先查 `central_differences`、`missing_injections` 和 `transport_failures`。未触发的注入、无效调用或漏报不能用平均延迟抵消。任何门槛未满足时保留关闭状态。
- 退出后不再有新准入。停止实验服务、回读双卡空闲及原任务隔离状态仍由原实验控制器完成。不得将离线模拟或客户端连接结束记作物理释放。
