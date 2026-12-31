# Prytaneia · 组织共享认知后端

**[私聊、工具与关窗跟进的隔离演练](docs/prytaneia/portable-dialogue.md)**　通过脚本化的规划回调，验证双端续聊、只读核实、交付回执和重启恢复。默认不启用新的连接或后台任务。

**[中央 Hestia AI 单聊提醒](docs/prytaneia/central-reminders.md)**　同一件事由有权的员工接手和复核。中央在隔离演练中只提醒回「今日待办」，分身没有发信权限。附[十人合成结果](docs/prytaneia/central-reminders.synthetic.json)及当前并发与缓存边界。

**Hestia AI 0.8 · [来表、文书和预装浏览器](docs/prytaneia/office-forms.md)**　从原件到核对副本，支持换版、月末准备和授权变化。浏览器为 Hestia 在独立 Codex 回合里提供打开、跟随与查找三个只读工具。默认使用合成资料。生产服务和正式权限保持不变。

**Hestia 项目 · Hestia AI 0.7**　[跨事项核实与组织记忆](docs/prytaneia/memory.md)把相关部门的已发布安排放到同一件事上核对。支持接手、退回补充、独立确认和历史参考。[十人合成演练](docs/prytaneia/memory-synthetic.json)覆盖重启、过期与跨公司隔离。Prytaneia 继续独立维护，Hestia ERP 保留业务裁定权。

Prytaneia（原 Galatea Office）是**无前端的纯后端系统**。它为获授权的调用方提供文件版本、权限、审批、持续任务、确定性工具和收件回执。组织智能体 Hestia 按同一套规则服务员工和管理者。用户身份、私人工作区和可读范围分别核验。Galatea 的具身研究保持独立。

[产品边界与历史地址](docs/prytaneia/README.md) · [产品原则与设计来源](docs/alpha/overview-zh.md#产品原则) · [HTTP API](docs/alpha/api.md) · [启动与恢复](docs/alpha/operations.md) · [Hestia 主机实测](docs/prytaneia/target-host.md) · [验收矩阵](docs/alpha/acceptance.md)

**Hestia 团队协作演练**　[共同事项与个人跟进](docs/prytaneia/workflow.md)覆盖交付分歧、认领、独立复核与个人条件提醒，附[十人演练结果](docs/prytaneia/workflow-synthetic.json)。[持续跟进](docs/prytaneia/resident-coordination.md)覆盖无窗口待办准备、送审分歧、分别核对与恢复。[固定工作编译器](docs/prytaneia/fixed-work.md)提供六种可复核任务和本机 Glimmer 结构化输出试验。当前只用合成资料，未开启外发、自动合并或业务写入。

**当前开发版使用 Office Git 数据库 v16。** [团队资料、个人修改与恢复](docs/prytaneia/first-delivery.md)涵盖一次选交、按原路径追溯、断点续传、并发修改核对、独立认版和只读核验。员工只需使用「今日待办」和「团队资料」。支持十人合成协作、员工 ERP 关联与官网候选样例，真实目录和外部服务保持关闭。

[员工如何使用 Hestia](docs/prytaneia/hestia-workspace.md)介绍独立客户端的右键、悬浮球、对话和授权边界。桌面演练服务只在另行启动时开放，客户端分仓维护。

**Hestia 的智能体执行框架采用 [OpenAI Codex](docs/prytaneia/codex.md)**。Prytaneia 在隔离环境启动一轮 Codex，按工位现权取证，由本地模型决定读取顺序、请求精确求和或准备答复。可用[合成验收](qa_codex.py)复现两人同时提问、撤权和中断恢复。Codex 没有员工凭据、业务写入工具或外网访问权。

**Hestia 的本地 Codex 任务默认使用 [Muse Glimmer 1.5 30B NVFP4](docs/prytaneia/glimmer.md)**。显式启用 Codex 才会使用另行启动的双卡服务。普通启动不加载模型，推理目前只供本机合成试验。[Gemma](docs/prytaneia/gemma.md) 已退役，原快照与对照回执留档。读[逐题结果与风险](docs/prytaneia/glimmer15-lab.md)可核对业务得失。旧答复继续按原版本和现权读取。符合条件的待办须经本人[确认交接](docs/prytaneia/model-switch.md)，结果不明的尝试留待复核。

例如，销售通过 API 登记「采购确认交期后通知我」，断开连接后任务仍然有效。采购按正式版本确认交期，销售凭自己的权限取回带来源的回执。改期后新回执引用旧回执。撤回或失权后，再次读取会隐去旧内容。这个流程可以关闭推理运行。

销售和生产还可以各自订阅同一订单的发货日期冲突。承诺发货日早于最早可发货日时，双方会在各自的收件箱中看到日期、相差天数与两条确认依据。双方自行协调，系统保留正式订单原文。

[两张单都能交，一起做会怎样？](docs/prytaneia/multi-order-scheduling.md) 同一份成品、同一批原料、同一个班次被两张订单各算了一次。Hestia 把冲突和换序的影响交给同时有权的协调员复核。合成例子里，先做交期早的单可以让两单都按期发货。

[现货不足，生产能否赶上发货？](docs/prytaneia/supply-risk.md) 在同一份授权中核对可用库存、已发运采购、已排产工单和仓库确认的替料。十个合成工位演练整单齐套、压线、延后与证据不足，接收人仅收到必要的复核提示。

[普通仓只剩 9 kg，销售该知道什么？](docs/prytaneia/inventory-delivery.md) 订单要 42 kg。借助另一工作树的隔离 ERP 和合成库存，十个工位从库存预检走到交期复核。销售看到一条提醒，仓库保留个人核对明细。库存回到原值也要重新取证。正式入口保持关闭。

[来料会晚到，销售什么时候该复核交期？](docs/prytaneia/delivery-watch.md) 发货日期仍能对上时，采购与生产可以允许 Hestia 提前提醒指定销售复核。即使仓库也报缺，销售仍只看见一项，不会收到上游单据或原因清单。

[接手之后，谁还需要看这条提醒？](docs/prytaneia/followup.md) 两张订单共缺 2 件，三个岗位看见问题。一人接手后优先提醒跟进人，等待库存确认时优先提醒有权的仓库同事。无人跟进或复查到期，问题重新排到相关岗位面前。核对通过要有当前依据。已经发出的旧通知，还要查更正是否送达。

[下班时的库存缺口，第二天谁来复核？](docs/prytaneia/stock-handover.md) 员工可以主动接手或提出交班。库存证明过期，旧数字随即隐藏。返岗时仍能看到自己答应的复核，重新获准核齐后再确认结果。

[报价发出后，质检改了结论](docs/prytaneia/dependency-map.md)演示了十个岗位怎样从同一组业务关系看到不同的待办。销售从晨间首项找到排产联系人。采购改付款条款时，财务的旧件被拦下，报价和包装继续有效。姓名按本人选定的用途和期限显示。

[两张订单合起来缺两件](docs/prytaneia/shared-work.md)演示 Hestia 怎样提前找出跨订单的库存和交期冲突。员工能从自己的工作区提交一个候选稿，邀请已有权限的同事接手复核。交班时还可以登记预计返岗时间，提前发现会过期的依据。十人合成案例覆盖在线等待、离线准备、重新登录和服务重启。

[跨岗位提前预警](docs/prytaneia/order-signals.md)可以核对不同文档里的承诺发货日、生产可发日、来料日期和已复核库存。两份依据放行后，相关岗位无需等整单材料齐备。简报只显示问题类型，打开时按本人当前权限返回这一对字段。系统不代替员工改订单或向客户承诺。

手动上传的草稿和个人工作区单文件上限为 **250 MiB（262,144,000 字节）**。大文件走二进制流，日常查询只需传小型 JSON。详见[文件传输与交期协调](docs/prytaneia/transfers-and-coordination.md)。

[资料交接与 Office Git 入库](docs/prytaneia/intake.md)从员工主动交付的文件清单开始。受信操作员预演后代收，收件人在自己的简报里看到件数和到期时间。员工指定目标文档并确认后，系统跳过与正式版完全相同的文件，为改动建立草稿。只有原来的复核和发布流程能更新正式版本。

同一份报价还可以依赖不同主体的质量、库存和采购确认。经办人按岗位查看待办，显式展开获准字段。复核、发布和本地模拟发件都检查同一组依据。旧报价曾经送达时，系统保留更正提示。[跨主体协作、分支与十人交接](docs/prytaneia/coordination.md)给出了可运行的合成案例。

质检放行给生产后，可以另行指定一份报价，允许使用生产复核过的交期。任一来源失效，待发件会被拦下，已送达的旧件会留下更正提示。员工可在交班时标记自己的待办，返回时按现权取回变化。[交接与两级放行](docs/prytaneia/continuity.md)给出了操作流程和十人合成测试。[ERP 读取](docs/prytaneia/erp-contract.md)默认关闭。受信宿主可显式安装限权的库存预检适配器，当前仅经本机合成服务验证。查询成功也可能需要人工复核或缺少依据。单据上的计划日期不能直接当作可发承诺。

**个人交付更快时，团队还能及时核对吗？** [一张订单的对照实验](docs/prytaneia/coordination-window.md)让销售、仓库和货运各持有一份已批准的材料。变更交期后，合成流程在下次人工核对前拦下 12 次过期提交。若只变版本、交期未变，严格核验也多触发了 3 份复核。[按工作用途核对](docs/prytaneia/coordination-window.md#四什么时候可以不打扰员工)进一步区分变更的影响。只改内部备注，三份原决定都能保留。只改目的地，货运需要复核。这个能力限于明确配置了依据的本机合成流程。

**改一行备注，三个人都要重新确认吗？** [Office Git 按用途核对](docs/prytaneia/record-review.md)让 Hestia 逐次核对已登记的字段。在销售、仓库、货运的合成对照中，每 24 份材料有 16 份受影响。交付前的复核和交付后的更正都由 24 份减至 16 份。其余 8 份对应岗位的简报保持不变。普通文件仍按整版处理。

**两人同时改一份订单，怎样保留双方的工作？** [Office Git 三方核对](docs/prytaneia/record-merge.md)可以对比结构化草稿和正式版本。冲突留给业务负责人，互不覆盖的改动可准备成新稿。十人合成演练里，同样发布 36 项改动，等到发布前才生成和复核新稿，新增复核从 66 次降到 36 次。另见[近期技术观察与接入取舍](docs/prytaneia/technology-watch-20261220.md)。

**通知发出却没收到确认，能不能换个申请号再发？** [本机收件与企业微信 SDK 的两组对照](docs/prytaneia/notification-receipts.md)验证了这个风险。模拟收件箱从两份重复通知降到一份，原有的过期限制仍生效。没有接通真实企业账号。

**订单要 42 kg，仓库只有 9 kg，哪些人需要知道？** [微盘、订单核对和中断恢复](docs/prytaneia/office-pipelines.md)把原件、正式版本和库存核查连到同一次交班。十人合成验收中，三个相关岗位看见冲突，原件和库存明细仍只供受托员工查看。撤件后旧提醒消失。真实微盘与 ERP 尚未联网。

**交接后谁来核库存？** [十人五日演练](docs/prytaneia/workweek.md)中，质检把工作交给计划岗位。原经办人退出，新同事看到“核对库存”，销售和负责人看到“等待依据”。即使预检数量已经满足要求，正式放行仍由人决定。岗位变更、HTTPS 读取和中断恢复都使用原账本。验收用本机合成服务，未接入企业账号。

**怎样让十名员工各用自己的登录？** [企业工作区接入与复验](docs/prytaneia/enterprise-workspace.md)展示了个人登录、按任务授权的读取和中途撤权。合成订单需 42 kg，库存只有 9 kg。预检撤回后，质检重新核查，销售和负责人只看到等待依据。普通启动不连接企业服务。

**断网期间撤了库存权限，明早还能按旧数字报价吗？** [服务间核验和断线恢复](docs/prytaneia/service-recovery.md)让后端先查完撤销记录。库存依据失效后，质检重新核数，销售和负责人等待新依据。若同一库存版本出现两份相互矛盾的已核回件，依赖这份库存的报价一起暂停。

**库存先被占用再释放，原来的 42 kg 还算数吗？** [库存对接验收](docs/prytaneia/inventory-interop.md)重现了库存变化后回到相同数字和相同报文的情形。缺少可核实的新版本时，Hestia 保留订单并请人复核。对接方可在隔离环境验证授权、一次性读取和撤回。

**两张单各自够用，合起来却差 8 kg。** [跨订单库存联查](docs/prytaneia/stock-groups.md)让仓管逐单确认，再把缺口和受影响的报价交给有权协调全部订单的人。十人演练中，三人的工作清单发生变化，其余七人看到的内容和版本号都保持不变。Hestia 不替人决定优先供给谁。

## 获取这个版本

项目仓库为 [saigyujikingyo-png/prytaneia](https://github.com/saigyujikingyo-png/prytaneia)。以下命令取得上一版交期预警基线。联合供给演练从库存联调提交 `7bbbb369` 接续，使用独立研发分支 `codex/prytaneia-supply-risk-20261224`。本地验收包可能先于远端，复验时请按所交付的提交或源码包核对。历史分支和早期原型的界面及命令可能不同。

```sh
git clone --branch codex/prytaneia-delivery-watch-20261224 https://github.com/saigyujikingyo-png/prytaneia.git
cd prytaneia
```

## 直接验证后端

在 Linux 上使用 Python 3.10 或更高版本，以下合成验收只依赖标准库。在当前源码根目录运行。

```sh
umask 077
R=$(mktemp -d)
mkdir -m 700 "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
python3 -SB qa_backend.py --out "$R/backend.json"
cat "$R/backend.json"
python3 -ISB qa_office_pipelines.py --out "$R/csv.json"
python3 -ISB qa_pipeline_recovery.py --out "$R/recovery.json"
python3 -SB qa_host.py --out "$R/inventory.json"
python3 -SB qa_host_load.py --size-mib 4 --out "$R/overlap.json"
python3 -SB qa_coordination.py --out "$R/cases.json"
python3 -SB qa_continuity.py --out "$R/shift.json"
python3 -SB qa_delegation.py --out "$R/roles.json"
python3 -SB qa_commitments.py --out "$R/commitments.json"
python3 -SB qa_revalidation.py --out "$R/revalidation.json"
python3 -SB qa_records.py --out "$R/records.json"
cmp "$R/records.json" docs/prytaneia/records-samples.json
python3 -SB qa_intake.py --out "$R/intake.json"
cmp "$R/intake.json" docs/prytaneia/intake-samples.json
python3 -SB qa_order_signals.py --out "$R/signals.json"
cmp "$R/signals.json" docs/prytaneia/order-signals-samples.json
python3 -SB qa_shared_work.py --out "$R/shared.json"
cmp "$R/shared.json" docs/prytaneia/shared-work-samples.json
python3 -SB qa_dependency_map.py --out "$R/map.json"
cmp "$R/map.json" docs/prytaneia/dependency-map-samples.json
python3 -SB qa_impact_matrix.py --out "$R/matrix.json"
cmp "$R/matrix.json" docs/prytaneia/impact-matrix-samples.json
python3 -SB qa_followup.py --out "$R/followup.json"
cmp "$R/followup.json" docs/prytaneia/followup-samples.json
python3 -ISB -Werror qa_delivery_watch.py > "$R/delivery.json"
python3 -ISB -Werror qa_delivery_matrix.py > "$R/disclosure.json"
python3 -ISB -Werror qa_delivery_recovery.py > "$R/cuts.json"
python3 -ISB qa_model_candidates.py --out "$R/static.json"
python3 -SB qa_model_workload.py export --out "$R/office-prompts.jsonl"
```

另有[跨日交班及 HTTPS 故障验收](docs/prytaneia/workweek.md#怎样复验)，需要 OpenSSL 命令行生成一次性回环证书。

[后端验收程序](qa_backend.py) 在新建目录里初始化合成身份，启动只监听本机回环的服务。它通过 HTTP 验证授权、拒绝、正式发布、重启后取件、更正与撤权。原 [`office_web.py`](office_web.py) 命令继续作为 API 入口。业务请求使用 `POST /api/<操作>`，响应为 JSON 或经授权下载的文件字节。服务不提供首页、登录页或静态资源。

[旧双身份命令行夹具](docs/demo.md) 仅用于合成协议测试。其端口不能用作企业员工身份。[目标机演练](docs/prytaneia/target-host.md)已验证十个工位并行读取、双流阻塞时的撤权与交接，以及两张 RTX PRO 4000 Blackwell 之间的合成传输。[双卡切分实验](docs/prytaneia/tp2-results.md)比较 Qwen3.8 27B 稠密版、Gemma 4 31B IT 和 Qwen4 35B A3B。用合成订单测量十人并发下的响应时间、缺证误填和撤权后交付。生产接入尚未开放。[下载版本与复核方法](docs/prytaneia/tp2-run.md)提供逐文件摘要和离线计分入口。下文保留历史单卡实验。

## 引擎里的办公分支

这一版可以把中央服务直接接入 vLLM 的调度循环。采购更新交期后，中央撤下依赖旧日期的销售请求。在同一张 GPU 上，新请求可接过此前已计算的公共前缀，从变化处所在的显存页开始计算。其他员工继续自己的请求。

在合成订单中，改期请求有 408 个输入词元。排在它前面的 12 个其他办公任务把旧前缀挤出普通缓存后，原版需要重算 408 个，新调度器只算 88 个。关闭观测单独计时，同样的竞争条件下，改期到本机宿主返回首词的中位数从 28.74 ms 降到 21.89 ms。缓存充足时，两种调度器的首词中位数均约 23 ms。[引擎原理、逐项数据和启动命令](docs/engine-snapshots.md)

![两种调度器下的 GPU 输入计算量和实测首词耗时。每条细线对应一组配对工单，菱形标示中位数。](docs/assets/engine-snapshots.png)

## 多个调用方怎样协同

| 环节 | 运行时做什么 |
|---|---|
| 写入事实 | 按工单、主题和可见范围保存事件。写入者提交自己看到的上一版本，两人同时修改同一字段时会收到可处理的冲突。 |
| 开始推理 | 从同一个快照选择任务可读的事实，登记来源，公共部分排在个人输入之前。 |
| 生成中发生变化 | 只提升相关任务的版本。在接收流式文本和写入信箱时核对版本，过时草稿重新排队。 |
| 交付与重开 | 答复进入各自的持久信箱。更正引用原信件，等待条件和未完成任务可以跨进程重开。 |

实现分为 [SQLite 事务与调度](central.py)、[模型流式接口](inference.py) 和[双身份 JSON 夹具](office.py)。设计文档说明了提交边界、确认来源、隐私视图和前缀缓存各自负责的工作。[架构与取舍](docs/design.md)

## 一张 Blackwell 卡上的对照

在一张 RTX PRO 4000 Blackwell 上，两位模拟员工使用同一 Qwen3-8B-NVFP4。等两个请求均已返回首段模型文本，再由采购修改交期。六组配对中，十二份初始提示逐一对应。

![左图：按初始快照作答，12 项中 6 项正确、6 项过期；中央更新方案 12 项正确、0 项过期。右图：同一工单换员工命中 448/526 个输入词元，换工单命中 64/526。](docs/assets/blackwell-results.png)

中央方案多发了 **6 次模型请求**，恰好对应 **6 项受影响的任务**。无关任务重算 0 次。前缀缓存来自另一次六请求实验，两轮都按实际输入词元和引擎返回的命中数核对。实验衡量受控条件下的正确性及前缀复用，服务容量与长期表现还需按团队负载测量。[实测方法、数据与重跑命令](docs/blackwell.md)

上述历史实验使用同一团队、显式工单和主题、两个本机合成身份。企业接入还需通过组织的身份网关将调用方映射到获授权的项目和信箱。

## 许可

办公运行时和随附工程材料沿用 [Apache License 2.0](LICENSE)。模型和容器由使用者从各自发布方取得，版本与来源见 [第三方组件](THIRD_PARTY.md)。
