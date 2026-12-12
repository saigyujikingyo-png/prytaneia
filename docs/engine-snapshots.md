# 改期发生时，GPU 从哪里继续算

销售正在等交期，采购同时核对数量。两人使用同一个本地 Qwen，各自读取有权限的事实。采购提交新的交期后，销售的推理需要换依据，采购的数量任务可以继续。这个版本让事实的提交和 vLLM 正在处理的请求直接相连。

```mermaid
sequenceDiagram
    participant Buyer as 采购调用方
    participant Store as 中央事实库
    participant S as vLLM 办公调度器
    participant GPU as 单卡 Qwen
    S->>GPU: 执行销售与采购请求，共用相同的公共前缀
    GPU-->>S: 前向完成，保留已计算整页的引用
    Buyer->>Store: 提交新交期
    Store-->>S: 旧销售请求的事实版本已过期
    S->>GPU: 在生成步之间撤回旧销售请求，采购继续
    S->>GPU: 新销售请求接过相同前缀的页，从变化页续算
    GPU-->>Store: 返回新答复，提交信箱时复查版本
```

### 两种上下文

SQLite 保存工单事实、来源、可见范围、订阅关系和信箱。员工提交的新信息经事务提交后，只唤醒订阅对应工单、主题和可见范围的任务。如果提交落在一次 GPU 前向内部，该步可以执行完。中央在生成步之间读取变更信号，写入信箱前还会在事务中复核版本。员工可以留下等待采购确认的任务，关掉窗口，之后再取答复。已送达的旧答复通过一条带引用的更正更新。

显存保存模型计算过的前缀。单个所有者在线程内运行 vLLM，承接多个办公请求。调度器在模型执行返回并完成原生状态更新后，对完整 KV 页取得引用。新版本进入引擎时，按词元和块哈希从头逐页比对，直接将同一批物理页交给 vLLM 的原生分配器。相同工单内，不同任务可以借用公共部分，同一任务的改版还可以借用自己的未变私有部分。每个工单有独立的引擎缓存标识。输出在各自分支生成，确认过的业务结果经事务汇入中央。

例如，销售提示有 408 个词元，更改交期后前 331 个相同。每页 16 个，因此前 20 页的 320 个词元可复用，第 21 页重算。普通自动前缀缓存（APC）始终开启。办公调度器为仍有用途的前缀多持有一个物理引用，所有别名共用这一份引用。快照最多占四分之一的可用页且上限 256 页。撤回到新版接管之间有 30 秒的优先保留期。分配空间不足时可以提前让出。进程重启后由持久事实重新计算。

实现落在 vLLM V1 的调度、缓存查找、分配和模型返回路径。办公服务直接装载调度器子类，模型算子和实际页表管理沿用固定版本的 vLLM。[办公调度器](../office_scheduler.py) · [快照与物理引用](../office_kv.py) · [常驻推理循环](../office_resident.py) · [上游调度器 v0.18.0](https://github.com/vllm-project/vllm/blob/v0.18.0/vllm/v1/core/sched/scheduler.py)

### 单张 RTX PRO 4000 上的结果

Linux x86-64、Blackwell SM120、Qwen3-8B-NVFP4、vLLM 0.18.0。两组都使用单卡、同步调度、eager 模式和 APC。压力试验固定 128 个缓存页、每页 16 个词元。宿主侧合成订单分别触发两种改动。双窗口演示从真实 HTTP 请求提交 SQLite 更新。物理页与耗时试验直接在常驻模型的请求接口触发撤回，可以精确安排两个在途请求和中间竞争者。[锁定的模型和容器](../model-lock.json) · [逐组结果](../benchmarks/engine-snapshots.json)

| 原生模型返回后，核对改期请求的实际输入计算量 | 配对数 | vLLM 常规 APC | 办公快照 |
|---|---:|---:|---:|
| 没有其他工单挤占缓存 | 2 | 88 / 408 | 88 / 408 |
| 12 个其他请求使用普通缓存 | 2 | 408 / 408 | 88 / 408 |
| 12 个其他办公请求也持有快照 | 2 | 408 / 408 | 88 / 408 |

六组中，采购分支和新版销售分支均在页表中读到了原销售请求的同一组物理页编号。被撤回的旧请求后续完成的前向为零，采购继续用原请求返回数量 18。12 个竞争者自身的输入计算量在两臂均为 4,442 个词元。开发中的第一版在最后一种情况下也曾算满 408 个词元。这一反例促成了按物理页计费和改版优先保留。

另有一组冷启动对照，两位员工在同一调度步到达。两种实现都已经共用了 23 个物理页，合计均算 451 个输入词元。双身份实测中，已提交的改期触发了一次原生请求撤回，销售收到新日期，采购收到自己的数量。信箱答复、后续更正与数据库重开均通过。[物理页、全词表与双窗口复验程序](../verify_engine.py)

### 关闭观测后的耗时

独立运行原厂 `Scheduler` 和办公调度器，按原厂、办公、办公、原厂顺序各自新建模型进程。每场开始前清空前缀缓存。两组使用完全相同的合成输入，计时夹具的工单标识使改期输入长 410 个词元。从提交新版请求前开始计时，一直到同机 Python 宿主收到首个输出词元或完整答复。另记录从最初销售请求到最终答复的整场时间，含中间的排队工作。每种条件八组配对，共 32 场。各条件 8/8 对的贪心答复词元相同。[独立计时程序](../verify_engine_latency.py)

| 条件 · 各臂中位数 | 首词，原厂 / 办公 | 完整答复，原厂 / 办公 | 整场，原厂 / 办公 |
|---|---:|---:|---:|
| 无竞争 | 22.55 / 22.71 ms | 223.98 / 226.39 ms | 274.71 / 277.37 ms |
| 12 个办公请求在中间执行 | 28.74 / 21.89 ms | 229.07 / 225.47 ms | 769.08 / 769.57 ms |

有竞争时，八组的新版首词和完整答复均较快，逐对节省时间的中位数为 6.88 ms 和 3.33 ms。整场只有 4/8 组更快。受益的是更新后急着等答复的员工，整体吞吐需用更大负载单测。缓存页预算刻意收紧以制造驱逐，小样本只支持表中机器与负载。

![改期输入词元与两类调度条件下的首词毫秒数](assets/engine-snapshots.png)

### 数值复核

在较早公共事实、较晚公共事实、私有问题、切换工单四种输入上，各保存第一生成位置的完整 151,936 项 FP32 对数概率。办公热前缀与常规热 APC 在四组中逐字节相同，各自重用 96、352、384、0 个词元。用完全冷算作比较时，四组首选词元仍相同，其中两组的全词表字节有差异。最大归一化概率总变差出现在私有问题，约 0.00650。需要全词表比较时，应保留同一输入、同一缓存条件和各自的冷算参照。[独立数组复核程序](../tools/summarize_engine.py)

### 本机启动与重跑

从仓库根目录在 Linux 主机操作。交互入口预设销售与采购两个本地身份。Blackwell GPU、Docker 和 NVIDIA Container Toolkit 就绪后，执行以下命令。模型下载需要网络，基准使用的订单和提示均由仓库的合成夹具生成。

```sh
python3 blackwell.py fetch office-models/qwen3-8b-nvfp4
python3 blackwell.py check office-models/qwen3-8b-nvfp4
mkdir -p runs/engine
IMAGE=$(python3 -c 'import json; print(json.load(open("model-lock.json"))["vllm_image"])')
docker pull "$IMAGE"

run_office() {
  mode=$1
  shift
  docker run --rm --gpus device=0 --network "$mode" --shm-size=1g \
    -e HF_HUB_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -e VLLM_ENABLE_V1_MULTIPROCESSING=0 \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$PWD:/work:ro" -v "$PWD/office-models/qwen3-8b-nvfp4:/model:ro" \
    -v "$PWD/runs/engine:/data" -w /work --entrypoint python3 "$IMAGE" "$@"
}
```

启动服务并保持这个终端打开。在第二个终端按双身份夹具说明用 `office.py --port 8761` 和 `--port 8762` 操作。服务仅监听本机回环。当前引擎入口覆盖这一个锁定的纯文本、单卡全注意力模型。长期运行期间，权威事实与信箱保存在挂载的数据卷里。[双窗口操作](demo.md)

```sh
run_office host office.py serve --resident-model /model --data /data/live
```

退出上述服务后，在同一终端用空的输出目录逐项重跑。每个 GPU 实验独占一张卡。生成数组的对照会将四组完整首词分布存入输出目录，汇总程序另从这些原数组核对哈希和总变差。

```sh
run_office none verify_engine.py --model /model --out /data/control-01
run_office none verify_engine_latency.py --model /model --out /data/timing-01
run_office none tools/summarize_engine.py --controls /data/control-01 --timing /data/timing-01 --out /data/summary-01.json
python3 -m unittest -v test_engine test_office test_blackwell test_prefix
```
