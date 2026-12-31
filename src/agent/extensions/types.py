"""扩展宿主的公共类型. 只定义形状, 不依赖加载器与注册表实现.

一个扩展是一个模块, 模块里有一个 activate(api) 函数. api 给出注册工具,
挂循环钩子, 注册命令, 注册快捷动作与发消息几件事. 钩子名与循环的七个钩子
一一对应, 处理器的签名直接复用 agent.loop 的钩子别名, 免得另造一套形状.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol, overload

from agent.ask_user import Question
from agent.entry import SessionEntry
from agent.loop import (
    AfterToolCallHook,
    BeforeToolCallHook,
    FinishTurnHook,
    PrepareNextTurnHook,
    PrepareRequestHook,
    ToLlmHook,
    TransformContextHook,
)
from agent.session import SessionBackend, SessionStore
from ai.message import JsonValue
from ai.tool import Tool

# 宿主接入的提问与单轮补全回调, 形状与 ExtensionAPI.ask_user / complete 一致.
type AskUserFn = Callable[[Question], Awaitable[str | None]]
type CompleteFn = Callable[[str, str], Awaitable[str | None]]

# 扩展能挂的循环钩子名. 顺序只用于文档, 不决定执行顺序.
type HookName = Literal[
    "to_llm",
    "transform_context",
    "before_tool_call",
    "after_tool_call",
    "prepare_request",
    "prepare_next_turn",
    "finish_turn",
]

# 所有钩子处理器的联合. 具体按钩子名区分, 见 ExtensionAPI.on 的各个重载.
type HookHandler = (
    ToLlmHook
    | TransformContextHook
    | BeforeToolCallHook
    | AfterToolCallHook
    | PrepareRequestHook
    | PrepareNextTurnHook
    | FinishTurnHook
)

# 命令处理器的返回值. 有文字就作为命令输出, None 表示只做副作用.
type CommandResult = str | None
type CommandHandler = Callable[[str], CommandResult | Awaitable[CommandResult]]

# 快捷动作的样式. button 点击触发一次, switch 是按会话保存状态的开关.
type QuickActionKind = Literal["button", "switch"]
type QuickActionResult = str | None
type QuickActionHandler = Callable[
    ["QuickActionContext"],
    QuickActionResult | Awaitable[QuickActionResult],
]
_QUICK_ACTION_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

# 扩展模块的 activate 函数形状. 返回值被忽略, 允许 None.
type ActivateFunction = Callable[["ExtensionAPI"], object]


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredCommand:
    """扩展注册的一条命令. 名字在注册表里唯一."""

    name: str
    handler: CommandHandler
    description: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredSection:
    """扩展注册的一个提示段. 名字在 draft 内唯一.

    order 决定渲染位置; complete=True 表示这一段独占整份提示.
    """

    name: str
    order: int
    text: str = ""
    complete: bool = False


class QuickActionContext:
    """一次快捷动作调用看到的上下文与宿主控制面.

    宿主在调用处理器前构造它. run_command / set_model / send_message 由
    当前外壳实现; 独立构造或外壳不提供对应能力时方法抛 RuntimeError.
    """

    def __init__(
        self,
        *,
        id: str,
        active: bool,
        cwd: str,
        session_id: str | None,
        provider: str,
        model: str,
        run_command: Callable[[str, str], Awaitable[str | None]] | None = None,
        set_model: Callable[[str, str], Awaitable[None]] | None = None,
        send_message: Callable[[str], None] | None = None,
    ) -> None:
        self.id = id
        self.active = active
        self.cwd = cwd
        self.session_id = session_id
        self.provider = provider
        self.model = model
        self._run_command = run_command
        self._set_model = set_model
        self._send_message = send_message

    async def run_command(self, name: str, args: str = "") -> str | None:
        """调用一条已注册的扩展命令, 返回命令输出文本."""
        if self._run_command is None:
            raise RuntimeError("当前外壳不支持快捷动作调用命令")
        return await self._run_command(name, args)

    async def set_model(self, provider: str, model: str) -> None:
        """切换当前会话的供应商与模型."""
        if self._set_model is None:
            raise RuntimeError("当前外壳不支持快捷动作切换模型")
        await self._set_model(provider, model)

    def send_message(self, text: str) -> None:
        """把一条用户消息排到本次动作之后发送."""
        if self._send_message is None:
            raise RuntimeError("当前外壳不支持快捷动作发送消息")
        self._send_message(text)


@dataclass(frozen=True, slots=True, kw_only=True)
class QuickAction:
    """扩展注册在输入框上方快捷槽里的一项.

    kind="button" 是点击触发一次的按钮; kind="switch" 是会话级开关, 状态按
    会话保存. prompt 默认作用于主代理普通请求, at_loop_end=True 时只用于
    生成最终答复. clear_prompt_on_disable=True 时关闭开关会清掉提示里残留的这段
    提示词, False 时保留. handler 在点击或切换时调用, 返回文本作为输出显示.
    """

    id: str
    label: str
    description: str = ""
    icon: str | None = None
    kind: QuickActionKind = "button"
    prompt: str = ""
    at_loop_end: bool = False
    clear_prompt_on_disable: bool = True
    handler: QuickActionHandler | None = None

    def __post_init__(self) -> None:
        if _QUICK_ACTION_ID.fullmatch(self.id) is None:
            raise ValueError("快捷动作 id 只能由小写字母、数字、- 和 _ 组成, 且以小写字母开头")
        if not self.label.strip():
            raise ValueError("快捷动作 label 不能为空")
        if self.kind not in ("button", "switch"):
            raise ValueError(f"未知快捷动作类型: {self.kind!r}")
        if self.prompt and self.kind != "switch":
            raise ValueError("只有 switch 快捷动作可以设置 prompt")
        if type(self.at_loop_end) is not bool:
            raise ValueError("at_loop_end 必须是布尔值")
        if self.at_loop_end and (self.kind != "switch" or not self.prompt.strip()):
            raise ValueError("at_loop_end 需要带非空 prompt 的 switch 快捷动作")
        if type(self.clear_prompt_on_disable) is not bool:
            raise ValueError("clear_prompt_on_disable 必须是布尔值")
        if not self.clear_prompt_on_disable and (self.kind != "switch" or not self.prompt.strip()):
            raise ValueError("clear_prompt_on_disable 需要带非空 prompt 的 switch 快捷动作")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtensionError:
    """一个加载失败的扩展. 记录路径与原因, 不中断其它扩展."""

    path: str
    error: str


class SubagentSpawner(Protocol):
    """宿主接入的子代理派生函数, 形状与 ExtensionAPI.spawn_subagent 一致."""

    async def __call__(self, task: str, *, name: str | None = None) -> str: ...


class ExtensionHost(Protocol):
    """扩展能看到的会话宿主能力: 当前工作目录, 会话条目与记录写入."""

    cwd: str

    @property
    def session_backend(self) -> SessionBackend | None: ...

    @property
    def session_path(self) -> str | None: ...

    def session_entries(self) -> list[SessionEntry]: ...

    def append_record(self, kind: str, data: JsonValue) -> None: ...

    async def spawn_subagent(self, task: str, *, name: str | None = None) -> str: ...

    async def ask_user(self, question: Question) -> str | None: ...

    async def complete(self, instructions: str, prompt: str) -> str | None: ...


class SessionHost:
    """绑定一个会话存储的宿主实现. 没有会话时读为空, 写入报错."""

    def __init__(self, cwd: str, session: SessionStore | None = None) -> None:
        self.cwd = cwd
        self._session = session
        self._spawner: SubagentSpawner | None = None
        self._asker: AskUserFn | None = None
        self._completer: CompleteFn | None = None

    def set_spawner(self, spawner: SubagentSpawner | None) -> None:
        """接入子代理派生能力; 不设或 None 时 spawn_subagent 报不支持."""
        self._spawner = spawner

    def set_asker(self, asker: AskUserFn | None) -> None:
        """接入前台提问通道; 不设或 None 时 ask_user 报不支持."""
        self._asker = asker

    def set_completer(self, completer: CompleteFn | None) -> None:
        """接入会话模型的单轮补全; 不设或 None 时 complete 报不支持."""
        self._completer = completer

    @property
    def session_backend(self) -> SessionBackend | None:
        return None if self._session is None else self._session.backend

    @property
    def session_path(self) -> str | None:
        return None if self._session is None else str(self._session.path)

    def session_entries(self) -> list[SessionEntry]:
        if self._session is None:
            return []
        return self._session.branch()

    def append_record(self, kind: str, data: JsonValue) -> None:
        if self._session is None:
            raise RuntimeError("当前宿主不支持会话记录写入")
        self._session.append_custom(kind, data)

    async def spawn_subagent(self, task: str, *, name: str | None = None) -> str:
        if self._spawner is None:
            raise RuntimeError("当前宿主不支持子代理")
        return await self._spawner(task, name=name)

    async def ask_user(self, question: Question) -> str | None:
        if self._asker is None:
            raise RuntimeError("当前宿主不支持向用户提问")
        return await self._asker(question)

    async def complete(self, instructions: str, prompt: str) -> str | None:
        if self._completer is None:
            raise RuntimeError("当前宿主不支持模型补全")
        return await self._completer(instructions, prompt)


class ExtensionAPI(Protocol):
    """扩展在 activate 里拿到的能力面.

    钩子按名字注册, 处理器签名与循环的钩子一致. 同一个钩子可以注册多个
    处理器, 注册表按注册顺序合成一个交给循环.
    """

    @property
    def cwd(self) -> str: ...

    @property
    def session_backend(self) -> SessionBackend | None: ...

    @property
    def session_path(self) -> str | None: ...

    def session_entries(self) -> list[SessionEntry]: ...

    def append_record(self, kind: str, data: JsonValue) -> None: ...

    async def spawn_subagent(self, task: str, *, name: str | None = None) -> str: ...

    async def ask_user(self, question: Question) -> str | None: ...

    async def complete(self, instructions: str, prompt: str) -> str | None: ...

    def register_tool(self, tool: Tool) -> None: ...

    def register_command(self, command: RegisteredCommand) -> None: ...

    def register_section(self, section: RegisteredSection) -> None: ...

    def register_quick_action(self, action: QuickAction) -> None: ...

    def send_message(self, text: str) -> None: ...

    @overload
    def on(self, hook: Literal["to_llm"], handler: ToLlmHook) -> None: ...

    @overload
    def on(self, hook: Literal["transform_context"], handler: TransformContextHook) -> None: ...

    @overload
    def on(self, hook: Literal["before_tool_call"], handler: BeforeToolCallHook) -> None: ...

    @overload
    def on(self, hook: Literal["after_tool_call"], handler: AfterToolCallHook) -> None: ...

    @overload
    def on(self, hook: Literal["prepare_request"], handler: PrepareRequestHook) -> None: ...

    @overload
    def on(self, hook: Literal["prepare_next_turn"], handler: PrepareNextTurnHook) -> None: ...

    @overload
    def on(self, hook: Literal["finish_turn"], handler: FinishTurnHook) -> None: ...


class Extension(Protocol):
    """扩展模块的形状. 只要有可调用的 activate, 模块就满足它."""

    activate: ActivateFunction


__all__ = (
    "ActivateFunction",
    "AskUserFn",
    "CommandHandler",
    "CommandResult",
    "CompleteFn",
    "Extension",
    "ExtensionAPI",
    "ExtensionError",
    "ExtensionHost",
    "HookHandler",
    "HookName",
    "QuickAction",
    "QuickActionContext",
    "QuickActionHandler",
    "QuickActionKind",
    "QuickActionResult",
    "RegisteredCommand",
    "RegisteredSection",
    "SessionHost",
    "SubagentSpawner",
)
