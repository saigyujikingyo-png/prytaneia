# Hestia AI 双卡前缀缓存实验

隔离演练。生产、正常启动器、员工工作区和早期单卡快照保持原样。这里的数字只描述合成请求。调度器接口随引擎变化，本轮锁在 vLLM 0.36.0rc1.dev463+gdb427dc2d。

本轮从 #34 的服务端代码起步。[#33](https://github.com/saigyujikingyo-png/prytaneia/pull/33) 的 0986b75 提供 P 和 R 场景、十工位输入，[#35](https://github.com/saigyujikingyo-png/prytaneia/pull/35) 的 105b4a7 提供对照计划。保留两份夹具、生成器与矩阵测试。不同文章中较早的结果只作背景。

## 首轮基线和本人缓存

- 已用原启动器、原签收的 18 个权重和模板文件复跑。Glimmer 1.5 30B NVFP4，修订 10be8b0abc62ea899ac715f7d9ad29517b203604。双 RTX PRO 4000 Blackwell，每卡 24,467 MiB，驱动 620.73.04，PHB，报告双向 P2P 可读可写。PyTorch 2.14.0，Transformers 5.27.1。两卡就绪时每卡余 5,091 MiB。
- A 维持 TP2、BF16 KV、8192、批 8192、最多 10 序列、eager、显存比例 0.88、种子 0，关闭 APC、自定义归约及推测解码。两次干净启动，短题分别 157/192、154/192，98.35、97.78 输出词元/秒。结构化各 156/192，清单各 29/30。另一次隔离 Codex 0.171.0 和本地模型完成 137 个语气、工具及协作演练，共 206 个模型决策，场景检查均通过。原始模型评分和宿主验收分开统计。
- B 沿用 A，开启原生 APC，加入一次性准入和隔离保护。引擎实测异步混合调度，三组滑窗、一组全注意力，每组 13 层，每页 64 词元。初次运行池有 24,896 页。相同 504 个词元冷读命中 0，热读命中 448，再读 448。换工位、公司、任务、受众、权限代次或用途各 0。9 次回答相同，服务用量与调度器逐项吻合，四组各 7 页只算一次。5 项绕开宿主或伪造凭据的合成请求均在模型前被拒。
- 16 个算法向量是 16 词元单组的理论上界。十工位 240 个答复视图中 138 对文本的共同开头合计从 2,396 个字符变为 62,304 个字符。18 份私人材料保持原样。上述字符数不用于估算真机命中、速度或准确率。

## 复测

先在源码根目录执行离线检查。

```sh
python3 -SB -m unittest test_engine test_prefix test_office_memory test_office_tone test_office_apc test_glimmer_tp2_matrix
python3 -SB qa_glimmer_prefix_day.py
python3 -SB qa_glimmer_tp2_matrix.py
```

只在已有双卡实验环境、离线引擎和只读权重验证完成后运行。沿用 [Glimmer 实验](glimmer15-lab.md) 的软硬件检查，提供已有的双卡互斥文件、快照目录、独立验收清单和未占用的输出目录。每个命令独占双卡一次。禁止在共享员工入口使用诊断服务。

```bash
lab_run() {
  local label="$1"
  shift
  CUDA_VISIBLE_DEVICES=0,1 HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 VLLM_NO_USAGE_STATS=1 \
    "$PY" -ISB qa_apc_lab.py --pair-lock "$PAIR_LOCK" --weights "$SNAP" --verified "$VERIFIED" \
    --out "$R/$label" --serve-synthetic "$@"
}
lab_run original --action baseline
lab_run isolated --arm G0-p1r0 --stage B --action smoke --probe
lab_run native --arm G0-p1r0 --stage B --action quick,panels --probe
```

`qa_apc_serve.py` 仅由实验控制程序在持锁、复查空闲后启动。原宿主掌握授权，凭据不会交给模型。测试程序在请求中携带的随机值是短期单次引用。服务端先经私有本地套接字核对完整请求摘要、时效和当前权限，再填充实际分区和匿名跟踪号。每个引擎重新生成分区密钥。分区包含模型、分词器、模板、策略、适配器、布局、公司、受众、用途、权限代次、员工和任务。业务改版由原件检查、输入内容和交付复核处理。诊断只见匿名编号和统计。启用缓存的实例拒绝其余推理端点，不向员工返回命中信息。

原生分配器负责所有组的查找和交集。预填充完整块保留原生哈希，调度器只给后续生成块附加每次请求独有的隔离。缺少宿主授权或锁定布局不符，终止本次演练。回退时停止接单，清空准入，关闭本次进程，核对双卡回到空闲，再运行原配置。未知结果仅查原回执。

新的候选需要逐项核对错误、授权和收益。前缀命中验证不构成业务放行。
