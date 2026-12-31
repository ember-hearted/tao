# 内置工具 `ask_user` 与单次审批

用户选择报告要「包含明细」，随后拒绝写入 `report.md`。模型会拿到这个偏好，文件保持原样。普通提问和权限审批共用输入通道，只有权限策略能发起审批。

## 模型提问

当答案会改变下一步操作，且上下文里找不到答案时，模型单独调用一次 `ask_user`。

```json
{"question":"报告要包含明细吗？","options":["仅汇总","包含明细","先给草稿","先不写"],"recommended":"包含明细"}
```

- `question` 必填，去除首尾空白后不能为空。省略 `options` 时接受自由文本，例如 `{"question":"报告写给谁看？"}`。
- 提供 `options` 时为 2 到 4 个非空且不重复的字符串，用 `recommended` 标注其中一个推荐选项。用户仍可选择选项原文或自行输入自定义回答；返回文本本身，不返回显示序号。Web 卡片在选项末尾固定提供「其他（自定义输入）」并给推荐项标「推荐」，终端在推荐项后显示「[推荐]」并直接输入文本作为自定义回答。

模型在原调用的 `toolResult.content` 里读到「用户回答: 包含明细」。`details` 记录 `{"status":"answered","answer":"包含明细"}`。跳过是正常结果，`details` 为 `{"status":"skipped"}`。回答不会另发为用户消息。问题与回答随会话保存，回放历史不会重新发起请求。

## 权限审批

[Permissions.authorize](../../src/agent/permissions.py) 在实际执行前检查工具名、参数和会话工作目录。按名 `deny` 和规则硬拒绝优先。审批通过也不能绕过已开启的独立沙箱。

| 模式 | 行为 |
| --- | --- |
| `read-only` | 仅向模型提供只读工具。扩展注册的写入和执行工具也隐藏。 |
| `workspace-write` | 工作区内完全放行，包括工作区里的 `.env`、`.git`、`.tao` 和 `temp/`；常见开发命令及管道直接执行。工作区外的读取照常允许，非读取操作和不能确认范围的命令直接拒绝，不询问。命令文本检查不隔离子进程，测试脚本也能产生副作用。 |
| `bypass` | 不限制工作区边界，不弹出审批。旧值 `full-access` 与 `danger-full-access` 并入此模式。 |
| `auto-review` | AI 审批。每次工具调用前由发出该调用的会话模型独立审查，返回 `low`、`medium`、`high` 风险与 `allow`、`deny`；低风险允许和中风险允许直接执行，中风险拒绝直接拒绝，只有高风险拒绝转人工，模型失败、超时、无效输出和其余拒绝都直接拒绝。可能误放行并增加用量。仅明确批准时按完全权限执行。没有交互通道则返回 `AUTO_REVIEW_DENIED`。设置 `auto_review` 控制这一档是否出现在审批选择器，默认隐藏。 |

[审查器](../../src/agent/review.py) 不提供工具，不回放主对话。授权只取当前用户输入原文，采用排队消息后改用新原文。项目说明、技能展开内容、工具结果和模型生成的派单都不能提供授权。工具参数和工作目录是待审数据。后台投递没有前台用户授权时不会自动执行。嵌入方投递非用户消息时传 `trusted_input=False`。

审查器只接受一个 JSON 对象，键为 `risk`、`decision` 和可选的 `reason`。有效组合是 `low`+`allow`、`medium`+`allow`、`medium`+`deny`、`high`+`deny`；其他组合按无效输出拒绝。隐藏 `auto-review` 档位不改变已有会话：仍在用它的会话继续按 AI 审批执行，选择器保留当前档位，方便切到其他模式。

全局默认使用 `workspace-write`。会话继承工作区设置，工作区继承全局设置。详见[审批模式](../deployment.md#审批模式)。旧值 `ask` 对未声明的工具逐次确认。旧值 `allow` 保留原有写入边界和敏感命令确认。需要确认却没有通道时拒绝。

Bash 另有执行限制。直接访问受保护配置、进程环境或密钥变量的命令，在 `allow` 下仍要确认，不再直接拒绝。`ask` 下本来就要确认，因此这类命令也会弹出审批，而不是报安全策略失败。工作区里的 `src/agent` 等源码路径按普通命令处理。`bypass` 跳过确认与这类拦截。其余命令跟随全局或按名策略：`allow` 下自动执行，`ask` 下需要单次确认，无交互通道时拒绝。审批前应检查脚本实际内容。

普通回答即便是「同意」「yes」或 `allow_once`，也只是文本。权限层直接调用 `confirm(name, args)`，不经过模型，不产生嵌套工具调用。拒绝时原工具返回权限错误。批准后仍要经过插件钩子。若参数与审批快照不同，循环拒绝执行。批准只对本次调用有效，不修改会话或全局审批设置。

## 终端

`tao run` 共用一条输入队列。出现 `[提问]` 时输入文本、选项序号或 `/skip`；带选项时也可直接输入自定义回答，空行保留原问题。出现 `[confirm]` 时核对工具名、参数和工作目录，输入 `y` 或 `yes` 允许本次，回车拒绝。待答时输入不会作为插话发给模型。Ctrl+C 中止本轮，`/quit` 退出。全屏 TUI 同样显示推荐标记，接受选项编号或任意自定义回答。

## Web 协议

内置页面在 `POST /api/chat` 请求体中带 `"interactive":true`，只对本轮启用。旧客户端不传时不等待。初建和重建会话共用同一装配逻辑。自动唤醒不沿用上一轮的声明。

`GET /api/overview` 返回当前 `session_id` 和 `pending_interaction`。没有请求时后者为 `null`。`tool_start` 早于审批登记，页面会在运行中补查，刷新或断线重连也能找回待答请求。

| `kind` | `pending_interaction` 中的展示字段 | 可提交的回应 |
| --- | --- | --- |
| `question` | `question`、`options`、`recommended`，`options` 是 2 到 4 个推荐选项，可为空数组 | `{"action":"answer","answer":"包含明细"}` 或 `{"action":"skip"}` |
| `approval` | `tool`、`arguments`，工作目录见 `workspace.path` | `{"action":"allow_once"}` 或 `{"action":"deny"}` |

用同源 JSON 向 `POST /api/interactions/respond` 发送回应。每次都带上当前 `session_id` 和待答请求的 `request_id`。例如：

```json
{"session_id":"当前会话 ID","request_id":"卡片的请求 ID","action":"deny"}
```

[WebApp](../../src/app/web/handlers.py) 在事件循环内检查并消费请求。首个有效回答返回 `{"ok":true}`。重复、已过期或会话不匹配返回 409。回应类型错误、额外字段或空回答返回 400，原请求继续等待；带 `options` 的提问也接受不在列表里的自定义文本。`/api/steer` 和审批模式选择器都不能回答卡片。请求 ID 不是身份凭据，不要把未鉴权的服务暴露到公网。

## 运行时与生命周期

- [GeneralAgent](../../src/agent/general.py) 通过 [Interaction](../../src/agent/ask_user.py) 接收外壳的两个回调。`ask_user(Question)` 返回字符串或 `None`，`confirm(name, args)` 返回布尔值。仅普通交互主会话提供内置 `ask_user`。领队通过对话直接向用户提问。它是只读工具，默认放行，显式按名策略优先。`print`、定时任务、IM 投递和子代理不使用前台交互通道。扩展能用 `ExtensionAPI.ask_user` 走同一条提问通道，只提问，不发起审批。
- [循环](../../src/agent/loop.py) 在执行前拒绝混合调用批，逐条返回 `TOOL_REQUIRES_SINGLE_CALL`。仅按顺序执行不够，模型要等整批结束才能读到回答。
- 普通提问沿用 [JobManager](../../src/agent/jobs.py) 的工具期限，超时返回 `TOOL_TIMEOUT`。审批发生在计时之前，Web 单独等待 5 分钟，超时不放行。停止本轮会唤醒等待者，进程重启不恢复待答请求或许可。

## 验证

`tests/test_web_server.py` 覆盖真实 HTTP 服务、单次审批、拒绝、重复回应、跨会话提交、中止和非交互客户端。`tests/test_repl_features.py` 覆盖文本、单选、自定义回答、跳过、空行拒绝和混合调用批。`tests/test_ask_user.py` 覆盖选项数量、推荐标记和参数校验。`tests/js/ask-user.test.js` 覆盖 Web 卡片的推荐标记和自定义输入选项。`tests/test_loop.py` 验证审批后不能替换参数。
