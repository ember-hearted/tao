"""扩展注册表. 收集并合成一次加载里各扩展注册的东西.

每个扩展先在 ExtensionDraft 里注册, activate 成功后才 commit 进注册表. 失败扩展
的半截注册因此不会留下. 同一个钩子有多个处理器时由本文件合成一个交给循环:
串联, 阻止, 字段级覆盖三种语义都在这里落地.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal, cast, overload

# AfterToolCallResult 用哨兵 Unset 区分没给的字段与显式 None. 合成时必须沿用
# 同一个哨兵, 否则无法按字段合并.
from agent import Unset
from agent.ask_user import Question
from agent.entry import SessionEntry
from agent.loop import (
    AfterToolCallContext,
    AfterToolCallHook,
    AfterToolCallResult,
    BeforeToolCallContext,
    BeforeToolCallHook,
    BeforeToolCallResult,
    FinishTurnHook,
    PrepareNextTurnHook,
    PrepareRequestHook,
    RequestContext,
    RequestUpdate,
    ToLlmHook,
    TransformContextHook,
    TurnContext,
    TurnDecision,
    TurnUpdate,
)
from agent.session import SessionBackend
from ai.message import JsonValue, Message
from ai.tool import AbortHandle, Tool, ToolResult

from .types import (
    ExtensionError,
    ExtensionHost,
    HookHandler,
    HookName,
    QuickAction,
    RegisteredCommand,
    RegisteredSection,
)


class ExtensionDraft:
    """一次 activate 期间的暂存区. 加载成功后才合并进注册表."""

    def __init__(self, host: ExtensionHost | None = None) -> None:
        self._host = host
        self._tools: dict[str, Tool] = {}
        self._commands: dict[str, RegisteredCommand] = {}
        self._sections: dict[str, RegisteredSection] = {}
        self._quick_actions: dict[str, QuickAction] = {}
        self._messages: list[str] = []
        self._to_llm: list[ToLlmHook] = []
        self._transform_context: list[TransformContextHook] = []
        self._before_tool_call: list[BeforeToolCallHook] = []
        self._after_tool_call: list[AfterToolCallHook] = []
        self._prepare_request: list[PrepareRequestHook] = []
        self._prepare_next_turn: list[PrepareNextTurnHook] = []
        self._finish_turn: list[FinishTurnHook] = []

    @property
    def cwd(self) -> str:
        return self._host.cwd if self._host is not None else "."

    @property
    def session_backend(self) -> SessionBackend | None:
        return None if self._host is None else self._host.session_backend

    @property
    def session_path(self) -> str | None:
        return None if self._host is None else self._host.session_path

    def session_entries(self) -> list[SessionEntry]:
        if self._host is None:
            return []
        return self._host.session_entries()

    def append_record(self, kind: str, data: JsonValue) -> None:
        if self._host is None:
            raise RuntimeError("当前宿主不支持会话记录写入")
        self._host.append_record(kind, data)

    async def spawn_subagent(self, task: str, *, name: str | None = None) -> str:
        if self._host is None:
            raise RuntimeError("当前宿主不支持子代理")
        return await self._host.spawn_subagent(task, name=name)

    async def ask_user(self, question: Question) -> str | None:
        if self._host is None:
            raise RuntimeError("当前宿主不支持向用户提问")
        return await self._host.ask_user(question)

    async def complete(self, instructions: str, prompt: str) -> str | None:
        if self._host is None:
            raise RuntimeError("当前宿主不支持模型补全")
        return await self._host.complete(instructions, prompt)

    def register_tool(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具名重复: {tool.name}")
        self._tools[tool.name] = tool

    def register_command(self, command: RegisteredCommand) -> None:
        if command.name in self._commands:
            raise ValueError(f"命令名重复: {command.name}")
        self._commands[command.name] = command

    def register_section(self, section: RegisteredSection) -> None:
        """登记一个提示段. 同一个扩展内同名段或第二个 complete 段报错."""
        if section.name in self._sections:
            raise ValueError(f"提示段名重复: {section.name}")
        if section.complete and any(current.complete for current in self._sections.values()):
            raise ValueError(f"提示段只能有一个 complete: {section.name}")
        self._sections[section.name] = section

    def register_quick_action(self, action: QuickAction) -> None:
        """登记一个快捷动作. 同一个扩展内 id 重复报错."""
        if action.id in self._quick_actions:
            raise ValueError(f"快捷动作 id 重复: {action.id}")
        self._quick_actions[action.id] = action

    def send_message(self, text: str) -> None:
        self._messages.append(text)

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

    def on(self, hook: HookName, handler: HookHandler) -> None:
        # 钩子名与处理器类型由 api.on 的重载约定. 运行时按名字分派, 这里的
        # cast 是把联合收窄到该名字对应的处理器.
        if hook == "to_llm":
            self._to_llm.append(cast(ToLlmHook, handler))
        elif hook == "transform_context":
            self._transform_context.append(cast(TransformContextHook, handler))
        elif hook == "before_tool_call":
            self._before_tool_call.append(cast(BeforeToolCallHook, handler))
        elif hook == "after_tool_call":
            self._after_tool_call.append(cast(AfterToolCallHook, handler))
        elif hook == "prepare_request":
            self._prepare_request.append(cast(PrepareRequestHook, handler))
        elif hook == "prepare_next_turn":
            self._prepare_next_turn.append(cast(PrepareNextTurnHook, handler))
        else:
            self._finish_turn.append(cast(FinishTurnHook, handler))


def _join[HandlerT](base: HandlerT | None, handlers: Sequence[HandlerT]) -> list[HandlerT]:
    """把调用方自带的钩子放在扩展处理器之前, 保持先来先跑."""
    return ([base] if base is not None else []) + list(handlers)


@dataclass(frozen=True, slots=True, kw_only=True)
class ComposedHooks:
    """一组已经合成好的钩子. 字段为 None 表示这一位没有处理器, 调用方保持默认."""

    to_llm: ToLlmHook | None = None
    transform_context: TransformContextHook | None = None
    before_tool_call: BeforeToolCallHook | None = None
    after_tool_call: AfterToolCallHook | None = None
    prepare_request: PrepareRequestHook | None = None
    prepare_next_turn: PrepareNextTurnHook | None = None
    finish_turn: FinishTurnHook | None = None


class ExtensionRegistry:
    """一次加载的全部注册面. 工具与命令按名字取, 钩子按注册顺序合成."""

    def __init__(self) -> None:
        self.errors: list[ExtensionError] = []
        self.messages: list[str] = []
        self._tools: dict[str, Tool] = {}
        self._commands: dict[str, RegisteredCommand] = {}
        self._sections: dict[str, RegisteredSection] = {}
        self._quick_actions: dict[str, QuickAction] = {}
        self._to_llm: list[ToLlmHook] = []
        self._transform_context: list[TransformContextHook] = []
        self._before_tool_call: list[BeforeToolCallHook] = []
        self._after_tool_call: list[AfterToolCallHook] = []
        self._prepare_request: list[PrepareRequestHook] = []
        self._prepare_next_turn: list[PrepareNextTurnHook] = []
        self._finish_turn: list[FinishTurnHook] = []

    def commit(self, draft: ExtensionDraft) -> None:
        """把一个扩展的注册并入注册表. 重名时整体拒绝, 不留下半截状态.

        提示段同名时后加载的扩展覆盖先加载的; complete 段在全注册表最多一个.
        """
        for name in draft._tools:
            if name in self._tools:
                raise ValueError(f"工具名重复: {name}")
        for name in draft._commands:
            if name in self._commands:
                raise ValueError(f"命令名重复: {name}")
        for name in draft._quick_actions:
            if name in self._quick_actions:
                raise ValueError(f"快捷动作 id 重复: {name}")
        merged_sections = {**self._sections, **draft._sections}
        completes = [name for name, section in merged_sections.items() if section.complete]
        if len(completes) > 1:
            raise ValueError(f"提示段只能有一个 complete: {', '.join(completes)}")
        self._tools.update(draft._tools)
        self._commands.update(draft._commands)
        self._sections.update(draft._sections)
        self._quick_actions.update(draft._quick_actions)
        self.messages.extend(draft._messages)
        self._to_llm.extend(draft._to_llm)
        self._transform_context.extend(draft._transform_context)
        self._before_tool_call.extend(draft._before_tool_call)
        self._after_tool_call.extend(draft._after_tool_call)
        self._prepare_request.extend(draft._prepare_request)
        self._prepare_next_turn.extend(draft._prepare_next_turn)
        self._finish_turn.extend(draft._finish_turn)

    def tools(self) -> dict[str, Tool]:
        """交给循环的执行面映射."""
        return dict(self._tools)

    def commands(self) -> dict[str, RegisteredCommand]:
        """交给外壳的命令表."""
        return dict(self._commands)

    def sections(self) -> dict[str, RegisteredSection]:
        """交给 Runtime 合入提示的段表."""
        return dict(self._sections)

    def quick_actions(self) -> dict[str, QuickAction]:
        """交给外壳的快捷动作表, 按加载与注册顺序."""
        return dict(self._quick_actions)

    def loop_hooks(self) -> dict[str, Callable[..., object]]:
        """合成后的钩子. 没有注册者的名字不出现, 调用方保持默认行为."""
        resolved = self.resolve_hooks()
        pairs: tuple[tuple[str, Callable[..., object] | None], ...] = (
            ("to_llm", resolved.to_llm),
            ("transform_context", resolved.transform_context),
            ("before_tool_call", resolved.before_tool_call),
            ("after_tool_call", resolved.after_tool_call),
            ("prepare_request", resolved.prepare_request),
            ("prepare_next_turn", resolved.prepare_next_turn),
            ("finish_turn", resolved.finish_turn),
        )
        return {
            name: cast(Callable[..., object], handler)
            for name, handler in pairs
            if handler is not None
        }

    def resolve_hooks(self, base: ComposedHooks | None = None) -> ComposedHooks:
        """把扩展钩子与调用方自带的钩子按同一套规则合成.

        调用方的钩子先跑, 扩展的处理器接在后面; 每个字段只在有处理器时非 None.
        """
        given = base or ComposedHooks()
        return ComposedHooks(
            to_llm=(
                _compose_to_llm(_join(given.to_llm, self._to_llm))
                if given.to_llm is not None or self._to_llm
                else None
            ),
            transform_context=(
                _compose_transform_context(_join(given.transform_context, self._transform_context))
                if given.transform_context is not None or self._transform_context
                else None
            ),
            before_tool_call=(
                _compose_before_tool_call(_join(given.before_tool_call, self._before_tool_call))
                if given.before_tool_call is not None or self._before_tool_call
                else None
            ),
            after_tool_call=(
                _compose_after_tool_call(_join(given.after_tool_call, self._after_tool_call))
                if given.after_tool_call is not None or self._after_tool_call
                else None
            ),
            prepare_request=(
                _compose_prepare_request(_join(given.prepare_request, self._prepare_request))
                if given.prepare_request is not None or self._prepare_request
                else None
            ),
            prepare_next_turn=(
                _compose_prepare_next_turn(_join(given.prepare_next_turn, self._prepare_next_turn))
                if given.prepare_next_turn is not None or self._prepare_next_turn
                else None
            ),
            finish_turn=(
                _compose_finish_turn(_join(given.finish_turn, self._finish_turn))
                if given.finish_turn is not None or self._finish_turn
                else None
            ),
        )


async def _resolve(value: object) -> object:
    """同步值原样返回, awaitable 则 await. 钩子因此可以同步也可以异步."""
    if inspect.isawaitable(value):
        return await cast(Awaitable[object], value)
    return value


def _compose_to_llm(handlers: Sequence[ToLlmHook]) -> ToLlmHook:
    """顺序串联: 前一个的输出是后一个的输入."""

    async def composed(messages: list[Message]) -> list[Message]:
        current = messages
        for handler in handlers:
            current = cast(list[Message], await _resolve(handler(current)))
        return current

    return composed


def _compose_transform_context(
    handlers: Sequence[TransformContextHook],
) -> TransformContextHook:
    """顺序串联, 每个处理器都拿到当前消息列表与同一个中止句柄."""

    async def composed(messages: list[Message], signal: AbortHandle) -> list[Message]:
        current = messages
        for handler in handlers:
            current = cast(list[Message], await _resolve(handler(current, signal)))
        return current

    return composed


def _compose_before_tool_call(handlers: Sequence[BeforeToolCallHook]) -> BeforeToolCallHook:
    """任一处理器要求阻止就阻止, 原因取第一个有值的原因."""

    async def composed(
        context: BeforeToolCallContext, signal: AbortHandle
    ) -> BeforeToolCallResult | None:
        blocked = False
        reason: str | None = None
        terminate = False
        for handler in handlers:
            outcome = cast(
                BeforeToolCallResult | None,
                await _resolve(handler(context, signal)),
            )
            if outcome is None or not outcome.block:
                continue
            blocked = True
            if reason is None and outcome.reason:
                reason = outcome.reason
            terminate = terminate or outcome.terminate
        if not blocked:
            return None
        return BeforeToolCallResult(block=True, reason=reason, terminate=terminate)

    return composed


def _field_value(value: JsonValue | Unset, fallback: JsonValue) -> JsonValue:
    return fallback if isinstance(value, Unset) else value


def _merge_tool_result(base: ToolResult, override: AfterToolCallResult) -> ToolResult:
    """按字段合并一次覆盖. content 替换且未给 structured_content 时清掉旧结构化结果."""
    content = base.content if override.content is None else override.content
    if override.content is not None:
        structured = (
            None if isinstance(override.structured_content, Unset) else override.structured_content
        )
    else:
        structured = _field_value(override.structured_content, base.structured_content)
    return ToolResult(
        content=content,
        is_error=base.is_error if override.is_error is None else override.is_error,
        details=_field_value(override.details, base.details),
        structured_content=structured,
        usage=base.usage if override.usage is None else override.usage,
        terminate=base.terminate if override.terminate is None else override.terminate,
        duration_ms=base.duration_ms,
    )


def _compose_after_tool_call(handlers: Sequence[AfterToolCallHook]) -> AfterToolCallHook:
    """顺序执行, 每个处理器看到上一步合并后的结果."""

    async def composed(
        context: AfterToolCallContext, signal: AbortHandle
    ) -> AfterToolCallResult | None:
        current = context.result
        changed = False
        for handler in handlers:
            staged = AfterToolCallContext(
                tool_call=context.tool_call,
                args=context.args,
                result=current,
                is_error=current.is_error,
                messages=context.messages,
            )
            override = cast(
                AfterToolCallResult | None,
                await _resolve(handler(staged, signal)),
            )
            if override is None:
                continue
            changed = True
            current = _merge_tool_result(current, override)
        if not changed:
            return None
        return AfterToolCallResult(
            content=current.content,
            details=current.details,
            structured_content=current.structured_content,
            is_error=current.is_error,
            usage=current.usage,
            terminate=current.terminate,
        )

    return composed


def _compose_prepare_request(handlers: Sequence[PrepareRequestHook]) -> PrepareRequestHook:
    """顺序执行, 后一个覆盖前一个的非空字段."""

    async def composed(context: RequestContext, signal: AbortHandle) -> RequestUpdate | None:
        messages = context.messages
        tools = context.tools
        model = context.model
        messages_set = False
        tools_set = False
        model_set = False
        changed = False
        for handler in handlers:
            current = RequestContext(messages=messages, tools=tools, model=model)
            update = cast(RequestUpdate | None, await _resolve(handler(current, signal)))
            if update is None:
                continue
            changed = True
            if update.messages is not None:
                messages = update.messages
                messages_set = True
            if update.tools is not None:
                tools = update.tools
                tools_set = True
            if update.model is not None:
                model = update.model
                model_set = True
        if not changed:
            return None
        return RequestUpdate(
            messages=messages if messages_set else None,
            tools=tools if tools_set else None,
            model=model if model_set else None,
        )

    return composed


def _compose_prepare_next_turn(
    handlers: Sequence[PrepareNextTurnHook],
) -> PrepareNextTurnHook:
    """顺序执行, 后一个覆盖前一个的非空字段."""

    async def composed(context: TurnContext) -> TurnUpdate | None:
        messages: list[Message] | None = None
        model: str | None = None
        changed = False
        for handler in handlers:
            update = cast(TurnUpdate | None, await _resolve(handler(context)))
            if update is None:
                continue
            changed = True
            if update.messages is not None:
                messages = update.messages
            if update.model is not None:
                model = update.model
        if not changed:
            return None
        return TurnUpdate(messages=messages, model=model)

    return composed


def _compose_finish_turn(handlers: Sequence[FinishTurnHook]) -> FinishTurnHook:
    """顺序执行, 最后一个非 None 的决定生效."""

    async def composed(context: TurnContext, signal: AbortHandle) -> TurnDecision | None:
        decision: TurnDecision | None = None
        for handler in handlers:
            outcome = cast(TurnDecision | None, await _resolve(handler(context, signal)))
            if outcome is not None:
                decision = outcome
        return decision

    return composed


__all__ = ("ExtensionDraft", "ExtensionRegistry")
