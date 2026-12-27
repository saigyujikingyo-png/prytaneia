# Hestia 办公模型候选与验证记录

Codex 当前本机合成任务默认使用 [Muse Glimmer 1.5 30B NVFP4](glimmer.md)。新旧模型的同题比较见[双卡实测](glimmer15-lab.md)。

**早期选型结论**　[Gemma 4 31B IT NVFP4，双卡切分](gemma.md)。下文保留当时的候选、容量估算和试验顺序。当前运行方式与验收范围见上方链接。

后续实测采用 Qwen3.8 27B 稠密版、Gemma 4 31B IT 和 Qwen4 35B A3B。请以[双卡实测](tp2-results.md)及[权重清单](../../hardware/office-tp2.json)为准。本文保留第一次 CPU 估算和原 192 条用例的设计。

**早期选型**  硬件保持双 RTX PRO 4000 Blackwell。语言模型在 Gemma 4 31B 与 Qwen 27B 之间评估。Qwen 的具体版本尚未指定，下面把 3.5 和 3.6 作为两个可复核的样本。没有把任何模型、量化或引擎设为生产默认值。

**早期建议顺序**  先验证 NVIDIA 的 Qwen3.6-27B 混合精度版，保留 NVIDIA 的 Gemma 4 31B 作为同题对照。理由是前者的张量载荷小约 9.98 GiB，结合目标机的空闲快照，优先测双卡切分。单卡通过峰值与回收测试后，再考虑双副本。Gemma 在这组文件下需要先测双卡或分层驻留。两者的任务质量、吞吐、首字等待和实际显存都为 `NOT_RUN`。不能只凭文件大小定型。

## 一、什么能力值得交给模型

Prytaneia 是单一逻辑权威的办公后端。Hestia 可以在不同员工的授权视图中解释同一问题、比较证据、准备草稿和提示需要协调的岗位。模型不得选择自己的可见范围、签发审批或代替员工作出客户承诺。

- 日期、数量、版本、权限、撤回和发件结果有确定规则。关闭推理后，[订单预警](order-signals.md)和 [Office Git 复核](record-review.md)仍需工作。
- 真正需要比较的是模型能否从不同语言和格式的工作材料里找出有用线索，明确区分暂缺、待核和确实冲突，并给经办人一份可查的解释。下方的结构化小试只覆盖其中一部分。
- 员工的个人习惯、私人草稿和未放行的证据不进入共享视图。允许共享的历史以当前权限、版本和用途为准。模型输出始终只是候选，确定性后端在提交时重查。
- 250 MiB 是文件传输上限。读取大文件时应先按权限提取相关页、表格范围和来源位置。不能把整个文件当作一段模型输入。

## 二、把真实权重索引与显存预算分开

下列数字来自发布者的固定修订。核对了配置的 Git 对象、索引 `metadata.total_size`、张量名称、分片名单与远端 LFS 元数据。没有下载权重，未实测任何设备。GiB 按 2³⁰ 字节计算。表内的分片文件数与推理卡数无关。

| 候选与原始索引 | 张量条目 | 分片 | 张量载荷 B | GiB |
| --- | ---: | ---: | ---: | ---: |
| [Gemma 4 31B IT](https://huggingface.co/google/gemma-4-31B-it/blob/842da3794eaa0b77d5f08bae87a17459d91ff475/model.safetensors.index.json) | 1,188 | 2 | 62,546,177,752 | 58.25 |
| [Qwen3.5-27B](https://huggingface.co/Qwen/Qwen3.5-27B/blob/81a287ca484a5e71148f5beb7f367bb5286d70f9/model.safetensors.index.json) | 1,199 | 11 | 55,562,872,800 | 51.75 |
| [Qwen3.6-27B](https://huggingface.co/Qwen/Qwen3.6-27B/blob/1cda14dd71a3f47115850eb790f416f165da1cb5/model.safetensors.index.json) | 1,199 | 15 | 55,562,855,904 | 51.75 |
| [NVIDIA Gemma 4 31B IT NVFP4](https://huggingface.co/nvidia/Gemma-4-31B-IT-NVFP4/blob/4135a98a9b728a548947683219633b25682223ac/model.safetensors.index.json) | 1,728 | 4 | 32,633,255,032 | 30.39 |
| [NVIDIA Qwen3.6-27B NVFP4](https://huggingface.co/nvidia/Qwen3.6-27B-NVFP4/blob/0893e1606ff3d5f97a441f405d5fc541a6bdf404/model.safetensors.index.json) | 2,194 | 3 | 21,921,428,072 | 20.42 |

[NVIDIA 的 Gemma 配置](https://huggingface.co/nvidia/Gemma-4-31B-IT-NVFP4/blob/4135a98a9b728a548947683219633b25682223ac/hf_quant_config.json)列出 63 个排除模式。[Qwen 配置](https://huggingface.co/nvidia/Qwen3.6-27B-NVFP4/blob/0893e1606ff3d5f97a441f405d5fc541a6bdf404/hf_quant_config.json)中标注 `MIXED_PRECISION`，其中 208 个量化条目用 FP8，193 个用 W4A16 NVFP4。两份配置都标注 FP8 KV。引擎最终启用的精度需现场验证。

以每卡 24 GiB 作名义预算，单卡放下 20.42 GiB 后只剩约 3.58 GiB。还要容纳引擎、激活、缓存、临时结果、对齐和图捕获。两个进程各用一卡会各持一份权重。两卡切分需实测层分布、每卡峰值和实际互联开销。三份原始索引的载荷均超过 48 GiB。若只载入文本部分或另做主存卸载，要重新核对真正驻留的张量和耗时。

### 双卡主机实测后的安排

[主机验收](target-host.md)时，每卡报告 24,467 MiB，空闲快照为 24,047 MiB。按同一时刻空闲字节减完整的张量索引，Qwen3.6-27B 混合精度版单卡余约 3.07 GiB，Gemma 4 31B NVFP4 单卡缺约 6.91 GiB。两卡空闲总和减一份载荷分别余约 26.55 和 16.57 GiB。这是容量初筛。各卡负载、驱动、引擎、激活与缓存都还要逐卡实测。

两张卡双向同伴访问与完整读回均已验证。先按单个服务切分两卡，分别测 Qwen 和 Gemma。若 Qwen 单卡有余量，再比较两份独立副本。比较时共用同一组请求，记录真实首段和完成耗时、失败数、撤销时资源释放、长任务对其他员工的影响。两种拓扑都继续使用一套任务、证据与授权记录。测试程序不会自动启动任何候选。

### 主机内存与文件服务

以 Ubuntu 实际可见的主存和服务组限制计算。旧控制面设计的各项假设加起来是 96 GiB，在标称 96 GB 的主机上不能同时保证这些峰值。假设系统、文件与索引、工作区和应急合计预留 44 GiB，实际总预算为 92 GiB 时，留给推理主存和解析合计 48 GiB。若解析已用 12 GiB，推理主存余量为 36 GiB。这是规划示例。实测前不可把空闲主存当作显存，也不要把已扣减的开销再扣一遍。

在同一段合成负载中同步记录启动、模型热运行、文档处理、250 MiB 传输和审批。区分系统可用内存、服务组峰值、各卡峰值、队列等待和端到端等待。紧张时先放缓后台文档工作，限制新生成请求，确保人工审批、文件取用与撤权仍然可用。本次 Ubuntu 读到主存约 91.99 GiB。已用受控 HTTP 服务验证并存与阻塞故障，真实推理与文件服务共载仍为 `NOT_RUN`。

## 三、同一团队的上下文要留多少空间

[计算脚本](../../qa_model_candidates.py)只做静态算术。按彼此独立的 K、V 两个数组计，每层逻辑字节数为 `2 × 保留词元数 × KV 头数 × 每头维度 × 每元素字节数`。以下用 BF16，假设各请求完全独立。

| 模型和估算范围 | 单请求 2,048 词元 | 单请求 8,192 | 4 个各 8,192 | 10 个各 8,192 |
| --- | ---: | ---: | ---: | ---: |
| Gemma，滑窗按 1,024 截留 | 0.9375 GiB | 1.40625 GiB | 5.625 GiB | 14.0625 GiB |
| Qwen，只计 16 层完整注意力 | 0.125 GiB | 0.5 GiB | 2 GiB | 5 GiB |

- [Gemma 的文本配置](https://huggingface.co/google/gemma-4-31B-it/blob/842da3794eaa0b77d5f08bae87a17459d91ff475/config.json)含 50 层滑窗，每层 16 个 KV 头，每头 256 维。另有 10 层全局注意力，每层 4 个 KV 头，每头 512 维。如果引擎没有回收窗口外的存储，8,192 词元单请求按相同公式为 6.875 GiB。配置中的 `attention_k_eq_v` 不足以认定底层只存一份缓存。
- [Qwen3.5](https://huggingface.co/Qwen/Qwen3.5-27B/blob/81a287ca484a5e71148f5beb7f367bb5286d70f9/config.json)和 [Qwen3.6](https://huggingface.co/Qwen/Qwen3.6-27B/blob/1cda14dd71a3f47115850eb790f416f165da1cb5/config.json)的 16 层完整注意力各有 4 个 KV 头，每头 256 维。另有 48 层线性注意力，其状态单独核算。
- 参考 [vLLM 的 Gated DeltaNet 状态形状](https://github.com/vllm-project/vllm/blob/v0.20.0/vllm/model_executor/layers/mamba/mamba_utils.py#L197-L217)，假设无推测解码，跨卡合计一份卷积历史为 `48 × (2 × 16 × 128 + 48 × 128) × 3` 个元素，BF16 为 2.8125 MiB。递推矩阵为 `48 × 48 × 128 × 128` 个元素，BF16 为 72 MiB，FP32 为 144 MiB。两者合计每份约 74.81 或 146.81 MiB。实际状态份数、分页、对齐、复制和保留策略未测。
- 若改用每元素一字节，常规 KV 数组的逻辑载荷减半。不能同时把卷积、递推状态、权重和其他开销减半。十位员工也不等于十个持续生成的请求。

**对 Office Git 的影响**  可共享的团队证据排在私人内容之前。同样的文本前缀有时能减少预填工作。换员工、撤权、改版或更换模型后，仍须按有效范围、模型与模板身份、实际位置和缓存状态核验。单卡 Qwen3 旧实验没有验证这些混合架构上的状态复用。先验证互相隔离，再测复用。推理缓存失效不应让办公状态或审批记录消失。

## 四、同题文本实测

[任务生成器](../../qa_model_workload.py)构造 16 个合成场景，覆盖承诺发货、备料、数量不足、真实零库存、缺项、无效日期、货号或单位不符和待复核。每场有中文、英文、日文三种提问，两名有权经办人各自的版本，以及普通和含干扰文字的两种私人草稿。合计 `16 × 3 × 2 × 2 = 192` 份。只有 16 个基础场景，不能作 192 次独立业务抽样。

实际运行使用了 [Office 消息构造器](../../inference.py) 和各仓库固定版本的词表、对话模板。只处理文本，显式设置 `enable_thinking=false`、`add_generation_prompt=true`。使用通用快速分词器和同一套 Rust 分词库直接编码渲染结果，两条路径逐词对齐。这个检查没有调用模型，也未验证推理服务的实际预处理器。

| 文本模板 | 输入词元最小 / 中位 / 最大 | 两人前缀相同的词元中位数 | 省略思考开关后渲染文字改变 |
| --- | ---: | ---: | ---: |
| Google Gemma 4 与对应 NVIDIA 版，各自 | 350 / 431.5 / 513 | 186 | 0/192 |
| Qwen3.5、Qwen3.6 与 NVIDIA Qwen3.6，各自 | 346 / 420 / 494 | 186 | 192/192 |

五份模板共处理 960 份输入。Gemma 原版与 NVIDIA 版、Qwen3.6 原版与 NVIDIA 版、Qwen3.5 与 Qwen3.6 分别有 192/192 的完整输入词元相同。各岗位私人内容未拼在一起。合成正文中没有出现分词器标记为特殊的词元。这些检查无法证明模型不会听从稿件里的指令。不同模型不因词元相同而共享状态。详见[五份模板实测](model-token-samples.json)。

## 五、如何复核

在项目根目录使用新的私有临时目录。第一组命令只用 Python 标准库，文件已存在时拒绝覆盖。

```sh
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
python3 -ISB qa_model_candidates.py --out "$R/static.json"
python3 -SB qa_model_workload.py export --out "$R/requests.jsonl"
sha256sum "$R/requests.jsonl"
python3 -SB -m unittest test_prytaneia_candidates
```

[固定清单](../../hardware/office-models.json)保存修订号、文件指纹和尺寸。输入文件 SHA-256 为 `2e46b2ccd9583b8fa9aa586fc09342021c6a4bf26aa7689163ae5dc297ea29f3`。每行只有请求 ID 和消息。该公开开发集有源码和参考结果，不能用于声称盲测泛化。

如需重新获取公开小文件，可按下列命令另存。只访问发布仓库的模型元数据、文本模板、词表、配置和索引。无需权重或 GPU。已取得的文件可复用，无需联网复跑。

```sh
python3 -ISB - "$R/metadata" <<'PY'
import json, pathlib, subprocess, sys
root = pathlib.Path(sys.argv[1])
for repo, entry in json.loads(pathlib.Path("hardware/office-models.json").read_text()).items():
    dest = root / repo
    dest.mkdir(parents=True, exist_ok=False)
    rev = entry["revision"]
    files = {"metadata.json": f"api/models/{repo}/revision/{rev}?blobs=true"}
    files.update({name: f"{repo}/resolve/{rev}/{name}" for name in entry["sha256"]})
    for name, suffix in files.items():
        subprocess.run(["curl", "--disable", "--fail", "--silent", "--show-error",
                        "--location", "--proto", "=https", "--proto-redir", "=https",
                        "--max-filesize", "40000000", "--max-time", "90",
                        "https://huggingface.co/" + suffix, "-o", str(dest / name)], check=True)
PY
python3 -ISB qa_model_candidates.py --metadata-dir "$R/metadata" --out "$R/rebuilt.json"
cmp "$R/static.json" "$R/rebuilt.json"
```

分词检查另用隔离环境中的 Transformers 4.57.6、tokenizers 0.22.1 和 Jinja2 3.1.6。脚本只接受与清单一致的字节，直接加载分词器数据，不导入仓库中的模型代码。

```sh
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export USE_TORCH=0 USE_TF=0 USE_FLAX=0 HF_HOME="$R/hf"
python3 -B qa_model_tokens.py --metadata-dir "$R/metadata" --out "$R/tokens.json"
cmp "$R/tokens.json" docs/prytaneia/model-token-samples.json
```

## 六、当时拟定的真实模型验收

具备另行批准的本地模型服务后，先绑定权重、模板、服务版本、拓扑和启动日志。以下命令以单请求起步，本轮只验证了受控回环应答。端口由操作员指定，地址固定在本机回环。服务须支持流式聊天、目标模型 ID 和显式思考开关。使用前还须核对服务实际送入模型的词元。

```sh
python3 -SB qa_model_loopback.py --prompts "$R/requests.jsonl" \
  --checkpoint "$APPROVED_MODEL_ID" --port "$APPROVED_LOCAL_PORT" --concurrency 1 --out "$R/run"
python3 -SB qa_model_workload.py score --returns "$R/run/returns.json" --out "$R/scores.json"
```

[回环测试程序](../../qa_model_loopback.py)仅接受整批已公开合成输入的准确摘要。`--concurrency` 可选 1、4、8 或 10。每轮用新的输出目录。每批的请求意图全部落盘后再发起调用。若有不完整响应，读完本批已经发出的其他请求，保留未知项，停止发下一批，不自动重发。宽度 10 时最后一批只有两项，必须另列。保留当时的目录和已收到的原始结果，未得到正常终态的内容不作回答。第一段返回内容的主机接收时间不代表真实首词生成时间。评分器核对每笔 ID、输入集与声明的修订，只能证明文件对应，不能证明服务真正加载了某一份权重。

`attempts.jsonl` 按实际返回记录。`client_wait_ns` 从整批准备开始，包含该批意图刷盘与本机线程等待。`first_content_ns` 和 `elapsed_ns` 从调用开始计。`waves.json` 的 `peak_calls` 是本机实测调用重叠数，服务端批大小仍需从模型端取证。`returns.json` 保留原面板次序。若程序中断，先保留已有记录并核对服务端，不得推定只有意图的请求尚未到达。

评分将缺失、格式不合、动作、引用顺序、数字、漏报和误报分列。只有全部 12 个变体都正确，才把基础场景列为完全通过。格式不合和缺失单列，不会被当作明确的错选或正确弃答。内部测试使用固定回环应答检验传输和失败处理，没有实际模型得分。

真正决定采用哪条路线还需要三类证据。

1. **工作质量**。业务术语、表格字段、跨语言邮件、PDF 来源页、歧义、拒答和越权边界。另建未公开的新情境，审查可用性与人工更正成本。
2. **多岗位并发**。同一服务器实测 1、4、8、10 个活动请求，比较单实例双卡切分与可行时的两副本。分别记录排队、首段、完成、逐卡峰值、被抢占和取消后的资源回收。
3. **持续协调**。在生成中途撤权或更改依据。旧结果不得进入任何新的交付。观察其他员工的工作是否被阻塞，并分别核对重启和交班后的工作状态。硬件不可用时继续标注 `NOT_RUN`。
