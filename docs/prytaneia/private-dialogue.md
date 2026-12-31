# 本人私聊的连续上下文

`office_private_dialogue.py` 提供中央宿主可挂载的双端文本服务。新建实例默认关闭。这个模块没有网络客户端、ERP 连接、邮箱权限和发送能力。既有客户端、手动入口、办理确认、查回执、授权和发布开关保持原样。

## 本地合成复现

在项目根运行以下命令即可验证编排。示例只用标准库与当前源码，回调依次返回两条合成文本。

```sh
python3 -SB -m unittest -v test_private_dialogue
python3 -SB - <<'PY'
from test_private_dialogue import pilot, result, trial

infer, seen = trial([result("可以按题材分区，或按取用频率分层。"),
                     result("常用书放中层，偶尔看的书放上层。")])
rows = pilot(infer, [("desk", "书架怎么理？"), ("wecom", "展开第二种。")],
             include_usage=True)
assert seen[1].context["history"][0]["text"] == rows[0]["text"]
assert rows[1]["decision"] == "accepted"
print(rows[1]["text"])
PY
```

每次 `pilot` 都从新的合成本人才可见的空会话开始。可指定带时区的 `at`、`budget` 和 `timeout`。夹具中的两个字符串只用来选择合成席位，正式服务不能把调用者送来的名字、设备标识或字典当作身份。

## 接入宿主

1. 在既有的 Desk 和企微单聊接收器内验证事件、租户、会话和重放保护。群、项目、附件、凭据和受限材料仍走原有隔离路径。明确命令、解绑、停止和卡片操作继续交原生处理器。普通短句与引文都走推理。
2. 中央只开一个 `PrivateDialogue(history_dir, policy_dir, owner, infer, enabled=True, create=首次初始化)`。两个根目录必须由服务账号持有，权限 0700，位于互不包含的私有目录中。SQLite 文件权限 0600。Linux 目录排他锁覆盖两个目录。恢复时不得切到 `create=True` 补库。
3. 宿主调用 `cursor = service.open(session)` 打开最近话题，传 `thread` 打开指定话题，或传 `new=True` 新建话题。以已核验的来源消息号和预期版本调用 `service.desk(session, cursor, source, text)` 或 `service.wecom(...)`。同来源重送返回已有状态。过期父版本先重开，询问尚有歧义的变化。原生入口不与影子规划同时出答。
4. 只向原来的私人会话交付。可信宿主调用 `envelope = service.begin(session, ticket)`，在屏显或每次交付前检查 `service.current(session, envelope)`，由同一出口锁保证检查与提交本地发送队列之间没有授权切换。完整确认后调用 `service.finish(session, envelope, True)`。中断传 `False`，结果未知只查 `status`。未交付内容不供另一端重放。已交付的纯文本才能通过 `history(session, thread, before=..., limit=...)` 恢复。明文只按当前授权显示给本人。
5. 关闭推理可用 `suspend()`，关闭进程前调用 `close()`。挂载开关由宿主持久化，回退前先停用并释放锁。崩溃后尚未确认的工作标记中断，历史会话不会主动恢复办理。模型无响应、返回格式不合规或资源不足时显示限制，手动通道保持独立。

### 受信接口

| 成员 | 约定 |
| --- | --- |
| `owner.cv` | 共享可重入锁。只覆盖本地授权、短事务及交付裁决。推理和明确请求的独立重读在锁外执行 |
| `owner.identity(session)` | 读取当前验证通过的 `Identity`，或返回空。两端共享租户、本人、私人空间及绑定代次。设备、渠道和每次登录修订各自核验。解绑或换绑增加代次。不得复用撤销过的绑定 |
| `owner.screen(session, text, direction)` | 对 `input` 和 `output` 执行私聊、凭据及敏感资料策略。返回受权依据的 `frozenset[Basis]`，纯文本可返回空集，拒绝时返回空值。依据为引用、版本和绝对日期。授权变化更新可见版本，撤销旧版本。派生回答继承全部选中依据 |
| `owner.private_terms(session, items)` | 在原话与历史中找出需要本轮别名的确切片段，返回 `frozenset[str]`。缺失、异常或无法安全标记时阻断。禁止披露的内容必须在 `screen` 就拒绝。别名只保护宿主识别出的片段 |
| `owner.budget(session)` | 可选的本人当前强度与总预算。缺省读取构造时的 `Budget` |
| `owner.project(session, basis)` | 仅供有权限的显式重读。返回受限文本与最终本地核验函数。权限减小、依据过期或来源不可用时屏蔽结果，不自动改查其他来源 |

这些授权与筛选回调须由宿主就地完成，不能依赖模型给出的身份。只有显式调用 `project` 可在锁外查询。动态业务内容经已有只读流程取得后，宿主可通过 `native_view` 留下获准的版本引用。`reopen_view` 在本人显式要求时由原生流程复查。重读结果不写回聊天历史，普通文字和换端不会触发查询。

## 给统一推理的投影

`infer(turn)` 是由宿主提供的同步回调。服务设最多四个并发推理，模型适配器须执行超时与令牌上限，并响应 `turn.cancelled`。超时不自动重发。回调不持有业务凭据，也不应把提示、原始私聊、别名映射或推理过程写入日志、公共检索或跨人缓存。

- 统一规划器可仅使用 `turn.context`，字段为 `day`、`revision`、`text`、`history`。每条历史包含 `revision`、`day`、`asked`、`text`、`kind`、`sources`。来源编号为本话题内的轮次序号。保留否定、数量、相对日期、修订及原话。授权片段中的敏感实体在同轮使用同一别名，下一轮重新生成。模型原样引用合法别名后仅由宿主还原，并重新筛选输出。
- 纯文本接口可以直接使用 `turn.messages` 和 `turn.schema`。受限答复为 `{"kind":"answer","text":"…"}` 或 `{"kind":"clarify","text":"…"}`。读、办理与查询回执等提议交独立工具流程，不可把模型 JSON 直接送入业务系统。这个模块不解释或执行模型计划。
- 历史最多选八轮，别名替换前总量控制在约 6400 个字符。优先保留最近原话、最多两条已标记的纠正或重点、最近的澄清及初始目标。用具体轮次定位依据，不以词表推断语义。日期使用北京时间。上下文不完整时由规划器追问。长对话全部授权原文仍可由本人分页查看。
- `turn.event` 只用于宿主关联。已发起推理、模型响应、采用结果、实际展示分别核对。不能把一个请求编号当作推理完成的证明。`Receipt.usage` 只记阶段、请求和实测档位、上限、实际生成量与耗时。兼容旧回调时实测值留空。

### 推理强度

`Budget(preference="auto", max_tokens=4096, fast_tokens=768)` 控制单次自然轮的生成量。员工显式选 `fast` 或 `deep` 时保持该档位。自动模式先给低成本额度。只有 `turn.offer_deep` 为真且真实首轮模型明确申请时，适配器才可回传下面的测量结果。统一规划器自行定义如何向模型表达加档提议，旧的纯文本答复模式保持原有格式。

```python
from office_private_dialogue import Measured

def infer(turn):
    observation = local_planner(
        turn.context, effort=turn.effort, max_tokens=turn.max_tokens,
        may_request_deep=turn.offer_deep, timeout=turn.timeout,
        cancelled=turn.cancelled,
    )
    return Measured(
        reply=observation.reply,
        effort=observation.actual_effort,
        tokens=observation.generated_tokens,
        pin=observation.retain_this_turn,
    )
```

上面的 `local_planner` 是宿主需实现的可信适配器。档位和令牌数取自运行时计量。模型可提议 `{"request_effort":"deep"}`，但无权提供实测数字。权限、预算、来源和设置重验通过后才允许追加一次深度推理。两次共享原时限及生成总量，第二次有独立事件号。超限、未实测或再次申请都停止，不静默重试。可选的 `pin=True` 仅提高本轮原话在后续上下文中的优先级，不能写入别的话题或授予权限。

## 恢复与验证边界

工作区设置调用 `memory(session, False)` 立即暂停私聊历史使用和积累，同时中断在途答复。恢复开启后只继续使用暂停前允许保留的内容。`memory(session, clear=True)` 提高独立清除代次并删去本人该绑定下的会话。暂停期间只保留防重和交付所需的元数据，临时文本不写入账本。默认保留期 30 天，待交付窗口 300 秒。过期清理在服务恢复和请求时进行。

独立的 `privacy.sqlite` 存储允许使用的代次、开关和不含内容的防重标记。恢复历史快照前必须保全当前隐私账本。缺失、错配、明显落后或权限异常均阻止开库。两个文件同时回滚无法仅靠这两个文件识别，运维必须单独保护最新隐私账本，禁止以业务记录重建已清除的话题。SQLite 文件不自带加密，正式托管须使用受控存储、备份和保留策略。

| 复验范围 | 合成覆盖 |
| --- | --- |
| G01、G02、G05 | 两个起始渠道、无 ERP 续聊、无上文、纯文本写作、唯一指代和歧义 |
| M01、M02 | 跨日、长历史、重启、并发纠正、旧父版本、重复消息、未完整显示和迟到答复 |
| M03、M04、M05 | 同机换人、组织或空间变化、解绑重绑、关闭和清除、快照恢复、撤权、部分可见与失效重读 |
| 统一规划输入与预算 | 原话别名和注入防护、手选档位、模型申请加档、预算上限、计量异常和再次鉴权 |

这些测试使用可控回调和合成目录，只验证私聊编排与拒绝路径。真实模型质量、GPU 速度、客户端交付、生产身份和业务工具另行验收。
