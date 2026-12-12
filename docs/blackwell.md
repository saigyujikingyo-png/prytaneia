# Blackwell 部署与同题对照

本次用了 Linux x86-64、单张 NVIDIA RTX PRO 4000 Blackwell（SM120）、vLLM 0.18.0 和 NVIDIA 发布的 Qwen3-8B-NVFP4。`model-lock.json` 固定了检查点、文件摘要和官方容器镜像摘要。14 个模型文件共 6,413,061,573 字节。部署需要 Docker、NVIDIA Container Toolkit、curl 和可用的单卡显存。[模型与容器锁](../model-lock.json) · [NVIDIA 模型卡](https://huggingface.co/nvidia/Qwen3-8B-NVFP4)

## 在目标机启动模型

在仓库根目录运行下面三条命令。在本地磁盘选定模型目录；首次使用需要下载权重和容器。命令会逐文件核验，并检查 36 层共 252 组 NVFP4 投影的打包形状和尺度。

```sh
python3 blackwell.py fetch office-models/qwen3-8b-nvfp4
python3 blackwell.py check office-models/qwen3-8b-nvfp4
python3 blackwell.py serve office-models/qwen3-8b-nvfp4 --port 18984
```

默认以单卡 0.50 的显存比例、最长 2048 输入加输出词元、最多 4 个并发序列运行。服务只向本机回环地址发布。在另一终端运行下面的实验，每次使用新的输出目录。`demo.py` 会创建 `runs`，后续命令可共用该父目录。

```sh
python3 demo.py --data runs/gpu-demo-01 --base-url http://127.0.0.1:18984/v1 --model office-qwen-nvfp4 --qwen-no-thinking
python3 compare_office_live.py . runs/paired-01 --base-url http://127.0.0.1:18984/v1
python3 verify_prefix.py --port 18984 --out runs/prefix-01.json
```

若要在同一进程提供销售和采购的测试端口，使用 `python3 office.py serve --data runs/live-office --base-url http://127.0.0.1:18984/v1 --model office-qwen-nvfp4 --qwen-no-thinking`，然后沿用[双身份测试命令](demo.md)。需要独立的内核轨迹时，给 `blackwell.py serve` 添加 `--profile-dir runs/traces-01`，再以新目录执行 `python3 gpu_witness.py --port 18984 --traces runs/traces-01 --out runs/kernels-01.json`。每次核验应在独立模型服务上进行。

## 同一个模型，两种事实读取策略

两臂使用相同的模型、模板、两份初始提示和合成事件。一组让每个请求在提问时读取最新资料直到完成，另一组让中央在生成途中消费变更。每组启动销售和采购两个请求。两条流各返回第一段模型文本后，接收器安排采购改期。先后让改期影响零人、一人、两人，第二轮调换两种方案的顺序。六组共有十二份配对初始提示，模型答复按最终日期评分。

| 指标 | 开始时取一次快照 | 中央处理在途更新 |
|---|---:|---:|
| 回答使用最新交期 | 6/12 | 12/12 |
| 发出旧交期 | 6 | 0 |
| 额外生成尝试 | 0 | 6 |
| 无关任务重算 | 0 | 0 |

这是受控改期正确性试验。夹具刻意等待首段返回再写入改期。跨周运行、更多员工和开放负载需要单独测量。配对数据与可重画的图片分别在 [JSON](../benchmarks/blackwell.json) 和 [作图程序](../tools/plot_results.py)。

## 前缀缓存与 NVFP4

另一次实验使用六次顺序请求。每轮由销售预热，再让采购读取同一工单或另一工单，两轮交换顺序。四条采购请求各有 526 个提示词元。

| 采购请求 | 与预热请求相同的起始词元 | 引擎报告的缓存命中 |
|---|---:|---:|
| 同一工单，换员工 | 450，两轮相同 | 448，两轮相同 |
| 更换工单 | 70，两轮相同 | 64，两轮相同 |

这里测的是输入词元复用。GPU 实际选择 FlashInfer CUTLASS 的 NVFP4 矩阵乘法后端，一次独立合成请求的秩轨迹中，2,348 个有时长的 GPU 内核事件里有 576 个从名称可明确识别为 FP4 矩阵乘法。输出头是 BF16。并发吞吐、端到端 P95、公司业务质量和其他型号的 Blackwell 卡仍需在各自目标环境测量。

要自行重画图表，可在单独虚拟环境安装 `matplotlib==3.10.8`，运行 `python tools/plot_results.py`。办公运行时本身只使用 Python 标准库。
