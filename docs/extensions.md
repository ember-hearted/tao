# 扩展开发手册

扩展是放在目录里的 Python 文件. 外壳启动时加载这些文件, 调用每个文件的 `activate(api)`, 由它注册工具、命令、提示段和循环钩子. 本文说明加载规则、`activate` 能力面、各能力的契约和排查方法.

## 加载位置与顺序

`print`、`run`、`serve` 启动时按下面的顺序收集扩展目录:

1. 内置目录 `src/app/extensions`. 随外壳默认加载, 排在最前.
2. 命令行 `--extension <目录>`. 可重复, 按给出顺序排列.
3. 当前 `AgentProfile.extensions` 声明的目录.
4. 用户目录 `~/.tao/extensions`. 目录存在时加入.
5. 项目目录 `<cwd>/.tao/extensions`. 根取自会话工作目录. 目录存在时排在最后.

同一解析路径只保留第一次出现. 不存在的全局或项目目录直接跳过, 不报错. 内置扩展先注册, 重名时内置名优先: 后加载的同名扩展被整体拒绝.

加载器对每个目录做这些事:

- 只扫描顶层 `*.py` 文件, 不进入子目录. 文件名以 `_` 开头的跳过.
- 目录不需要是 Python 包, 加载器也不会把目录加入 `sys.path`.
- 目录内文件按文件名排序加载. 每个文件作为独立模块 `tao_extension_<文件名>_<序号>` 加载, 模块必须定义可调用的 `activate(api)`. `activate` 的返回值被忽略.
- 注册先写进临时草稿. `activate` 正常返回后才并入注册表. 导入失败、缺少 `activate` 或 `activate` 抛错时, 整个扩展的注册被丢弃, 错误记入 `ExtensionRegistry.errors`, 其它扩展继续加载.

这里的目录顺序和文件顺序就是钩子处理器的执行顺序, 也是重名判定的先后.

加载错误在每次构造 Runtime 时逐条写到 stderr (`print`、`run`、`serve` 启动与 Web 切换、新建会话重建都算), 每行格式如下; Web 的 `/api/settings` 另把这些错误放进 `extension_errors`, 页面逐条弹提示:

```text
[extension] <路径>: <错误>
```

错误文本由异常类型和消息组成. 模块缺少入口时, 错误文本是 `模块缺少 activate(api) 函数`. 没有错误时不输出.

工具名、命令名和快捷动作 id 在整个扩展注册表里唯一. 后加载的扩展与已加载扩展重名时, 整个扩展被拒绝并记入 `errors`, 先加载的保持不变. 提示段同名时的规则相反, 后加载的覆盖先加载的. 扩展工具与 profile 或内置工具重名时, 构造 Runtime 会报 `工具名重复`.

扩展在构造 Runtime 时加载一次. 改完扩展文件或技能目录后, 在 Web、TUI 或 REPL 发 `/reload` 重载当前会话的 Runtime: 重新读取扩展文件与技能目录, 工具、命令、提示段与钩子随之更新. 运行中的轮次会拒绝重载, Web 返回 409, REPL 提示本轮结束后再试. `/reload` 不会重新导入 tao 自身的包模块 (`src/ai`、`src/agent`、`src/workspace`、`src/app`), 改了这些代码仍需重启进程.

直接构造 `Runtime` 时只加载传入的 `extensions`. 直接构造 `GeneralAgent` 时, 传入 `extensions` 就用传入值, 没有传时加载 `profile.extensions`. 内置目录与 `~/.tao/extensions`、`<cwd>/.tao/extensions` 由 `app` 外壳的 `merge_extension_dirs` 追加, 内置目录排在最前.

## 完整示例

把下面的文件保存到 `~/.tao/extensions/hello.py`:

```python
from __future__ import annotations

from ai.message import JsonValue
from ai.tool import (
    AbortHandle,
    JsonSchemaObject,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)
from agent.extensions import ExtensionAPI, RegisteredCommand, RegisteredSection
from agent.loop import BeforeToolCallContext, BeforeToolCallResult


class HelloTool:
    name = "hello"
    label = "问候"
    description = "返回一条问候语, 不修改任何文件或外部状态."
    parameters = JsonSchemaObject(
        properties={
            "name": {"type": "string", "description": "要问候的名字"},
        },
        required=("name",),
    )
    constrained_sampling = None
    read_only = True
    category = "read"
    execution_mode = "parallel"
    output_schema = None
    prompt_snippet = "用 hello 向一个名字问好"
    prompt_guidelines = None

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        raw = params.get("name")
        if not isinstance(raw, str) or not raw.strip():
            return make_result("name 必须是非空字符串", is_error=True)
        name = raw.strip()
        return make_result(
            f"你好, {name}!",
            structured_content={"greeting": name},
        )


def ping(args: str) -> str:
    return f"pong: {args}" if args else "pong"


def guard(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult | None:
    del signal
    if context.tool_call.name == "hello" and context.args.get("name") == "blocked":
        return BeforeToolCallResult(block=True, reason="扩展不允许这个名字")
    return None


def activate(api: ExtensionAPI) -> None:
    api.register_tool(HelloTool())
    api.register_command(RegisteredCommand(name="ping", description="回显参数", handler=ping))
    api.register_section(
        RegisteredSection(
            name="hello_hint",
            order=1250,
            text="回答问候时用一句话.",
        )
    )
    api.on("before_tool_call", guard)
```

这个文件注册了只读工具 `hello`、命令 `ping`、提示段 `hello_hint` 和 `before_tool_call` 钩子.

1. 启动 `tao run`, 输入 `/commands` 会列出 `ping`, 输入 `/cmd ping hi` 输出 `pong: hi`.
2. 让模型调用 `hello`. 显式使用 `--approval ask` 时, `hello` 不在 default profile 的 `approvals` 里, 终端会先问 `[y/N]`. 内置网页会显示审批卡片，`print` 没有确认通道，会直接拒绝这次调用。 想不确认直接运行, 可以加 `--approval allow`, 或在外部 profile 里写 `approvals={"hello": "allow"}`.
3. 模型会在系统提示里看到 `hello_hint` 段. 当 `hello` 的 `name` 参数是 `blocked` 时, 钩子拦下调用并返回 `扩展不允许这个名字`.

## activate(api)

`activate(api)` 收到的对象满足 `agent.extensions.ExtensionAPI` 协议, 提供十四个成员:

| 成员 | 作用 |
| --- | --- |
| `register_tool(tool)` | 注册一个 `ai.tool.Tool` |
| `register_command(command)` | 注册一个 `RegisteredCommand` |
| `register_section(section)` | 注册一个 `RegisteredSection` |
| `register_quick_action(action)` | 注册一个在 Web 快捷槽和 TUI 的 `/actions` 中可用的 `QuickAction` |
| `send_message(text)` | 记录一条扩展消息 |
| `on(hook, handler)` | 给循环钩子挂一个处理器 |
| `cwd` | 当前工作目录 |
| `session_backend` | 当前会话后端, 没有会话时为 `None` |
| `session_path` | 当前会话文件路径, 没有会话时为 `None` |
| `session_entries()` | 返回当前会话分支的条目列表 |
| `append_record(kind, data)` | 向当前会话追加一条自定义记录 `kind`, 数据为 `data` |
| `spawn_subagent(task, *, name=None)` | 让宿主在后台派生一个子代理, 立即返回全名; 默认短名用 `reviewer` 前缀 |
| `ask_user(question)` | 用一个 `agent.ask_user.Question` 向前台用户提问, 返回回答文本; 用户跳过返回 `None` |
| `complete(instructions, prompt)` | 用当前会话模型做一次不带工具的补全; 失败、超时或空结果返回 `None` |

`cwd`、`session_entries()`、`append_record(kind, data)`、`spawn_subagent(task, *, name=None)`、
`ask_user(question)` 与 `complete(instructions, prompt)` 来自会话宿主. `Runtime` 没有会话时 `cwd` 退回 `"."`, `session_entries()` 返回空列表, `append_record` 抛 `RuntimeError("当前宿主不支持会话记录写入")`, `spawn_subagent` 抛 `RuntimeError("当前宿主不支持子代理")`, `ask_user` 抛 `RuntimeError("当前宿主不支持向用户提问")`, `complete` 抛 `RuntimeError("当前宿主不支持模型补全")`. 写记录类扩展只在带会话的宿主上有用. 直接构造 `ExtensionDraft()` 且不传宿主时行为相同.

`spawn_subagent` 只有带会话、启用子代理且扩展从路径加载的 `GeneralAgent` 才接入后台子代理管理器。传入预加载的 `ExtensionRegistry`、关闭子代理或其它宿主没有这个能力时，调用会抛出 `RuntimeError("当前宿主不支持子代理")`。领队模式下，成员会话不能通过扩展创建子代理。

子代理与父代理共享同一份 profile tools、扩展注册表、技能、权限与沙箱。子代理收尾时不向父会话追加完成通知，也不写任务板。

`ask_user` 与内置 `ask_user` 工具共用同一条前台提问通道, 卡片和终端输出形式相同. 只有带交互通道、从路径加载扩展的 `GeneralAgent` 才接入; `print`、后台定时任务、IM 投递、未声明 `interactive` 的 Web 请求或传入预加载 `ExtensionRegistry` 的 `GeneralAgent` 没有这个能力, 抛 `RuntimeError("当前宿主不支持向用户提问")`. `ask_user` 只提问, 不发起权限审批.

`complete` 用当前会话模型的流做一次不带工具的单轮补全: 第一条是 `instructions` 系统消息, 第二条是 `prompt` 用户消息. 30 秒超时; 模型失败、超时、空结果、答复没有正常收尾或带了工具调用都返回 `None`, 不报错, 也不落盘到会话. 与自动审批共用同一条单轮判定管道. 同样只有从路径加载扩展的 `GeneralAgent` 接入, 其它宿主抛 `RuntimeError("当前宿主不支持模型补全")`. 它会额外消耗一次模型用量.

`RegisteredCommand`、`RegisteredSection` 与 `QuickAction` 是 keyword-only 数据类, 构造时必须写参数名. `api.on` 接受的钩子名见[钩子](#钩子). 钩子处理器、命令处理函数和快捷动作处理器可以同步也可以异步.

## 工具

工具实现 `ai.tool.Tool` 协议. 不要求继承, 属性与方法对上即可.

| 成员 | 说明 |
| --- | --- |
| `name: str` | 模型调用时用的名字, 扩展之间唯一 |
| `label: str` | 界面展示名 |
| `description: str` | 发给模型的工具说明 |
| `parameters: JsonSchemaObject` | 参数的 JSON Schema 对象, 字段有 `properties`、`required`、`additional_properties` |
| `constrained_sampling: ConstrainedSampling \| None` | 约束采样配置, 不用时写 `None` |
| `read_only: bool` | 是否只读 |
| `category: "read" \| "write" \| "exec"` | 权限类别. `read` 要求 `read_only = True` |
| `execution_mode: "sequential" \| "parallel"` | 同批调度的执行方式. 相邻的只读 `parallel` 调用可并行, 其余调用按顺序执行并隔开前后两组 |
| `output_schema: JsonValue` | 成功结果的结构化 schema, 不声明时写 `None` |
| `prompt_snippet: str \| None` | 工具段里的一行摘要. 省略或空白时用 `description` 首行 |
| `prompt_guidelines: str \| None` | 规则段里的指引, 按行拆成条目 |

工具还要实现两个方法:

- `prepare_arguments(args)` 把模型给的参数归一成 `dict[str, JsonValue]`. 协议要求这个方法. 当前循环不会调用它, 模型给的 arguments 会直接进入 `execute` 的 `params`, 参数校验放在 `execute` 里做.
- `async execute(tool_call_id, params, context, on_update=None) -> ToolResult`. 返回 `ToolResult`, 通常用 `ai.tool.make_result` 构造. `on_update` 与 `context.on_update` 是同一个进度回调, 传入部分 `ToolResult` 会产生 `tool_execution_update` 事件, 循环按 100 毫秒节流.

`make_result` 的常用参数有 `content` (文本或 `ToolResultContent` 列表)、`is_error`、`details` (给界面和存储看, 不发给模型)、`structured_content` (给程序化调用者)、`images`、`usage`、`terminate` 和 `duration_ms`. 循环会用实测耗时覆盖 `duration_ms`.

`execute` 抛出的异常会变成 `is_error=True` 的工具结果, 文本是异常消息. 超时异常的结果带 `details={"code": "TOOL_TIMEOUT"}`.

`context` 是 `ai.tool.ToolContext`:

| 字段 | 说明 |
| --- | --- |
| `cwd: str` | 当前工作目录 |
| `signal: AbortHandle` | 中止信号, 有 `aborted` 属性和 `add_listener(listener)` 方法 |
| `on_update: ToolUpdate \| None` | 进度回调 |
| `session_id: str \| None` | 会话 id, 会话首条事件落盘前可能为 `None` |
| `provider: str \| None` | 当前供应商 |
| `model: str \| None` | 当前模型 |

### 工具权限

扩展工具注册后不会自动获得审批. 权限检查按下面的顺序执行:

1. `read-only` 隐藏并禁用 `write` 与 `exec` 类别的工具，包括扩展工具。
2. profile 的 `approvals` 按名 `deny` 永远拒绝。`workspace-write` 工作区内直接放行，工作区外的非读取操作直接拒绝，按名 `allow` 不能跳过边界检查。
3. `bypass` 跳过确认。`auto-review` 即使对按名 `allow` 的工具也会调用模型审查，低中风险允许直接执行，只有高危询问用户。其他模式的兼容语义见[权限审批](internals/ask-user.md#权限审批)。

需要确认时, 有确认通道的外壳会询问, 例如 `run` 的 REPL 显示 `[confirm]` 和 `[y/N]`. 内置网页会显示工具名和参数，允许或拒绝本次调用。`print`、未启用交互的 Web 请求和后台任务没有确认通道，会直接拒绝。 默认 profile 的 `approvals` 只列了内置工具, 没有扩展工具名.

要在 `print` 或 `serve` 的 `ask` 模式下直接运行扩展工具, 在外部 profile 里声明:

```python
from agent.profile import AgentProfile

profile = AgentProfile(name="hello", approvals={"hello": "allow"})
```

也可以启动时加 `--approval allow`. Bash 另受[命令审批限制](internals/ask-user.md)。扩展自身不能给自己授权: `ExtensionAPI` 没有审批接口, 审批只来自 profile、启动参数或外壳设置. `before_tool_call` 在权限检查之后运行, 只能拦下已经放行的调用, 不能放行被拒绝的调用.

## 命令

命令用 `RegisteredCommand` 声明, 通过 `api.register_command` 注册:

```python
from agent.extensions import ExtensionAPI, RegisteredCommand


def echo(args: str) -> str | None:
    return args or None


def activate(api: ExtensionAPI) -> None:
    api.register_command(RegisteredCommand(name="echo", description="原样回显参数", handler=echo))
```

`RegisteredCommand` 的字段是 `name`、`handler` 和可选的 `description`, 都用关键字参数传入. `handler` 收到 `/cmd` 后面第一个空格之后的剩余文本, 返回 `str` 或 `None`, 可以同步也可以异步. 返回 `None` 或空串时不输出文字.

终端 REPL 用 `/commands` 列出扩展命令, 用 `/cmd <名字> [参数]` 执行:

- `/commands` 按名字排序列出扩展命令和描述; 没有扩展命令时输出 `没有可用的扩展命令`.
- `/cmd` 没有名字时输出 `用法: /cmd <名字> [参数]`; 名字不存在时输出 `未知命令: <名字>`.
- 处理器抛异常时输出 `命令 <名字> 失败: <错误>`, 会话继续运行.

TUI 的 `/commands` 列出扩展命令。输入 `/cmd` 和空格，再按 Tab 补全命令名，Enter 执行。

Web 外壳的 `/api/commands` 包含扩展命令, 类型标为 `extension`; `/commands` 的文本列表也会列出它们. 网页输入框补全把它们显示为 `/cmd <名字>` 并标注「扩展」. 输入 `/cmd` 调用同一个处理函数, 输出放进 Web 响应.

## 提示段

提示段用 `RegisteredSection` 声明, 通过 `api.register_section` 注册:

```python
from agent.extensions import ExtensionAPI, RegisteredSection


def activate(api: ExtensionAPI) -> None:
    api.register_section(
        RegisteredSection(
            name="reply_style",
            order=1250,
            text="回答控制在三句话以内.",
        )
    )
```

`RegisteredSection` 的字段是 `name`、`order`、`text` (默认空串) 和 `complete` (默认 `False`), 都用关键字参数传入.

扩展段与默认段按 `order` 升序渲染, 同序按段名升序, 空文本段不出现, 段之间空一行. 默认段的 `order` 定义在 `src/agent/prompt.py`:

| 段名 | order | 内容 |
| --- | --- | --- |
| `preamble` | -1000 | 开头提示 |
| `tools` | 1000 | 工具清单 |
| `rules` | 1100 | 规则 |
| `docs` | 1200 | 仓库文档提示, 只在 tao 仓库内出现 |
| `addendum` | 1300 | 默认空, 留给追加内容 |
| `project_context` | 1400 | 占位; 正文由 Runtime 作为 user 消息注入 |
| `skills` | 1500 | 技能清单 |
| `cwd` | 1600 | 工作目录 |

要插到两段之间, 给新段一个落在两者之间的 `order`, 例如 `1250` 位于 `docs` 与 `addendum` 之间. 也可以直接把文字放进默认空段 `addendum`.

同名段由后注册的覆盖先注册的, 默认段名也一样. 内置 `tools` 段会在构建 Runtime 时按当前工具集重新生成, 不要用扩展段覆盖它.

`complete=True` 表示独占段. 所有已加载扩展里最多只能有一个 `complete` 段. 已有一个 complete 段时, 另一个扩展再注册不同名的 complete 段, 该扩展加载失败并记入 `errors`; 同名 complete 段按同名规则覆盖. 出现 complete 段时, 系统提示只渲染它的正文, 默认八段和会话里此前持久化的段都不再出现.

## 快捷动作

快捷动作通过 `api.register_quick_action` 注册, 显示在 Web 输入框上方的快捷槽里, 排在 PR 模式、人话模式和智能对齐之后. 每个快捷动作要么是点击触发一次的按钮, 要么是按会话保存状态的开关. TUI 通过 `/actions` 选择并执行动作，开关旁显示当前状态。`print` 与 `run` 不显示快捷槽。

| 字段 | 说明 |
| --- | --- |
| `id: str` | 唯一 id. 以小写字母开头, 只能含小写字母、数字、`-` 和 `_`, 最长 64 个字符 |
| `label: str` | 按钮文字, 非空; 通过 `ctx.send_message` 发消息时还要求单行且不超过 80 字, 用作界面标签 |
| `description: str` | 悬停提示, 默认空串. 为空时不显示提示 |
| `icon: str \| None` | 可选短文本或符号, 显示在文字前 |
| `kind: "button" \| "switch"` | `button` 点击触发一次; `switch` 是会话级开关. 默认 `button` |
| `prompt: str` | 只有 `switch` 可设置。开关开启时按配置的时机生效，默认空串 |
| `at_loop_end: bool` | 默认 `False`，提示用于主代理普通请求。设为 `True` 后只在生成最终答复前注入提示，要求 `kind="switch"` 且 `prompt` 非空 |
| `clear_prompt_on_disable: bool` | 默认 `True`。关闭后停止注入，并清理已写入提示的独立同文段落，不改其他句子中的相同字词。设为 `False` 时，首次开启后即使关闭或重开会话，仍按原时机注入。仅带非空 `prompt` 的开关可设为 `False` |
| `handler` | 点击或切换时调用, 同步或异步均可. 返回文本时作为输出显示在对话区, 返回 `None` 时不输出 |

`handler` 收到 `QuickActionContext`:

| 成员 | 说明 |
| --- | --- |
| `id` | 本次动作的 id |
| `active` | `switch` 的新状态; `button` 恒为 `False` |
| `cwd` | 当前工作目录 |
| `session_id` | 当前会话 id, 可能为 `None` |
| `provider`、`model` | 调用开始时的供应商与模型; `set_model` 成功后会同步更新 |
| `await ctx.run_command(name, args="")` | 调用一条已注册的扩展命令, 返回命令输出文本或 `None`. 未知命令抛异常 |
| `await ctx.set_model(provider, model)` | 切换当前会话的供应商与模型. 走 Web 的流工厂验证, 失败保留原模型 |
| `ctx.send_message(text)` | 网页按普通用户消息提交，完整文本写给模型，界面只显示按钮文字 `label`，文本原样留在会话文件可溯源。TUI 将多条文本按换行拼入草稿，用户可编辑后按 Enter 发送。文本会去掉首尾空白，空文本抛异常 |

`switch` 的状态按会话保存为自定义条目 `tao.quick.<id>`, 重开会话或切换回来时恢复; 提示仅作用于主代理。 `button` 没有保存的状态. 状态在 `handler` 成功返回后写入; `handler` 抛异常时状态不变. 运行中也能触发快捷动作。普通开关状态改变时，模型会在下一次请求中收到变更提醒。收尾开关的名称和提示不会随变更提醒发送。关闭开关且 `clear_prompt_on_disable` 为 `True` 时，提示词也会从提示段里移除。若异步处理器执行期间切换会话，原处理器不能再修改新会话的模型或开关。

启用智能对齐后，主代理或领队在收到新用户输入的首次请求中正常执行 `prepare_request`，随后临时增加 `align_request` 和使用说明。扩展已注册同名工具或权限明确拒绝该名称时，跳过内置声明。内部通知、派工和工具续跑不会触发对齐。

模型可直接答复或调用业务工具。选择对齐时，须在操作前单独调用一次 `align_request`，提供 `goal`、`problem` 和 `approach` 三个非空字符串。循环将它们按顺序合为带 `alignment: true` 的助手正文，随后继续执行。该信号不进入工具执行钩子，也不产生工具结果。重复、截断、参数无效或同批包含其他调用时停止本轮，同批操作均不执行。

启用人话模式或其他收尾开关后，主代理的执行请求会多一个内部工具 `finish`。模型准备好答复时单独调用 `finish({})`。如果同批还有其他工具，主代理先处理这些工具，再等待新的收尾信号。插话、排队消息和要求继续执行的钩子也优先于收尾。

收到有效信号后，主代理用当前会话上下文和工具结果发起一次无工具请求，直接生成最终答复。人话模式提示排在最前，其余收尾提示按注册顺序合并。收尾提示只写入 `phase=final_answer` 的会话请求头，不进入后续对话。请勿在提示中放入密钥。常规开关的提示仍然保留。

如果模型直接回答或不支持工具，Tao 保留这次答复，不再请求模型改写。答复开始后才打开的收尾开关也不会追溯处理已输出的内容。详见[模型配置](providers.md)。

Web 接口是 `POST /api/quick-actions`, 请求体为 `{"id": "<id>"}`. 对 `switch` 可以加 `"enabled": true|false` 指定目标状态, 不加则翻转当前状态. 返回 `{"ok": true, "output": ..., "send": [{"text": ..., "display": ...}], "settings": ...}`, 其中 `text` 是给模型的完整文本, `display` 是界面显示的按钮文字, `settings.quick_actions` 列出当前动作的 id、label、description、icon、kind、at_loop_end、clear_prompt_on_disable 与 active. 处理器异常返回 400 和错误文本, 不会让服务退出.

```python
from agent.extensions import ExtensionAPI, QuickAction, RegisteredCommand


def ping(args: str) -> str:
    return f"pong: {args}"


async def run_ping(ctx) -> str | None:
    return await ctx.run_command("ping", "hi")


async def fast_model(ctx) -> str:
    await ctx.set_model("faux", "faux-2")
    return f"已切到 {ctx.provider}/{ctx.model}"


def summarize(ctx) -> None:
    ctx.send_message("用三句话总结当前进展.")


def activate(api: ExtensionAPI) -> None:
    api.register_command(RegisteredCommand(name="ping", handler=ping))
    api.register_quick_action(
        QuickAction(
            id="ping-hi",
            label="Ping",
            icon=">",
            description="调用 ping 命令",
            handler=run_ping,
        )
    )
    api.register_quick_action(QuickAction(id="fast-model", label="换模型", handler=fast_model))
    api.register_quick_action(QuickAction(id="summarize", label="总结进展", handler=summarize))
    api.register_quick_action(
        QuickAction(
            id="terse",
            label="精简",
            kind="switch",
            prompt="用一句话概括主要结论。",
            at_loop_end=True,
        )
    )
```

## 钩子

`api.on(hook, handler)` 把处理器挂到七个循环钩子之一. 处理器可以同步也可以异步, 返回 awaitable 时循环会 await. 扩展处理器排在调用方自带的钩子之后: 先跑 `GeneralAgent` 的 `prepare_request` (普通会话的快捷开关提示) 和 `transform_context` (旧工具结果裁剪), 再按扩展加载顺序跑各扩展的处理器. 领队会话单独生成协调工具清单，不经过扩展的 `prepare_request`。同一扩展内按 `api.on` 调用顺序执行.

七个钩子的签名定义在 `src/agent/loop.py`:

| 钩子 | 处理器签名 |
| --- | --- |
| `to_llm` | `(messages: list[Message]) -> list[Message]` |
| `transform_context` | `(messages: list[Message], signal: AbortHandle) -> list[Message]` |
| `before_tool_call` | `(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult \| None` |
| `after_tool_call` | `(context: AfterToolCallContext, signal: AbortHandle) -> AfterToolCallResult \| None` |
| `prepare_request` | `(context: RequestContext, signal: AbortHandle) -> RequestUpdate \| None` |
| `prepare_next_turn` | `(context: TurnContext) -> TurnUpdate \| None` |
| `finish_turn` | `(context: TurnContext, signal: AbortHandle) -> TurnDecision \| None` |

表中的返回值是 await 之后的值. `TurnDecision` 是 `"continue"` 或 `"end"`.

### 钩子数据结构

- `RequestContext(messages, tools, model)`: `messages: list[Message]`, `tools: Mapping[str, Tool]`, `model: str`.
- `RequestUpdate(messages=None, tools=None, model=None)`: 只替换给出的字段.
- `TurnContext(message, tool_results, messages, new_messages)`: `message: AssistantMessage`, `tool_results: list[ToolResultMessage]`, `messages: list[Message]`, `new_messages: list[Message]`.
- `TurnUpdate(messages=None, model=None)`: 只替换给出的字段.
- `BeforeToolCallContext(tool_call, args, messages)`: `tool_call: ToolCall`, `args: dict[str, JsonValue]`, `messages: list[Message]`.
- `BeforeToolCallResult(block=False, reason=None, terminate=False)`.
- `AfterToolCallContext(tool_call, args, result, is_error, messages)`: `result: ToolResult`, `is_error: bool`, 其余字段同 `BeforeToolCallContext`.
- `AfterToolCallResult(content=None, details=未给, is_error=None, usage=None, terminate=None, structured_content=未给)`.

`AfterToolCallResult` 的 `details` 与 `structured_content` 用 `agent.Unset` 哨兵区分没有给和显式给 `None`. 不传表示保留原值, 显式传 `None` 表示清空.

### 合成语义

- `to_llm`: 按顺序串联, 前一个处理器的返回值是后一个的输入.
- `transform_context`: 按顺序串联, 每个处理器拿到当前消息列表和同一个 `AbortHandle`.
- `before_tool_call`: 所有处理器都会运行. 任一处理器返回 `block=True` 就阻止这次调用, `reason` 取第一个非空的原因, 任一阻止的处理器置了 `terminate=True` 时结果为 `True`. 全部放行时返回 `None`. 循环把阻止结果变成 `is_error=True` 的工具结果, 文本是 `reason`; `reason` 为空时用 `工具执行被阻止`. `terminate` 只在调用被阻止时带进结果.
- `after_tool_call`: 按顺序执行. 每个处理器看到的 `result` 是前面合并后的结果, `is_error` 同步更新. 返回 `None` 不修改结果. 返回 `AfterToolCallResult` 时按字段合并: `content` 非 `None` 时替换原内容, 若没有同时给 `structured_content` 则清空旧的结构化结果; `details` 与 `structured_content` 未给时保留, 显式 `None` 清空; `is_error`、`usage`、`terminate` 非 `None` 时覆盖; `duration_ms` 不能覆盖. 所有处理器都没返回覆盖时结果为 `None`.
- `prepare_request`: 按顺序执行. 后一个处理器看到前一个改过的 `messages`、`tools`、`model`, 后面返回的非 `None` 字段覆盖前面. 所有处理器都返回 `None` 时结果为 `None`; 只要有一个处理器返回了 `RequestUpdate`, 结果里只带被设置过的字段. 返回的 `messages` 替换当前消息列表, `tools` 替换本次及其后的工具映射, `model` 用于本次及其后的请求. 它在 `transform_context` 与 `to_llm` 之前运行.
- `prepare_next_turn`: 每个处理器拿到同一个本轮快照 `TurnContext`, 后面返回的非 `None` 字段覆盖前面. 返回的 `messages` 追加到上下文末尾, `model` 用于下一轮请求. 循环决定进入下一轮时才调用它.
- `finish_turn`: 按顺序执行, 最后一个非 `None` 的决定生效, 取 `"continue"` 或 `"end"`. 都返回 `None` 时沿用默认调度: 有工具结果或排队消息就继续, 否则结束.

`before_tool_call` 抛出的异常会让这次调用不执行, 返回 `is_error=True` 和异常消息. `after_tool_call` 抛出的异常会把原结果替换成错误结果. 其它钩子抛出的异常不会被循环吞掉, 会中断当前轮, 由 Agent 收成一条失败助手消息.

下面是一个只拦指定命令的 `before_tool_call` 处理器:

```python
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI
from agent.loop import BeforeToolCallContext, BeforeToolCallResult


def block_rm(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult | None:
    del signal
    if context.tool_call.name == "bash":
        command = context.args.get("command")
        if isinstance(command, str) and "rm -rf" in command:
            return BeforeToolCallResult(block=True, reason="扩展禁止 rm -rf")
    return None


def activate(api: ExtensionAPI) -> None:
    api.on("before_tool_call", block_rm)
```

## send_message

`api.send_message(text)` 把一条文本记进扩展注册表. `activate` 成功返回后, 文本出现在 `ExtensionRegistry.messages`, 嵌入方可以从 `runtime.extensions.messages` 读取. 当前的 `print`、`run`、`serve` 外壳不读取也不显示这些消息, 不要用它给用户输出.

```python
from agent.extensions import ExtensionAPI


def activate(api: ExtensionAPI) -> None:
    api.send_message("hello 扩展已加载")
```

## 安全与限制

- 扩展是可信的 Python 代码, 在 tao 进程内直接执行. 可选执行沙箱默认关闭, 不约束扩展本身. 只加载可信文件. 放进 `~/.tao/extensions` 或项目 `.tao/extensions` 的文件会随外壳启动自动加载.
- `execute`、钩子处理器、命令处理器和快捷动作处理器都跑在事件循环里. 同步的磁盘、网络、CPU 密集或子进程调用会卡住整个会话, 用 `asyncio.to_thread` 包起来.
- 长任务要响应取消. `ToolContext.signal` 和钩子的 `signal` 都是 `AbortHandle`: 读 `signal.aborted`, 或用 `signal.add_listener` 注册回调, 取消后尽快返回.
- `GeneralAgent` 装配的会话通过 `JobManager` 执行工具, 期限默认 300 秒. 工具类上的 `timeout_seconds` 或 `~/.tao/settings.json` 的 `tools.<名字>.timeout` 可以覆盖期限. 声明 `supports_background = True` 的工具才会进入后台任务机制.
- 内置 `bash` 工具把 `TAO_SESSION_ID`、`TAO_SESSION_PROVIDER`、`TAO_SESSION_MODEL`、`TAO_WORKSPACE` 注入子进程, 值来自 `ToolContext` 的 `session_id`、`provider`、`model`、`cwd`. 对应的会话字段为 `None` 时不注入该变量, `TAO_WORKSPACE` 总是取 `context.cwd`. `TAO_TEMP_DIR` 指向工作区下的 `temp` 目录. 扩展自己的子进程工具不在这个注入逻辑里, 需要自己从 `ToolContext` 取值放进 `env`.
- 扩展工具与内置工具走同一套执行流程: 权限检查、工具钩子、期限控制和结果记录没有为扩展单开路径.
- 扩展不能给自己授权. 审批只来自 profile、启动参数或外壳设置, `before_tool_call` 只能拦下已通过权限检查的调用.
- `complete=True` 的提示段会替换整份默认提示, 确认需要后再用.

## 排查

- **文件没有加载**: 确认目录在加载列表里, 文件名是 `.py` 且不以 `_` 开头, 文件在目录顶层而不是子目录, 模块里定义了可调用的 `activate(api)`. 不存在的目录会被静默跳过; 看一下启动时 stderr 有没有 `[extension]` 行.
- **stderr 出现 `[extension] <路径>: <错误>`**: 读错误类型和消息. 常见原因有导入失败、`SyntaxError`、`activate` 抛异常和缺少 `activate(api)`. 修好后重启进程.
- **工具或命令重名**: 后加载的扩展被整体拒绝并打印错误, 先加载的照常工作. 内置扩展排在最前, 同名时内置名优先. 扩展工具与 profile 或内置工具重名时, 构造 Runtime 报 `工具名重复: <名字>`.
- **工具调用返回 `权限不足: 工具 <名字> 需要人工审批, 但当前外壳没有确认通道`**: 当前是 `ask` 模式且外壳没有确认通道, 或 `allow` 下碰到需确认的敏感 bash. 在外部 profile 的 `approvals` 里给这个工具写 `"allow"`, 或启动时加 `--approval allow` / `--approval bypass`. `read-only` 模式下写和执行工具按类别拒绝, 需要写或执行时换审批模式.
- **修改扩展后行为没变**: 扩展只在构造 Runtime 时加载. 改完扩展或技能文件后发 `/reload` 重载当前会话; 运行中的轮次结束后再试. 改了 tao 自身的包模块 (`src/ai`、`src/agent`、`src/workspace`、`src/app`) 不会随 `/reload` 重新导入, 需要重启进程.
- **`/commands` 没有扩展命令或 `/cmd` 报 `未知命令`**: 命令没有注册, 或扩展加载失败. 检查扩展文件的 `activate` 与启动 stderr.
- **提示段没有出现**: 空文本段不渲染; 同名段被后注册的覆盖; 有 complete 段时其它段都不渲染. 名为 `tools` 的段会被当前工具集重新生成覆盖.
- **`send_message` 没有输出**: 这是预期行为. 外壳不显示这些消息, 嵌入方读 `runtime.extensions.messages`.
- **快捷槽没有自定义按钮**: 扩展必须加载成功并调用 `api.register_quick_action`; 检查启动 stderr 与 `/api/settings` 返回的 `quick_actions`. 重复 id 会让后加载的扩展整体被拒绝.
- **快捷动作返回 409**：确认网页和终端的当前会话，重新打开动作列表。
- **`append_record` 报 `当前宿主不支持会话记录写入`**: 当前 Runtime 或 `ExtensionDraft` 没有绑定会话. 带会话运行应用外壳, 或先用 `SessionHost(cwd=..., session=store)` 构造宿主.
- **`spawn_subagent` 报 `当前宿主不支持子代理`**: 宿主没有接入子代理管理器. 用带会话、启用子代理且从路径加载扩展的 `GeneralAgent` 运行; 预加载 `ExtensionRegistry`、`profile.subagents = False` 或直接构造 `ExtensionDraft()` 都不会接入.

## 相关文档

- [deployment.md](deployment.md) 部署领域 Agent
- [internals/ask-user.md](internals/ask-user.md) 提问与单次审批
- [README.md](README.md) 文档索引
