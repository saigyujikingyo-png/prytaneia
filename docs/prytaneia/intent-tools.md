# 本轮工具的受控预览和只读引用

这是给统一规划器接入的合成实现。尚未接入真实的模型、桌面、企微或日历。以下命令只在进程内运行合成测试。

```sh
python3 -SB -m unittest -v test_intent_tools
```

## 规划器的调用顺序

1. 宿主确认员工、授权代次、私有会话和修订，提供只含已准许内容的不可变 `Scope`。每次自然轮次使用新的 `Tools`，在宿主串行处理该轮。默认目录为空。首次语义判断之前不要为填目录而拉取新业务资料。
2. 给已获准的模型传 `catalog()` 和本轮必需的输入。只有模型决定自然语言意向。入口直接读取结构化提议，不向旧整句分类器征求一致性。
3. 宿主对模型 JSON 限长，拒绝重复字段，绑定本轮目录版本，再把只含 `tool` 和 `args` 的对象交给 `apply`。它返回一个仅限本实例的内存句柄。句柄、身份、权限、原始地址和目标版本都不交给模型。
4. 每次读回或显示前调用 `deliver(handle)`。只采用本次核验后的值。使用不变的授权证据，变更或过期时丢弃旧内容及其摘要。调用方另负责总时限、模型调用预算、匿名事件、收取真实回执及两端展示。
5. 记录实际行为和原始提议。所有工具都返回 `registered=false`、`writes=0`、`sends=0`，只覆盖本组件。工具的预览不能证明办理完成。原生操作结果不明时只查原回执。

```python
from office_intent_tools import Scope, Tools

# Synthetic clock and grant. Use a trusted live callback in the host.
scope = Scope("synthetic-turn-revision", 2000000060, ("reminder.preview",))
turn = Tools(lambda: scope, clock=lambda: 2000000000)
catalog = turn.catalog()
proposal = {"tool": "reminder.preview", "args": {"topic": "answers", "mode": "more"}}
handle = turn.apply(proposal)
view = turn.deliver(handle)
assert view["state"] == "clarify"
assert view["missing"] == ["source", "through"] and not view["registered"]
```

`current()` 必须实时重验，变化时更换绑定或拒绝。员工、组织、当前渠道连接、私聊、清除代次、修订、授权、工具目录变化均使原绑定失效。两端共享的进度要由宿主另行核对，不能互传内存句柄。按本轮已发布的最小信息构造目录。未授权模型时不传目录内容。匿名编号只在当前目录有效，不能用作长期身份。

| 工具 | 参数 | 返回及后续 |
| --- | --- | --- |
| `appointment.preview` | `subject`、`at` | 个人预约意向，时间需含日期、时分和 +08:00。缺项追问。没有日历执行能力。 |
| `reminder.preview` | `topic`、`mode`、`source`、`through` | 缺少的字段进入 `missing`。来源要由本人在原生核对时确认，含对象、范围和条件。期限按上海日期含当日，沿用原生 30 天限制。 |
| `precedent.recall` | 可选 `refs` | 列出本轮获准先例。模型再选择至多 3 个 P 编号。仅返回历史指针、时效与差异。不能作为本次事实或审批。 |
| `web.search` | `query` | 在已批准网页和同站链接中给出至多 16 项净化候选。字面匹配只是提示，不删除未命中项。检索词不上传。 |
| `web.select` | `refs` | 在最近一次已交付搜索菜单中选择 W 编号，连同已打开网页合计最多 3 页。仅有标题时明确 `link_only`，不能当成已经读过。 |

`clarify` 表示尚缺条件，`preview` 表示尚待核对，`read` 表示只读返回，`unavailable` 表示没有所需能力或证据，`denied` 表示没有通过本次校验。来源未覆盖时不得推断事实不存在。每轮最多 8 次提议，累计成功结果不超过 24 KiB，重复而无进展的调用停止。目录中的来源与先例各最多 12 项，`limited` 提示覆盖不全。

## 原生边界

- `office_intent_sources.watch_sources` 复用原生当前员工、两侧证据、单位、精确比较和来源时效。来源名称由宿主提供获准的脱敏标签，返回空值可隐藏。库存短缺、恢复和任意变化具有不同含义。当前原生条件不支持库存任意变化时保留 `change` 并标明 `supported=false`。不改变员工条件。
- 仅对已展示且仍有效的提醒预览，宿主可用 `native_intent(handle)` 取得原生 `routine` 提案。仍须原生预览、本人确认、现权及版本复验和正式回执，工具不会调用保存。
- `cases` 只使用本人当前获准的共同记录，检查最新确认及证据时效。当前事项和旧例分别验证。换人记录为差异。来源与先例的标签均须经过宿主的展示策略。旧结论和经办人姓名不送入模型。
- `site` 要求已有获准的原生 `Reader`，并另外核实模型可见范围。页面文字和标题均属于不受信内容。只在本轮选择且交付后，宿主才可用 `original(handle, ref)` 回到已授权的先例或网页。链接如需继续阅读仍走原生菜单、同站校验及原授权预算。组件不发请求。
- 合成测试使用真实条件比较、原生提案及网页选择逻辑。身份、证据源、先例投影和 HTML 渲染来自内存夹具。未验证线上模型理解、真实浏览器、实际登记、发送或两端交付。
