"""扩展宿主的公共类型. 只定义形状, 不依赖加载器与注册表实现.

一个扩展是一个模块, 模块里有一个 activate(api) 函数. api 给出四件事:
注册工具, 挂循环钩子, 注册命令, 发消息. 钩子名与循环的七个钩子一一对应,
处理器的签名直接复用 agent.loop 的钩子别名, 免得另造一套形状.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol, overload

from agent.loop import (
    AfterToolCallHook,
    BeforeToolCallHook,
    FinishTurnHook,
    PrepareNextTurnHook,
    PrepareRequestHook,
    ToLlmHook,
    TransformContextHook,
)
from ai.tool import Tool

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


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtensionError:
    """一个加载失败的扩展. 记录路径与原因, 不中断其它扩展."""

    path: str
    error: str


class ExtensionAPI(Protocol):
    """扩展在 activate 里拿到的能力面.

    钩子按名字注册, 处理器签名与循环的钩子一致. 同一个钩子可以注册多个
    处理器, 注册表按注册顺序合成一个交给循环.
    """

    def register_tool(self, tool: Tool) -> None: ...

    def register_command(self, command: RegisteredCommand) -> None: ...

    def register_section(self, section: RegisteredSection) -> None: ...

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
    "CommandHandler",
    "CommandResult",
    "Extension",
    "ExtensionAPI",
    "ExtensionError",
    "HookHandler",
    "HookName",
    "RegisteredCommand",
    "RegisteredSection",
)
