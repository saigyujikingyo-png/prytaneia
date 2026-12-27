# Hestia 试用 Muse Glimmer 1.5 30B NVFP4

Hestia 由 [Codex 0.171.0](codex.md) 管理一轮任务。启用 `--harness codex`、核准的 `--codex-bin` 和 `--http-synthetic-only` 后，默认向本机 [Glimmer 的固定快照](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4/tree/10be8b0abc62ea899ac715f7d9ad29517b203604) 取推理结果，也可明确写 `--model glimmer`。普通启动仍用 `reference`。供合成文本试验，权限、库存和正式日期由后端核定。模型无审批和发送权。

[实测与复现方法](glimmer15-lab.md)涵盖业务题、混合精度缓存、DFlash、十工位、权限与恢复。日常开发使用本页的 8K 窗口、BF16 缓存和单模型配置。更长窗口、草稿模型和原生工具协议仍只在独立实验中启用。

## 运行边界

- [文件清单](../../hardware/glimmer15-nvfp4.lock.json)锁定 18 份文件、5 个权重分片、2,778 个张量。启动前检查完整版本、文件长度、摘要、索引与张量偏移。缺件、软链接、文件多出或变动都会中止加载。模型仓的 Python 代码不参与执行。
- 原来的 vLLM 构建缺少该版本的压缩词嵌入加载逻辑。只在新环境替换一个 [vLLM 构建](../../hardware/glimmer15-vllm.lock)，另 199 个包沿用原有校验值。见[上游合入记录](https://github.com/vllm-project/vllm/pull/75696)。本配置要求的版本为 `0.36.0rc1.dev463+gdb427dc2d`。启动器检查包版本，安装过程另校验包摘要。
- [服务启动器](../../office_models.py)使用双卡 TP=2、BF16 KV 缓存、8,192 词元上下文、每轮最多 384 个新词元、最多 10 个并行序列。限制为本机回环，关闭前缀缓存、远程模型加载与用量上报。不加载视觉编码器。10 个并行序列是配置上限。
- 使用官方对话模板。以空的 assistant 消息续写面向用户的最终答复，避免让接收者标记占用结构化输出的首个位置。用 low 档，关闭隐式的当日日期。输入材料按 JSON 转义。检查请求前的模型版本、同一连接、流标识和结束标记。一次只接受一路候选。索引类型异常、并列候选、空白答复、控制标记、额外工具或混入内部推理的文本均留待复核。
- [Hestia 的本地工具](../../office_codex.py)只受理本轮可读证据的编号和同单位的求和。模型输出的 JSON 还需经过后端校验和现权复查。当前不确定的尝试按原规则转人工复核，保留原依据和回执，禁止自动重发。

主模型索引的 `total_size` 为 17,401,429,896 字节，包含各分片开头的 8 字节长度和 JSON 头，共 343,496 字节。张量数据为 17,401,086,400 字节。由清单显式固定这两项，读取时分别核对完整分片大小与连续、无遗漏的张量区间。草稿模型和 Gemma 仍按张量净字节校验。

## 复现

从仓库根目录执行，使用 Linux x86-64、Python 3.12 与独立的私有目录。`R`、`SNAP` 均用仓库外的绝对路径。按[双卡下载方法](tp2-run.md)取得公开文件，下载段的 `MODEL` 改为 `meta-models/Muse-Glimmer-1.5-30B-NVFP4`，清单改为 `hardware/glimmer15-nvfp4.lock.json`。只按清单复制实际文件，保留原 Gemma 目录。下载后转为离线校验，禁止并行写入快照。

```bash
set -eu
umask 077
: "${R:?new private test root}" "${SNAP:?materialized Glimmer snapshot}"
mkdir -p "$R/tmp"
export TMPDIR="$R/tmp" XDG_CACHE_HOME="$R/cache" HF_HOME="$R/hub"
grep -v '^vllm @ ' hardware/office-tp2-linux.lock >"$R/engine.lock"
cat hardware/glimmer15-vllm.lock >>"$R/engine.lock"
uv venv --python 3.12 "$R/engine"
PY="$R/engine/bin/python"
uv pip install --python "$PY" --require-hashes --only-binary :all: -r "$R/engine.lock"
uv pip check --python "$PY"

PORT=18511
export PYTHONNOUSERSITE=1 HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 VLLM_NO_USAGE_STATS=1
CUDA_VISIBLE_DEVICES="" "$PY" -B qa_glimmer_template.py --weights "$SNAP" --out "$R/template"
cmp "$R/template/result.json" benchmarks/glimmer-template.json
"$PY" -SB office_models.py --profile glimmer --weights "$SNAP" --port "$PORT" >"$R/verified.json"
```

[模板检查](../../qa_glimmer_template.py)只复制已校验的元数据并在 CPU 编译 7 种约束。6 个合法与 9 个违规样例逐个核验。13 组共 1,740 次输入含 798 份不同的消息，最长 3,796 个词元。模板结果只说明请求、格式和容量，判断质量另测。

按宿主的双卡互斥约定确认两卡空闲并取得使用权。检查端口可用后，启动一个前台服务，保留本地日志。启动器首行会输出再次读取的文件摘要，另核对服务进程、显卡占用及 `/v1/models`。客户端仅凭模型名无法证明服务使用了正确权重。

```bash
CUDA_VISIBLE_DEVICES=0,1 "$PY" -SB office_models.py --profile glimmer \
  --weights "$SNAP" --port "$PORT" --serve-synthetic >"$R/server.log" 2>&1
```

另一终端沿用 `PORT`、`R`。装有核准的 Codex、Bubblewrap 和用户命名空间的主机可跑第二条。两条都创建独立合成库，测试不同岗位的两份文件、撤权与另一位员工的访问。另见 [Codex 的独立测试与启动方式](codex.md)。

```bash
python3 -SB qa_profile.py --profile glimmer --port "$PORT" --out "$R/direct"
python3 -SB qa_profile.py --profile glimmer --port "$PORT" --codex-bin "$CODEX_BIN" --out "$R/codex"
```

### 与历史 Gemma 配对

[逐题测试](../../qa_glimmer.py)只用[历史对照题](model-regression.md)，不接收用户文档或任意模型地址。每波发送前先写入题号和顺序。保留原始返回的摘要、输入词元指纹、计时和未答原因。直接推理评测与 Codex 工具联调分开。

```bash
python3 -SB qa_glimmer.py collect --port "$PORT" --out "$R/run" >"$R/run.sha256"
python3 -SB qa_glimmer.py score --receipts "$R/run/receipts.jsonl" \
  --sha256 "$(cat "$R/run.sha256")" --out "$R/score"
```

保留独立的采集摘要。异常中断后原目录不可续写，残缺数据不能作为完整成绩。按题目、答复 ID、内容摘要、模板及顺序核验。结果目录里的 `summary.json` 区分全对、内容错误、格式无效、未作答和未知。`rows.jsonl` 逐项对应。存在未知请求的组会标记 `prompt_tokens_verified=false`，整组输入无法完整复核。延迟按实际收到回答的请求统计，另列排队时间。多组重复相同材料，不能把全部请求当成独立订单。

## 回退

停收新任务，收尾或保留未决尝试。退出服务并确认显存释放。使用同版后端和同一份账本，选 `--model off` 并去掉 Codex、HTTP 和权重参数，继续处理文件、审批和正式字段。重新启用前复核 Glimmer 的引擎、进程、快照、回环端口和合成冒烟。Gemma 启动器及 `--model gemma` 已停用，不会自动换模型或重复执行。旧答复继续按版本和现权读取，符合条件的待办由本人[确认交接](model-switch.md)。无需迁移数据库。
