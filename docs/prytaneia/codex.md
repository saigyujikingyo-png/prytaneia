# Hestia 的 Codex 执行流程

2026-12-26 · 独立开发分支 · 仅合成验收

Hestia 用 [OpenAI Codex 0.171.0](https://github.com/openai/codex/tree/rust-v0.171.0) 管理一次任务中的多步工具调用。明确选择 Codex 和本机合成模式后，默认模型是 [Muse Glimmer 1.5 30B NVFP4](glimmer.md)。Qwen3.8 仅供手动对照。[Gemma](gemma.md) 已停用。普通启动保留原有离线行为。[12 月 10 日的技术调研](../technology-watch-20261210.md)中，MiniMax Code 已退出执行框架选型。项目此前没有使用它的运行包或服务。

当前的 [Hestia 系统提示](../../office_hestia.py) 把取证、选量、引用计算和答复分开，按服务器状态选择。只有授权问题与证据进入独立的 JSON 消息。原有 v1、v2 身份只保留给历史回执和本人确认的接续。[个人工作区](hestia-workspace.md)说明了新提示的适用范围、配对测量与仍需复核的错误。[配对试验](../../qa_hestia_prompt.py)使用固定合成问题，不提供旧版服务入口。

## 一次核对如何完成

合成例子里，一名员工持有读取权限。正式文件记录 42.15 kg，补充事实记录 0.85 kg。模型可以先读文件再读补充事实，选中两个数量请求精确求和。Prytaneia 按十进制得到 43.00 kg，最后把草稿和原证据一起交给当前有权的员工。另一名员工没有这份文档的权限，就收不到该答复。

| 步骤 | 处理方 | 约束 |
| --- | --- | --- |
| 注册和认领 | [Prytaneia](../../office_authority.py) | 将本人、文档、证据版本、执行配置、截止时间和次数记在原任务。正式字段、发货冲突、库存与交期规则沿用现有确定性计算 |
| 选择下一步 | [本地模型](../../office_models.py) | 先看问题和本轮可选依据的序号及主题。每次推理先在同一连接核对模型修订，再收完整的 Chat Completions 流 |
| 调用工具 | [Codex App Server](https://developers.openai.com/codex/app-server/) | 一次尝试开一个临时线程。通过标准输入输出调用 `thread/start`、`turn/start` 与 `item/tool/call`。每轮有独立的回环地址和私有通信通道 |
| 执行与提交 | [Hestia 适配器](../../office_codex.py)和原任务事务 | 校验线程、轮次、工具、参数、当前权限和回执。收到完整结束事件并确认子进程正常退出后，原事务再次核对版本与权限 |

本地模型只可选择以下操作。所有编号在一次尝试结束后失效。

- `hestia_read` 只读取当前任务已经获准使用的资料。最多两次，生成答复前须覆盖全部必要依据。模型不能指定其他人、公司、路径、文档、版本或授权。
- `hestia_sum` 从已读文字中选择带单位的数量，复用[十进制工具](../../office_tools.py)。最多一次，最多 64 个数量，拒绝同一编号重复使用、单位不同或自行补入数字。单位相同仍需核实物料和业务含义。计算结果不产生库存、交期承诺或正式记录。
- 答复先留在父进程。只有本轮对应的结束回执才能释放草稿。成功时，原尝试记录保留工具名称及顺序，原任务继续记录执行配置和依据。提示词、推理流与工具参数不写入尝试明细。

每次尝试最多四次本地推理，整体决策时限 90 秒，仍受任务本身的期限和撤权信号约束。模型换版、流中断、无效输入、越权调用或回执不符时，有效任务转入 `review`。权限或版本变化按原任务规则阻止过期结果。结果不明先查原任务，重启或重新授权不会重放同一组未决依据。

## 两道隔离

[运行器](../../office_codex_runtime.py)固定 Linux x86-64 版 Codex，使用 Ubuntu 系统 Python、`/usr/bin/prlimit` 和 `/usr/bin/bwrap`。每轮新建网络、进程和挂载命名空间，清空继承环境。只读挂载已核对的二进制、系统解释器和必要库、[本地协议转换程序](../../office_codex_relay.py)。没有宿主家目录、项目工作树、员工凭据、数据库、显卡设备或公网路由。

Codex 的自定义提供方使用 [Responses 协议](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/model-provider-info/src/lib.rs)。隔离内的回环服务只处理固定入口。Codex 收到固定指令、操作名称、任务内序号和随机回执。原问题、证据正文、运算值和最终答复只在 Prytaneia 与获准的本地模型之间流转。宿主不转发任意 URL、提示词、终端、文件操作、审批或通用 MCP 调用。无需 OpenAI 账号或 API 密钥。禁止自动改用云模型。

[版本协议](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server-protocol/src/protocol/common.rs)和[官方动态工具测试](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server/tests/suite/v2/dynamic_tools.rs)是此次接入依据。动态工具使用实验接口。升级时核对协议、生成模式、运行文件摘要和任务兼容性，再重跑合成验收。

## 复验

从 [0.171.0 官方发行页](https://github.com/openai/codex/releases/tag/rust-v0.171.0) 选择 `codex-x86_64-unknown-linux-musl` 的独立程序。此版可执行文件的 SHA-256 为 `b76a027d6b210f9a8da7aaf321dd235c700f0ef7a794d4a5314b9af6c134f0f0`。摘要针对解压后的文件。npm 启动脚本、其他架构或未经复验的更新会被拒绝。使用支持 `--ro-bind-fd` 及用户命名空间的 Bubblewrap，本轮验证版本 0.9.0。缺少隔离能力时停止启动。

在仓库根目录执行。将 `CODEX_BIN` 指向核对过的绝对路径。第一项无需 CLI，第二项启动真实办公 API 和 Codex 子进程，使用两个可选本地模型配置的合成响应，临时库在退出时释放。

```sh
set -eu
umask 077
: "${CODEX_BIN:?absolute path to the reviewed Codex binary}"
R=$(mktemp -d)
mkdir "$R/tmp"
export TMPDIR="$R/tmp" TEMP="$R/tmp" TMP="$R/tmp"
python3 -SB -m unittest -q test_prytaneia_codex
python3 -SB qa_codex.py --codex-bin "$CODEX_BIN" > "$R/result.json"
cmp "$R/result.json" benchmarks/glimmer-codex.json
```

[原版记录](../../benchmarks/codex.json)已归档。[现行合成回执](../../benchmarks/glimmer-codex.json)包含两名员工的独立答复、撤权隐藏、未受影响工位、求和和重复提交。四项异常分别为未授权工具、取证期间更换模型、结束标记缺失、处理中撤权。重启后四项均须复核，未重新发起推理。这组测试不测模型能力。

在装有上述隔离依赖的双卡机上，另按 [Glimmer 步骤](glimmer.md)核对显卡空闲和权重清单，启动只监听回环的模型。设置 `PORT` 为该端口，沿用上面的 `R` 和 `CODEX_BIN`。先用新的临时库检查两份合成文件。此命令要求本地服务支持严格 JSON Schema、流式消息和固定模型修订。

```sh
python3 -SB qa_profile.py --profile glimmer --port "$PORT" \
  --codex-bin "$CODEX_BIN" --out "$R/with-glimmer"
```

人工联调需另建合成库。此处省略模型键，验证 Codex 默认选择 Glimmer。令牌文件只留在该私有临时目录。

```sh
python3 -SB office_web.py init-demo --data "$R/demo" --tokens "$R/demo-tokens.json"
python3 -SB office_web.py serve --data "$R/demo" --port 8788 \
  --http-synthetic-only --base-url "http://127.0.0.1:$PORT/v1" \
  --harness codex --codex-bin "$CODEX_BIN"
```

## 切换和回退

执行标识为 `codex-0.171.0-v3:` 加上模型配置和完整修订。启动参数、模型或权重检查失败即停。切换前停止接收新任务，收尾或保留正在处理的尝试，停止原服务。直接推理时移除 `--harness codex --codex-bin "$CODEX_BIN"` 并显式保留 `--model glimmer`。关闭推理时去掉 Codex 和本地模型设置，选 `--model off`。不自动改用其他提供方。

相同权重下切换执行方式同样走[任务本人确认](model-switch.md)。旧答复按授权和原依据读取，等待中的任务用 `watch.switches` 查询，核对后由本人调用 `watch.switch`。关闭推理不会关闭正式资料和确定性流程。本轮没有数据库迁移，也没有连接正式 ERP、外部通知或训练服务。
