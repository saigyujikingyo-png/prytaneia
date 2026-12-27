# Hestia 双卡 Glimmer 1.5 与 Codex 部署交接

2026-12-26 · 接续 #24（a5e69f0）。本页定义待执行实验。未加载权重，未切换默认模型，没有 Glimmer 实测结果。

> 本页保留最初任务书。现已停用 Gemma 的新任务入口，推理失败不自动切换模型。请按 [Glimmer 运行说明](glimmer.md)启动，参见[本机实验、失败记录与分阶段复现](glimmer15-lab.md)。

## 交给现场 Codex 的任务

在 Hestia 双 RTX PRO 4000 Blackwell 24 GB 上，用 vLLM 将一份 Meta NVFP4 模型切到两卡，验证十名员工的办公协调、跨轮压缩与恢复。复用开源 Codex 的会话循环，继续由 Prytaneia 持有身份、事实、版本、审批和回执。先交付可复跑实现与实测，再决定是否替换 Gemma。只跑合成数据和本机回环服务。

1. 从本 PR 的 head 开实现分支。读 [双卡复现](tp2-run.md)、[现有成绩](tp2-results.md)、[语义回归](model-regression.md)、[切换规则](model-switch.md)。无现场 GPU 时先完成适配、离线测试和运行脚本，注明等待现场执行的命令。
2. 核对两卡空闲、P2P、驱动、磁盘和进程归属。使用仓库外的新私有目录及独立环境。记录 GPU 型号、可见 MiB、vLLM/CUDA/FlashInfer/Codex 版本和提交。禁止停掉非本次启动的服务。原锁、原模型和默认入口保持可恢复。
3. 对主模型和可选草稿模型分别锁定上游 40 位 revision、模板、分片尺寸与 SHA-256。按现有 [快照清单](../../hardware/office-tp2.json) 和验收程序加候选，重验索引及量化张量。不要关闭校验、运行远程模型代码或把权重放入 Git。若原 vLLM 不支持，单独锁定可复现版本并说明差异。
4. 在 `office_models.py` 和现有测试白名单增加独立候选配置，核实 `inference.py` 的流式解析、超时和截断处理。保持既有 Gemma 配置及原评分规则，单独输出新结果。最终提交适配 diff、锁文件、复现命令和脱敏报告。

## 参数与启动顺序

| 项目 | 目标 |
|---|---|
| 模型 | `meta-models/Muse-Glimmer-1.5-30B-NVFP4`，文本路径，TP=2，单队列 |
| 服务 | 新的空闲回环端口，例如 `127.0.0.1:18511`，最多 10 条活跃序列 |
| KV | 先用 BF16 对照，随后试 `nvfp4_swa_fp8`，从引擎日志核实全局 NVFP4 和滑窗 FP8 |
| 草稿 | 默认关闭。另测 `meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant` 的 DFlash-2 |
| 会话 | 294,912 tokens 总窗口，258,000 tokens 触发压缩，预留 36,912 tokens |
| 业务 | 先 low，复杂协调另列 medium。温度 0、输出上限 384 的历史组单列，记录推理占用和截断 |

先按 tp2-run 复跑 Gemma。在完成快照校验后，以下是 Glimmer 8K 冒烟的参数起点。按锁定版本检查帮助和解析器注册，保留最终实际命令。快照目录只读。

```bash
: "${SNAP:?verified Glimmer main snapshot}"
vllm serve "$SNAP" --host 127.0.0.1 --port 18511 \
  --served-model-name hestia-glimmer15 --tensor-parallel-size 2 \
  --max-model-len 8192 --max-num-seqs 10 --kv-cache-dtype auto \
  --enforce-eager --no-enable-prefix-caching
```

确认实际 KV 精度与权重加载、模板和结束标记。工具组按版本启用 `muse_glimmer` reasoning / tool-call 解析器及自动工具选择。依次只改变一项，先切混合 KV，再按 32K、128K、262144、294912 提升总长。每档先 1 路后 10 路，记录可用 KV 块和抢占。分开测试 DFlash-2 关闭与启用，核实草稿模型同样在本地、TP 支持、接受长度及真实吞吐。若不兼容，保留无草稿结果。不要把显存推算当成十路容量承诺。

## 复用 Codex

隔离测试账号、工作目录、会话存储与 CODEX_HOME。固定开源 Codex 版本，优先直接用 CLI 或 app-server。仅在长窗口服务通过后加载以下候选配置。禁止云端回退；检查实际出站目标、模型名和压缩请求。

```toml
model = "hestia-glimmer15"
model_provider = "hestia"
model_context_window = 294912
model_auto_compact_token_limit = 258000
model_reasoning_effort = "low"

[model_providers.hestia]
name = "Hestia local"
base_url = "http://127.0.0.1:18511/v1"
wire_api = "responses"
```

- 258K 按十进制计。当前 Codex 窗口的 90% 为 265420（向下取整），允许此值。核对锁定版本和实际触发计数。按 Glimmer 分词器复核模板、工具结果及输出预算，限制单次大回包，防止跳过余量。记录估算偏差。
- 分别测原 `/v1/chat/completions` 与 Codex `/v1/responses`。验证 SSE 首段、推理与可见内容分离、工具参数、call_id 与结果回填、取消、超时、错误和重启续接。若直连不通，记录最小复现，再评估本地适配层。不得把普通聊天成功算作 Codex 通过。
- 仅暴露合成库的最小只读工具，禁用办公会话的任意 shell、写文件及外网。身份由后端注入，每次取证重新鉴权。撤权或版本变更时使相关会话上下文、摘要与可复用缓存失效，按当前可见事实重建。旧摘要不能恢复被撤销的内容。审批、发信和客户承诺均不交给模型。
- 用不同员工的唯一标记，构造接近阈值、越过阈值、跨两次自动压缩、重启恢复的长线程。逐轮记录上下文计数与压缩前后长度，验证最早目标、待办、最新版本、证据 ID 和未确认事项。压缩后撤权、切换员工、重新授权各测一次。核对本地压缩调用，禁止重复执行工具副作用。

## 实测与判定

| 组别 | 请求及核验 |
|---|---|
| 同口径 8K | Gemma 与 Glimmer 各跑 1/4/8/10 并发。按 tp2-run 运行 qa_model_loopback.py、qa_tp2_views.py、qa_tp2_capacity.py 及回放与评分。qa_model_regression.py 只分析已有回执。 |
| 业务准确性 | 对照 Gemma 结构化 149/192、证据对 71/72、缺证误填 21/72、草稿干扰 6/108。逐例检查 #86 发货不可代替到货、#31 报价有效期不可代替最早发货，以及销售仅收到交期复核提示。 |
| 十人办公 | 复跑 320 行清单 3 批各 10 份、2 槽与 10 槽。分别走直接推理和实际后端，记录真正进入引擎的并发及排队。混跑 9 短 1 长，再测 10 个独立长会话。不要把配置上限当作实际占用。 |
| 长窗口 | 长度含模板与输出余量。直接推理测试 256K 容量；Codex 路径预期在 258000 附近压缩，分别报告。观察首中尾取证、错单、漏报、长请求对短请求的影响。 |

每组记录版本、精度、并发、样本数、输入/推理/可见输出 tokens、首段与完成 p50/p95、请求/秒、输出 tokens/s、每卡峰值 MiB、错误、截断、重试、抢占和 OOM。分冷启动与预热后结果，保留失败分母。长会话先阶梯加压，出现 OOM 或反复抢占就停止升档，报告最后稳定档位。原始记录留在本机私有目录。

越权、泄露、重复执行、伪造审批或客户承诺任一出现即阻止切换。质量或延迟退化逐项解释。按“通过 / 失败 / 未运行”分别回报 TP2、混合 KV、DFlash、十人负载、Responses、压缩、恢复和权限测试。出错时退出本次测试进程、核对两卡释放，复核原配置与合成冒烟。保持原任务归属，未确认落账的任务进入 review，禁止批量重发。实验通过也不自动切换生产。

## 上游核对入口

[Meta 权重与量化](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4) · [启动说明](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B/blob/main/GETTING_STARTED.md) · [vLLM 配方](https://recipes.vllm.ai/meta-models/Muse-Glimmer-1.5-30B) · [Codex 配置](https://developers.openai.com/codex/config-reference/) · [压缩上限实现](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/openai_models.rs)
