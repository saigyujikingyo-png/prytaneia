# Gemma 历史基线（已退役）

> **历史记录。** 下文的运行方式只对应 2026-12-20 的版本。现行本地合成服务请用 [Glimmer](glimmer.md)。旧启动器、验证命令与 `--model gemma` 会在启动前退出。保留原快照、原答复标识、原始评测和回执。待办按[交接规则](model-switch.md)处理。推理停用时用 `--model off`。

[三款模型的同机对照](tp2-results.md)显示，Gemma 在十人档的 60 条应协调请求中识别出 56 条，4 条未按格式回答。它还对 26 条无需协调的请求报警。缩窄为选取两个候选编号后，另一组有 71/72 条同时取对。保留员工复核与权限检查。不能由自由文本自动发出冲突通知、批准文件或向客户承诺。Qwen3.8 和 Qwen4 保留作历史对照，出错时不会自动接管任务。

## 运行约定

| 项目 | 当前配置 |
| --- | --- |
| 版本 | [nvidia/Gemma-4-31B-IT-NVFP4](https://huggingface.co/nvidia/Gemma-4-31B-IT-NVFP4/tree/4135a98a9b728a548947683219633b25682223ac) 的 `4135a98a9b728a548947683219633b25682223ac` |
| 版本核对 | [本地启动器](../../office_gemma.py)固定[权重清单](../../hardware/office-tp2.json)中的 Gemma 项，校验 15 个文件和 1,728 个张量的索引与分片 |
| 推理端 | [固定依赖](../../hardware/office-tp2-linux.lock)中的 vLLM `0.36.0rc1.dev428+g632a43f68`，TP=2，显存预算 0.92，BF16 计算与 KV，文本模式，关闭前缀缓存 |
| 调度 | 最大上下文 8,192 词元，批次上限 8,192 词元，最多 10 条序列。后端目前有两个工作线程。每次回复上限 384 词元 |
| 通信 | 后端和模型在同一台机器上，模型端点为 `http://127.0.0.1:端口/v1`。不开放局域网访问，不使用外部服务 |

实机日志估算 GPU KV 容量约 9,705 词元。十条序列是调度上限，十个员工同时使用长材料仍可能排队。长文档应先按权限、订单及版本选出相关材料。单文件上传限额和模型上下文是两个独立约束。本次未验证跨员工 KV 共享、图片或整份 PDF 识别。

## 用两份合成单据复核

下面复现直接推理的历史测试。Hestia 的[智能体执行测试](codex.md)沿用同一模型服务，给 `qa_gemma.py` 增加 `--codex-bin` 参数即可。两种方式分别记录执行标识和验收结果。

在独立测试目录准备只读快照和 Python 3.12 环境。按[依赖和权重](tp2-run.md#依赖和权重)一节执行，指定 `MODEL=nvidia/Gemma-4-31B-IT-NVFP4`，保留新目录 `R` 和快照目录 `SNAP`。后续用本页的启动器，旧比较脚本里的无版本服务名无法通过本次核对。在代码仓库根运行下列命令，所有写入目录放在仓库外。

```bash
set -eu
umask 077
: "${R:?test root}" "${SNAP:?immutable snapshot}"
PORT=18501
export TMPDIR="$R/tmp" TMP="$R/tmp" TEMP="$R/tmp"
python3 -SB office_gemma.py --weights "$SNAP" --port "$PORT" >"$R/verified.json"
```

上一步只读快照。确认两卡空闲、端口未被占用、快照没有其他写者，再启动一个前台进程。日志含本地路径，只保存在本机。

```bash
export CUDA_VISIBLE_DEVICES=0,1 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1
export TOKENIZERS_PARALLELISM=false HF_HOME="$R/hf"
export VLLM_CACHE_ROOT="$R/vllm-cache" VLLM_CONFIG_ROOT="$R/vllm-config"
"$R/engine/bin/python" -SB office_gemma.py --weights "$SNAP" --port "$PORT" \
  --serve-synthetic >"$R/gemma.log" 2>&1
```

等日志显示服务就绪，另开终端并沿用同一绝对路径 `R` 和端口 `PORT`。[验收程序](../../qa_gemma.py)在新的临时目录启动实际后端，建立合成身份、发文、授权、取回回执并执行撤权。只用一次全新输出目录。中断后先检查原始记录，保留不确定结果，避免自动重发。

```bash
set -eu
umask 077
: "${R:?same test root}" "${PORT:?same model port}"
export TMPDIR="$R/tmp" TMP="$R/tmp" TEMP="$R/tmp"
python3 -SB qa_gemma.py --port "$PORT" --out "$R/acceptance"
```

如需手工检查 API，在同一测试环境里另建一个空的合成库。显式参数 `--http-synthetic-only` 由操作员确认资料范围，程序无法识别真实文件。请勿指向已有业务库。

```bash
python3 -SB office_web.py init-demo --data "$R/demo" --tokens "$R/demo-tokens.json"
python3 -SB office_web.py serve --data "$R/demo" --port 8788 \
  --model gemma --http-synthetic-only --base-url "http://127.0.0.1:$PORT/v1"
```

测试结束时先停止办公服务，再停止模型进程，等待两个 GPU 工作进程退出并核对显存。不要把合成登录材料、内部日志或权重提交到 Git。

## 发出请求前与收回结果后

1. 权限、材料版本和任务身份沿用后端原检查。任务持久化的适配器名为 `gemma-tp2:` 加 `仓库名@完整版本`。即使原通用 HTTP 任务声明了相同模型，也不能直接迁入。健康检查的 `configured` 只确认本地配置。
2. 每次先在同一连接读取 `/v1/models`。服务必须只列出指定版本。核验通过后才提交题文，连接断开则停止。流式消息须声明同一模型和一致的请求 ID。缺终态或中途换身份的回复不会进入收件箱，仍有权的任务进入复核。
3. 服务名可以被仿造。需在可信机器核对权重、进程、设备和监听端口。撤权可限制后续发送和读取，无法收回对方已经收到的字节。未验证不可信服务、显存擦除或生产环境的身份网关。

## 更换模型与复核

[更换模型的操作说明](model-switch.md)给出新版本清单、交接和回退流程。下列实机回执对应[原受测源码](https://github.com/saigyujikingyo-png/prytaneia/tree/1badf4ebb1673cbe78e892507755d1758b800971)。此后抽出的通用配置与交接代码单独做本机合成验证。

## 2026-12-20 实机回执

[本次结果](../../benchmarks/gemma-tp2.json)来自同机一次启动。两份单据都使用行号 041，销售经授权取得 81452，财务取得 23967。另一个身份查两份任务均无回件。随后撤去销售的读取权，再查旧回执时正文和依据均已隐藏，财务回执与原版本保持一致。每个任务仅记录一次已发表尝试。引擎计数增加 2 次正常停止、386 个输入和 12 个生成词元。这个小样本只能验证接线和权限行为。

两个推理进程各报告加载模型 15.23 GiB。从启动器开始到读回服务清单约 79.03 秒，含校验文件。服务就绪时每卡余 3,557 MiB。测试程序、后端和推理服务都退出 0，结束时每卡恢复到 24,047 MiB 空闲。

[现行配置测试](../../test_prytaneia_profile.py)使用本地模拟服务，覆盖错误版本、连接中断、并行流、撤权和任务身份变化。开发机 Python 3.10、3.12 与 Hestia 主机各通过 670 项 CPU 测试。模拟服务的故障注入单独计数，不算实机推理。
