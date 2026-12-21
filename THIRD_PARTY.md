# 第三方来源

- 本仓库中的第一方代码、工程文档、合成夹具与图表使用 [Apache License 2.0](LICENSE)。
- 本次 Hestia 双卡合成实验使用 NVIDIA 发布的 [Qwen3.8 27B](https://huggingface.co/nvidia/Qwen3.8-27B-NVFP4)、[Gemma 4 31B IT](https://huggingface.co/nvidia/Gemma-4-31B-IT-NVFP4) 和 [Qwen4 35B A3B](https://huggingface.co/nvidia/Qwen4-35B-A3B-NVFP4)。每份模型的版本及文件摘要见[权重清单](hardware/office-tp2.json)。推理端使用 [vLLM 试验版本](https://github.com/vllm-project/vllm/tree/632a43f680884de8777b8f5096853e1c6b9c6b40) 和[固定依赖](hardware/office-tp2-linux.lock)。仓库提供公开合成场景及其模型答复。模型文件、模板、分词器和依赖包由使用者按发布方条款分别取得。
- 历史单卡可选推理模型为 NVIDIA 对 Qwen3-8B 的 NVFP4 量化发布，检查点 revision 为 `ccd10a893cbca613259517c3efe08e151ddf2b8e`。使用者直接从发布方下载并遵守模型条款。[NVIDIA 固定版本](https://huggingface.co/nvidia/Qwen3-8B-NVFP4/tree/ccd10a893cbca613259517c3efe08e151ddf2b8e) · [Qwen 基础模型](https://huggingface.co/Qwen/Qwen3-8B)
- 历史单卡可选 GPU 服务使用 vLLM 0.18.0 官方 Linux x86-64 镜像。权重与镜像留在使用者的本地模型目录和容器存储，各自适用发布方的许可。[vLLM 源码](https://github.com/vllm-project/vllm/tree/v0.18.0) · [ModelOpt 支持](https://docs.vllm.ai/en/v0.18.0/features/quantization/modelopt/)
- 数据图由 Matplotlib 绘制，仓库内提供复现程序。[Matplotlib](https://matplotlib.org/)

## 可选离线文档验证

- 文档处理与合成样例使用 [Docling](https://github.com/docling-project/docling)、[openpyxl](https://openpyxl.readthedocs.io/)、[python-docx](https://python-docx.readthedocs.io/)、[python-pptx](https://python-pptx.readthedocs.io/) 和 [Pillow](https://pillow.readthedocs.io/)。扫描件验证另用 [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR)、[PaddlePaddle](https://github.com/PaddlePaddle/Paddle)、[PaddleX](https://github.com/PaddlePaddle/PaddleX) 与发布方提供的 PP-OCRv5 mobile 检测、识别模型。
- 本机工具包括 [LibreOffice](https://www.libreoffice.org/)、[Poppler](https://poppler.freedesktop.org/)、[Bubblewrap](https://github.com/containers/bubblewrap)、[util-linux](https://github.com/util-linux/util-linux) 和 [Noto CJK](https://github.com/notofonts/noto-cjk)。工具、字体、模型均由运维另行取得和核准许可，仓库只带实现、依赖版本、摘要及[复验步骤](docs/prytaneia/office-pipelines.md)。
- 微盘只读适配器参考 [WecomTeam 的 CLI 微盘说明](https://github.com/WecomTeam/wecom-cli/blob/e65c6a09421a5c24d6d539f104c5ea08c229d44f/skills/wecomcli-disk/SKILL.md) 和 [WeDrive 字段资料](https://grep.cpanauthors.org/source/QQ-weixin-work/lib/QQ/weixin/work/wedrive.pm?offset=880&q=JSON)。未打包平台客户端。
