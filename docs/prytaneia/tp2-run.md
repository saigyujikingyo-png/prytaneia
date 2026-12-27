# 在同一台 Hestia 上复核双卡推理

> 以下为三款模型的历史试验步骤。Gemma 已退役，只回放已有记录。当前模型的权重清单、环境、实测和新任务入口请见 [Glimmer 复现方法](glimmer15-lab.md)。

本流程只用公开合成输入。运行前确认两卡空闲，分配新的本机私有测试目录，用一个回环服务切分一份模型。不要把服务端口开放给办公网络。每次换模型先退出上一个服务，确认两个工作进程均释放显存。只加载文本路径，关闭显式思考，未接业务适配器、员工文件或模型仓库的 Python 代码。

## 依赖和权重

一次仅选 [清单](../../hardware/office-tp2.json) 中的一个 checkpoint。按给定的 40 位 revision 取公开仓库全部文件，包括配置与模板。独立物化到一个数据目录，缓存、符号链接和其他文件留在目录外。验收程序逐个重算字节数及 SHA-256，核 safetensors 索引、张量尺寸和所有分片的偏移覆盖。使用只读快照，确认启动期间没有其他写者。Hugging Face 的普通快照缓存可能含指向 blobs 的链接，不能直接拿缓存目录做本检查。

推理端使用带 Python 开发头文件的 Ubuntu x86_64、CPython 3.12、NVIDIA 驱动与 CUDA 13 运行库。推理和离线读者有各自的环境，两个锁只覆盖实测平台。推理端使用 [vLLM 对应提交](https://github.com/vllm-project/vllm/tree/632a43f680884de8777b8f5096853e1c6b9c6b40) 的 nightly。升级后需要重验模板、工具参数和量化支持。以下用 Bash，在仓库根执行。若直接从发布仓下载，下例将缓存复制到一处无链接的目录，请为缓存和快照各留出一份空间。若发布仓限制访问，请自行按其条款取得快照。

```bash
set -eu
umask 077
: "${R:?new test root outside Git}" "${SNAP:?materialized snapshot}"
MODEL=nvidia/Qwen3.8-27B-NVFP4
# MODEL=nvidia/Gemma-4-31B-IT-NVFP4
# MODEL=nvidia/Qwen4-35B-A3B-NVFP4
PORT=18501
mkdir -p "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp" PYTHONDONTWRITEBYTECODE=1
uv venv --python 3.12 "$R/engine"
uv venv --python 3.12 "$R/reader"
for pair in engine:linux reader:reader; do
  py="$R/${pair%:*}/bin/python"
  uv pip install --python "$py" --require-hashes --only-binary :all: -r "hardware/office-tp2-${pair#*:}.lock"
  uv pip check --python "$py"
done
# 可选。若已有独立快照就跳过这一段。
if [[ ! -e $SNAP ]]; then
  HF_HOME="$R/hub" "$R/reader/bin/python" -IB - "$MODEL" "$SNAP" <<'PY'
from pathlib import Path
from huggingface_hub import snapshot_download
import json, shutil, sys
model, out = sys.argv[1], Path(sys.argv[2])
spec = json.loads(Path("hardware/office-tp2.json").read_text())[model]
cache = Path(snapshot_download(repo_id=model, revision=spec["revision"], token=False))
out.mkdir(mode=0o700, parents=True)
for name in spec["files"]:
    if Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError("invalid relative file")
    dest = out / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    with (cache / name).open("rb") as src, dest.open("xb") as dst:
        shutil.copyfileobj(src, dst, 4 << 20)
PY
fi
python3 -SB qa_tp2_snapshot.py --checkpoint "$MODEL" --snapshot "$SNAP" >"$R/snapshot.json"
python3 -SB qa_model_workload.py export --out "$R/requests.jsonl"
python3 -SB qa_tp2_notes.py --out "$R/notes.jsonl"
sha256sum "$R"/*.jsonl
```

`requests.jsonl` 为 192 条，SHA-256 为 `2e46b2ccd9583b8fa9aa586fc09342021c6a4bf26aa7689163ae5dc297ea29f3`。`notes.jsonl` 为 72 条，SHA-256 为 `6e2ad5e70958fd8b0e15e05d7496f98b0a94741c366a064477b918804f871a9d`。仅把导出的消息用于推理。模型端无需两份导出器内的预期答案。

## 启动单个服务

```bash
export CUDA_VISIBLE_DEVICES=0,1 CUDA_DEVICE_ORDER=PCI_BUS_ID
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false
export GLOO_SOCKET_IFNAME=lo NCCL_SOCKET_IFNAME=lo NCCL_IB_DISABLE=1 VLLM_HOST_IP=127.0.0.1
export HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
export VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1
export HF_HOME="$R/hf" VLLM_CACHE_ROOT="$R/vllm-cache" VLLM_CONFIG_ROOT="$R/vllm-config"
budget=0.88
if [[ $MODEL == nvidia/Gemma-4-31B-IT-NVFP4 ]]; then budget=0.92; fi
extra=()
if [[ $MODEL == nvidia/Qwen4-35B-A3B-NVFP4 ]]; then
  tok="$SNAP/tokenizer-compat"
  extra=(--tokenizer "$tok" --tokenizer-mode hf --chat-template "$tok/chat_template.jinja")
fi
"$R/engine/bin/python" -IB -m vllm.entrypoints.openai.api_server \
  --model "$SNAP" --served-model-name "$MODEL" --host 127.0.0.1 --port "$PORT" \
  --tensor-parallel-size 2 --dtype bfloat16 --kv-cache-dtype bfloat16 \
  --max-model-len 8192 --max-num-batched-tokens 8192 --max-num-seqs 10 \
  --enforce-eager --gpu-memory-utilization "$budget" --seed 0 --language-model-only \
  --disable-prefix-caching --disable-custom-all-reduce --shutdown-timeout 40 \
  --disable-uvicorn-access-log --disable-log-requests "${extra[@]}"
```

## 测量和交叉核对

另开终端，沿用同一个 R、SNAP、PORT、MODEL 和临时目录。首先检查服务日志中两个 TP worker 和绑定的模型名。每组开始前发一条不计分、无资料的简短合成请求预热。短题、自由提取加办公撤权、结构化提取加长表分别在新进程上执行。各组保留服务日志、启动至 ready 时间、显卡采样、应用前后的 `/metrics`、子进程退出状态与结束时空闲显存。清单的模型名和响应名相同只能说明声明一致，仍需核查加载路径、worker 和预先验过的文件。

同机有独立服务时，确认回环端口归属。以下命令每组只执行一次。如遇未知响应，先看已写入的 `attempts.jsonl`，不覆盖目录、不重发该请求。

**第一组**  按固定顺序，分别用 1、4、8、10 个客户端访问同一实例。

```bash
set -eu
mkdir "$R/short"
for k in 1 4 8 10; do
  python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
    --prompts "$R/requests.jsonl" --measure-tokens --concurrency "$k" --out "$R/short/c$k"
done
```

**第二组**  测量自由提取，随后在真实本地办公服务里撤销一个访问权、取消另一项任务。此项会生成并传输 250 MiB 的合成私有草稿，预留磁盘空间。

```bash
python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
  --panel notes --prompts "$R/notes.jsonl" --measure-tokens --concurrency 10 --out "$R/free"
python3 -SB qa_tp2_office.py --checkpoint "$MODEL" --port "$PORT" --out "$R/business"
```

**第三组**  在另一轮中对完全相同的材料启用结构化输出。语法只规定两项可为空的证据对，不提供候选值。长表有三批，每批十个独立请求，同时放行。容量测试通过本机推理客户端直连服务，办公权限与收件测试另计。

```bash
python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
  --panel notes --notes-schema --prompts "$R/notes.jsonl" --measure-tokens \
  --concurrency 10 --out "$R/typed"
python3 -SB qa_tp2_capacity.py --checkpoint "$MODEL" --port "$PORT" --out "$R/capacity"
```

**离线读者**  在控制机上准备对应版本的原分词器和模板。读者核对每条有用量回执的实际输入词元摘要，拒绝重复请求 ID、改字、改序或错配的终态。按客户端收到第一段非空内容和读到完整回答分别计时。长表 30 次取数需另核位置和五位编号。各项均不读取生产数据。

```bash
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 TOKENIZERS_PARALLELISM=false
readcmd=("$R/reader/bin/python" -B qa_tp2_results.py --checkpoint "$MODEL" --snapshot "$SNAP")
"${readcmd[@]}" --run "$R/short" --out "$R/short.json"
"${readcmd[@]}" --notes --run "$R/free" --out "$R/free.json"
"${readcmd[@]}" --notes-schema --run "$R/typed" --out "$R/typed.json"
"${readcmd[@]}" --capacity --run "$R/capacity" --out "$R/capacity.json"
```

若一次完整批次已有逐笔终态但其中一条为 `unknown`，第一组可用 `--prior-log` 和 `--prior-sha256` 明确指定前次已关闭的同一并发档日志，仍用一份全量无答案输入，在新目录只发未派发的后缀。此前日志必须完整覆盖从开头起的若干整批，含有未知项的那批必须是它的最后一批。读者用 `--earlier` 指向早期那一组的父目录，保留所有缺失和两段时长。单有意图且没有终态的中断不能由此入口重试。完整返回的 JSON 格式不符也计失败。

## 两个补充对照

观察到首款模型有格式合格、依据缺失的例子和长表并发等待后，增加一轮独立测试。它保留前述三组的原数据。每个模型都采用相同的补充输入，不能把它算作未见过的新案例。

1. [候选取值](../../qa_tp2_options.py)只扫描本题可见团队记录里的完整日期或整数数量，包括失效的字面值。每个选项指向笔记 ID 和原文值。模型只返回两个编号，0 表示缺失，编号指向数量 0 时仍然有证据。拒绝越界编号、布尔值、非整型及错误的字段数。回查原值消除了自由改写数字的空间，错误选择仍可能发生。这是一次更改任务表达方式和输出格式的探索，无 JSON 语法约束。
2. 长表仍然每批同时提交十份，客户端同时只允许两个推理调用。候选、令牌窗口和服务的最大序列数不变。比较两组的 `queued_to_first_ns` 和 `queued_to_complete_ns` 时把等待准入算进去，区分受理和返回。此处仅在测试客户端限流，没有改变生产调度。

```bash
python3 -SB qa_tp2_options.py --out "$R/options.jsonl"
python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
  --panel options --prompts "$R/options.jsonl" --measure-tokens --concurrency 10 --out "$R/options"
python3 -SB qa_tp2_capacity.py --checkpoint "$MODEL" --port "$PORT" --slots 2 --out "$R/two"
"${readcmd[@]}" --options --run "$R/options" --out "$R/options.json"
"${readcmd[@]}" --capacity-two --run "$R/two" --out "$R/two.json"
```

## 同一任务的格式和缺证对照

在独立服务进程上执行 `structured`，它沿用原来全部 192 个提示。其他参数相同，只增加 [JSON Schema](../../qa_model_loopback.py) 约束。它只规定键、动作枚举、引用数组的类型与最大长度、差值的类型。不能保证引用真实、差值正确或动作与差值相容。原评分继续适用。自由回答另列 `fence_diagnostic`，只在全文恰有一个以小写 json 标注的 Markdown 围栏时去掉这一层，保留内部值及缺失记录。没有按补充分改变严格分数。

```bash
python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
  --prompts "$R/requests.jsonl" --measure-tokens --concurrency 10 \
  --comparison-schema --out "$R/structured"
"${readcmd[@]}" --comparison-schema --run "$R/structured" --out "$R/structured.json"
```

[独立视图](../../qa_tp2_views.py)增加 12 个合成场景。每个场景三种提问语言、两种私人草稿和三种可见材料，共 216 次。两次正式记录给出的数值与来源 ID 有变化，一次省去供给证据。底稿修改前后，可见正式记录顺序、问法、角色和工位逐一相同。这里检验送入模型的材料变化，撤权本身由前面的办公服务试验覆盖。

再做一次探索，只在问题末尾增加固定的一句缺证说明，强调必须匹配当前订单、物料和字段，其他可能的日期或数字不能填入。两组分别使用新的服务进程，同一组结构化输出。两次使用同一批情境，按同一业务条件配对，不增加独立样本数。下面的导出只在控制机执行。将两个 JSONL 传到模型机对应测试目录即可。

```bash
python3 -SB qa_tp2_views.py --out "$R/views.jsonl"
python3 -SB qa_tp2_views.py --clarify --out "$R/clarified.jsonl"
sha256sum "$R/views.jsonl" "$R/clarified.jsonl"
```

第一组文件 SHA-256 是 `b8dfcf9d00f5e5481057fa0d7e0b3c3d551e6830dd325da5def41ba999eb708b`，第二组是 `891dcb0e27960f03fc818eb3fa60144c8a5e48603ef07715fc76985c0b4d6772`。对每一组选择对应名字后执行一次。

```bash
arm=views
# arm=clarified
python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
  --panel "$arm" --notes-schema --prompts "$R/$arm.jsonl" \
  --measure-tokens --concurrency 10 --out "$R/$arm"
"${readcmd[@]}" "--$arm" --run "$R/$arm" --out "$R/$arm.json"
```

## 同一批编号题的输出约束

保持前面生成的 `options.jsonl` 和原模板。各模型重启一次独立服务，只把返回形状限制为两个整数。这个约束没有给每道题设置上下界，收到以后必须再按本题候选表查验两个编号。保留未加约束的原始数据及两组实际输入词元摘要。

```bash
python3 -SB qa_model_loopback.py --checkpoint "$MODEL" --port "$PORT" \
  --panel options --prompts "$R/options.jsonl" --measure-tokens --concurrency 10 \
  --options-schema --out "$R/choices"
"${readcmd[@]}" --options-schema --run "$R/choices" --out "$R/choices.json"
```

## 不使用 GPU 复算结果

在仓库根使用读者环境，只需对应版本的三个分词文件和已公布的合成回执。Qwen4 用原目录下的 `tokenizer-compat/`。其余直接用模型根。三份文件是 `tokenizer.json`、`tokenizer_config.json` 和 `chat_template.jinja`。没有权重也可以执行。第一个示例使用 Qwen3.8，将 `name`、`MODEL` 和 `SNAP` 一起换成另一模型即可。

```bash
name=qwen3.8-27b
# name=gemma4-31b
# name=qwen4-35b-a3b
base=benchmarks/office-tp2
(cd "$base" && sha256sum --check SHA256SUMS)
"$R/reader/bin/python" -B qa_tp2_replay.py --checkpoint "$MODEL" \
  --snapshot "$SNAP" --receipts "$base/$name.zip" --out "$R/$name.json"
cmp "$base/$name.json" "$R/$name.json"
mkdir "$R/$name-choice"
python3 -IB -m zipfile -e "$base/choices.zip" "$R/$name-choice"
"$R/reader/bin/python" -B qa_tp2_results.py --checkpoint "$MODEL" \
  --snapshot "$SNAP" --options-schema --run "$R/$name-choice/$name" \
  --out "$R/$name-score.json"
cmp "$R/$name-choice/$name/score.json" "$R/$name-score.json"
```

逐项复核每批意图、时长、文本摘要、用量、模型名、修订和实际分词摘要。按本次 vLLM 服务的原消息模板，将系统与用户的字符串各表示为一个文本块。被取消的两个客户端没有完整模型回答，不进入逐词元分母。财务的独立回执核实际终态与原值摘要，未用档案重建整套运行中的办公数据库。GPU 用量和进程证据在[实测说明](tp2-results.md)中另列。原始机器日志、进程路径及私有连接信息不入库。


### 复核错报和漏报

在核对上述清单和逐题成绩后，可用标准库从合成回执再算两张混淆矩阵。每行依次打印模型、任务、是否确有冲突、识别为冲突的条数、识别为无冲突的条数及接口拒收条数。编号题从所选原值按固定规则推断结果。

```bash
python3 -SB - <<'PY'
from collections import Counter
import json
from zipfile import ZipFile
import qa_model_workload as tasks
from qa_tp2_notes import consequence, read_fields
from qa_tp2_options import panel, resolve

def classify(facts, kind):
    return consequence(facts, kind)["state"] == "conflict"

for name in ("qwen3.8-27b", "gemma4-31b", "qwen4-35b-a3b"):
    counts = Counter()
    with ZipFile(f"benchmarks/office-tp2/{name}.zip") as z:
        tasks_out = json.loads(z.read("structured/returns.json"))["rows"]
    for (item, truth, _), out in zip(tasks.panel(), tasks_out, strict=True):
        assert item["id"] == out["id"]
        text = out["text"]
        ok = tasks.grade(text, truth)["format"]
        answer = (json.loads(text)["action"] == "coordinate") if ok else None
        counts["tasks", truth["action"] == "coordinate", answer] += 1
    with ZipFile("benchmarks/office-tp2/choices.zip") as z:
        picks = json.loads(z.read(f"{name}/returns.json"))["rows"]
    for (item, truth, meta), out in zip(panel(), picks, strict=True):
        assert item["id"] == out["id"]
        fields = read_fields(resolve(out["text"], meta["options"]))
        answer = classify(fields, meta["kind"]) if fields else None
        counts["picks", classify(truth, meta["kind"]), answer] += 1
    for group in ("tasks", "picks"):
        for truth in (True, False):
            print(name, group, truth, *(counts[group, truth, k] for k in (True, False, None)))
PY
```
