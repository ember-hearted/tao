"""循环本体. 一次 run 从用户消息走到 agent_end.

循环是异步生成器. 每次请求前后的决策点都收在这里, 顺序固定.

1. 排队消息先追加成 user 消息.
2. prepare_request 可以换 model / 消息 / 工具集.
3. transform_context 先跑, 然后 to_llm 把消息转成供应商能吃的形状.
4. 发请求, 文字与思考增量变成 message_update.
5. 有工具调用就按 sequential / parallel 跑批: before_tool_call -> 执行 -> after_tool_call.
6. finish_turn 决定继续还是结束. 没有决定时, 有工具结果或排队消息就再来一轮.
7. 开启 final_prompt 时, finish 信号触发无工具答复. 答复期间的插话恢复普通循环.

事件顺序: agent_start -> (turn_start -> message_start -> (message_update | message_reset |
tool_args_progress)* -> message_end -> tool_execution_start -> tool_execution_update* ->
tool_execution_end ->
工具结果消息)* , 每轮在工具结果之后产出一条 turn_end -> agent_end. 事件协议由
event.py 冻结, 本文件不新增事件种类.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from itertools import groupby
from typing import Literal, cast

from ai.event import (
    AgentEnd,
    AgentEvent,
    AgentStart,
    MessageEnd,
    MessageReset,
    MessageStart,
    MessageUpdate,
    RunIssue,
    ToolArgsProgress,
    ToolExecutionEnd,
    ToolExecutionStart,
    ToolExecutionUpdate,
    TurnEnd,
    TurnStart,
)
from ai.message import (
    AssistantContent,
    AssistantMessage,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.path import PathContext
from ai.sandbox import ArgvWrapper, SandboxAdapter
from ai.stream import (
    StreamChunk,
    StreamDone,
    StreamFn,
    StreamRequest,
    TextDelta,
    ThinkingDelta,
    tool_declarations,
)
from ai.tool import AbortHandle, JsonSchemaObject, Tool, ToolContext, ToolDeclaration, ToolResult

from .permissions import Permissions
from .review import ReviewResult, review_action

# 工具进度的节流窗口. 第一个部分结果立即发, 之后至少隔这么久.
TOOL_UPDATE_THROTTLE_MS = 100

type ToolExecutionMode = Literal["sequential", "parallel"]
type ToolRunner = Callable[[Tool, str, dict[str, JsonValue], ToolContext], Awaitable[ToolResult]]

type QueueMode = Literal["all", "one-at-a-time"]

# finish_turn 的决定. None 表示沿用正常调度.
type TurnDecision = Literal["continue", "end"]

# 钩子可以同步也可以异步. 循环统一用 _maybe_await 收口.
type AlignRequestHook = Callable[[int, list[Message]], SystemMessage | None]
type ToLlmHook = Callable[[list[Message]], list[Message] | Awaitable[list[Message]]]
type TransformContextHook = Callable[
    [list[Message], AbortHandle], list[Message] | Awaitable[list[Message]]
]
type PrepareRequestHook = Callable[
    [RequestContext, AbortHandle],
    RequestUpdate | Awaitable[RequestUpdate | None] | None,
]
type PrepareNextTurnHook = Callable[[TurnContext], TurnUpdate | Awaitable[TurnUpdate | None] | None]
type FinishTurnHook = Callable[
    [TurnContext, AbortHandle], TurnDecision | Awaitable[TurnDecision | None] | None
]
type BeforeToolCallHook = Callable[
    [BeforeToolCallContext, AbortHandle],
    BeforeToolCallResult | Awaitable[BeforeToolCallResult | None] | None,
]
type AfterToolCallHook = Callable[
    [AfterToolCallContext, AbortHandle],
    AfterToolCallResult | Awaitable[AfterToolCallResult | None] | None,
]
# 拉式消息钩子. 可以同步也可以异步, 返回空列表表示没有.
type PullMessagesHook = Callable[[], list[Message] | Awaitable[list[Message]]]
# 每轮请求前解析密钥的钩子. 返回 None 表示沿用适配器构造时的密钥.
type GetApiKeyHook = Callable[[str], str | Awaitable[str | None] | None]
# 每次请求前解析流函数的钩子. 返回 None 表示沿用配置里的 stream.
# 两个参数是当前请求的 provider 与 model, 模型切换因此能落到另一条流上.
type ResolveStreamHook = Callable[[str, str], StreamFn | Awaitable[StreamFn | None] | None]


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamResolution:
    """一次请求前解析到的流函数. 调用方可以据此回看模型切换落在哪条流上."""

    provider: str
    model: str
    stream: StreamFn


@dataclass(slots=True)
class PendingMessages:
    """两条排队队列. steering 打断当前跑, follow-up 等它本来要停.

    drain 按 queue_mode 取: all 全取, one-at-a-time 只取最旧一条.
    """

    steering: deque[str | UserMessage] = field(default_factory=lambda: deque[str | UserMessage]())
    follow_up: deque[str | UserMessage] = field(default_factory=lambda: deque[str | UserMessage]())

    def drain_steering(self, mode: QueueMode = "all") -> list[str | UserMessage]:
        return _drain(self.steering, mode)

    def drain_follow_up(self, mode: QueueMode = "all") -> list[str | UserMessage]:
        return _drain(self.follow_up, mode)


def _drain[T](queue: deque[T], mode: QueueMode) -> list[T]:
    if mode == "one-at-a-time":
        if not queue:
            return []
        return [queue.popleft()]
    items = list(queue)
    queue.clear()
    return items


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnContext:
    """一轮结束后交给 finish_turn / prepare_next_turn 的快照."""

    message: AssistantMessage
    tool_results: list[ToolResultMessage]
    messages: list[Message]
    new_messages: list[Message]


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestContext:
    """prepare_request 看到的请求前状态."""

    messages: list[Message]
    tools: Mapping[str, Tool]
    model: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestUpdate:
    """prepare_request 的返回值. 只换给出的字段."""

    messages: list[Message] | None = None
    tools: Mapping[str, Tool] | None = None
    model: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnUpdate:
    """prepare_next_turn 的返回值. 只换给出的字段."""

    messages: list[Message] | None = None
    model: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BeforeToolCallContext:
    """before_tool_call 看到的调用上下文."""

    tool_call: ToolCall
    args: dict[str, JsonValue]
    messages: list[Message]


@dataclass(frozen=True, slots=True, kw_only=True)
class BeforeToolCallResult:
    """拦住这次调用, 或给它打上提前收尾的标记."""

    block: bool = False
    reason: str | None = None
    terminate: bool = False


class _Unset:
    """区分 after_tool_call 没给的字段和明确给 None 的字段."""

    __slots__ = ()


_UNSET = _Unset()
type MaybeJson = JsonValue | _Unset


@dataclass(frozen=True, slots=True, kw_only=True)
class AfterToolCallContext:
    """after_tool_call 看到的执行结果."""

    tool_call: ToolCall
    args: dict[str, JsonValue]
    result: ToolResult
    is_error: bool
    messages: list[Message]


@dataclass(frozen=True, slots=True, kw_only=True)
class AfterToolCallResult:
    """字段级覆盖. 没给的字段保持执行结果原值."""

    content: list[ToolResultContent] | None = None
    details: MaybeJson = _UNSET
    is_error: bool | None = None
    usage: Usage | None = None
    terminate: bool | None = None
    structured_content: MaybeJson = _UNSET


@dataclass(frozen=True, slots=True, kw_only=True)
class LoopConfig:
    """单次模型请求及其工具批共享的配置快照。"""

    stream: StreamFn
    provider: str
    model: str
    cwd: str
    signal: AbortHandle
    now_ms: Callable[[], int]
    tools: Mapping[str, Tool]
    request_config: Callable[[], LoopConfig] | None = None
    review_input: str | None = None
    align_request: AlignRequestHook | None = None
    final_prompt: Callable[[], str] | None = None
    on_final_request: Callable[[str, str, SystemMessage], None] | None = None
    # 活的字段: 请求消息里没有 SystemMessage 时用它补一条前置提示.
    # 正常路径应把提示放进 messages, 但脚本与旧调用方仍依赖这个兜底.
    system: str = ""
    # 会话身份, 工具在子进程里要用. None 表示不注入.
    session_id: str | None = None
    # 采样参数. None 表示不编码, 由供应商默认值决定.
    temperature: float | None = None
    max_tokens: int | None = None
    # 思考档位. None 表示不指定, 由供应商默认值决定.
    thinking_level: str | None = None
    permissions: Permissions = field(default_factory=lambda: Permissions(mode="read-only"))
    sandbox: SandboxAdapter | None = None
    tool_runner: ToolRunner | None = None
    tool_execution: ToolExecutionMode = "parallel"
    max_parallel_tool_calls: int = 8
    # 排队消息一次取多少. steering 与 follow-up 都遵守.
    queue_mode: QueueMode = "all"
    # 已取消但还没执行的工具调用 id. 循环在准备阶段摘掉它们, 结果为空.
    cancelled_tool_call_ids: set[str] = field(default_factory=lambda: set[str]())
    to_llm: ToLlmHook | None = None
    transform_context: TransformContextHook | None = None
    prepare_request: PrepareRequestHook | None = None
    prepare_next_turn: PrepareNextTurnHook | None = None
    finish_turn: FinishTurnHook | None = None
    before_tool_call: BeforeToolCallHook | None = None
    after_tool_call: AfterToolCallHook | None = None
    # 拉式消息钩子. 在 pi 对应的 drain 点调用; 返回的消息先于本地队列.
    get_steering_messages: PullMessagesHook | None = None
    get_follow_up_messages: PullMessagesHook | None = None
    # 每轮请求前解析一次密钥. None 表示不动态解析.
    get_api_key: GetApiKeyHook | None = None
    # 每次请求前解析一次流函数. None 表示不切换.
    resolve_stream: ResolveStreamHook | None = None


@dataclass(slots=True)
class _StreamState:
    """流式助手消息的定稿结果. 生成器不能直接返回值, 用它带出来."""

    assistant: AssistantMessage | None = None
    stream: StreamFn | None = None


@dataclass(slots=True)
class _BatchState:
    ready_to_answer: bool = False
    messages: list[ToolResultMessage] = field(default_factory=lambda: list[ToolResultMessage]())
    terminate: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class _Prepared:
    """通过前置检查, 可以真正执行的调用."""

    call: ToolCall
    tool: Tool


@dataclass(frozen=True, slots=True, kw_only=True)
class _Finalized:
    """一个调用的最终结果, 已过 after_tool_call."""

    call: ToolCall
    result: ToolResult
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _ToolEvent:
    kind: Literal["update", "end"]
    call: ToolCall
    partial: ToolResult | None = None
    finalized: _Finalized | None = None


async def _maybe_await(value: object) -> object:
    """同步值原样返回, awaitable 则 await. 钩子因此可以同步也可以异步."""
    if inspect.isawaitable(value):
        return await cast(Awaitable[object], value)
    return value


async def _pull_messages(hook: PullMessagesHook | None) -> list[Message]:
    """拉一次消息钩子. 钩子可以同步也可以异步, 异常按 pi 契约收敛成空列表."""
    if hook is None:
        return []
    try:
        return cast(list[Message], await _maybe_await(hook()))
    except Exception:  # 钩子是外部代码; pi 要求它不抛, 真抛了不打断循环
        return []


async def _drain_steering(config: LoopConfig, pending: PendingMessages) -> list[Message]:
    """一个 steering drain 点: 先拉钩子, 再取本地队列, 顺序稳定."""
    pulled = list(await _pull_messages(config.get_steering_messages))
    for item in pending.drain_steering(config.queue_mode):
        pulled.append(
            item
            if isinstance(item, UserMessage)
            else UserMessage(content=item, timestamp=config.now_ms())
        )
    return pulled


async def _drain_follow_up(config: LoopConfig, pending: PendingMessages) -> list[Message]:
    """一个 follow-up drain 点: 先拉钩子, 再取本地队列, 顺序稳定."""
    pulled = await _pull_messages(config.get_follow_up_messages)
    queued = _queued_user_messages(pending.drain_follow_up(config.queue_mode), config.now_ms)
    return [*pulled, *queued]


def _identity(messages: list[Message]) -> list[Message]:
    return messages


async def run_loop(
    *, config: LoopConfig, messages: list[Message], pending: PendingMessages
) -> AsyncIterator[AgentEvent]:
    """跑一次 run, 产出事件流. 新消息追加进 messages, 历史由调用方持有."""
    async for event in _run_loop(config=config, messages=messages, pending=pending):
        yield event


def run_loop_sync(
    *, config: LoopConfig, messages: list[Message], pending: PendingMessages
) -> Iterator[AgentEvent]:
    """同步薄包装. 只给脚本和旧测试用, 内部起一次 asyncio.run.

    缓冲式: 先把整个 run 的事件收集进列表, asyncio.run 结束后才返回迭代器.
    不是流式接口, 不能逐条消费, 事件也来不及在运行中影响循环.
    """

    async def collect() -> list[AgentEvent]:
        return [
            event async for event in run_loop(config=config, messages=messages, pending=pending)
        ]

    return iter(asyncio.run(collect()))


_ALIGN_REQUEST = ToolDeclaration(
    name="align_request",
    description=(
        "Explain your understanding before work. Write one or two natural sentences "
        "in the user's language split across the three fields, including punctuation. "
        "They are displayed in order and work resumes automatically. No other text or calls."
    ),
    parameters=JsonSchemaObject(
        properties={
            "goal": {"type": "string", "description": "What the user wants to achieve"},
            "problem": {"type": "string", "description": "The underlying problem"},
            "approach": {"type": "string", "description": "How you intend to proceed"},
        },
        required=("goal", "problem", "approach"),
    ),
)


def _alignment_text(calls: list[ToolCall]) -> str | None:
    if len(calls) != 1:
        return None
    call = calls[0]
    fields = _ALIGN_REQUEST.parameters.required
    if call.arguments_error or call.arguments.keys() != set(fields):
        return None
    parts: list[str] = []
    for key in fields:
        value = call.arguments[key]
        if not isinstance(value, str) or not value.strip():
            return None
        parts.append(value.strip())
    return " ".join(parts)


def _finish_declaration(tools: Mapping[str, Tool]) -> ToolDeclaration:
    name = "finish"
    while name in tools:
        name = "tao_" + name
    return ToolDeclaration(
        name=name,
        description=(
            "When ready to answer the user, even for a simple question, call this tool "
            "alone with {} before writing any answer. Do not include a draft or other calls."
        ),
        parameters=JsonSchemaObject(properties={}),
    )


async def _run_loop(
    *, config: LoopConfig, messages: list[Message], pending: PendingMessages
) -> AsyncIterator[AgentEvent]:
    produced: list[Message] = []
    model = config.model
    review_input = config.review_input
    align_request = config.align_request
    tools = dict(config.tools)
    yield AgentStart()
    turn = 0
    injected: list[Message] = []
    finalizing = False
    while True:
        if config.signal.aborted:
            # 准备下轮期间可能中止, 将还没有 message_end 的排队消息退回外壳。
            for item in reversed(injected):
                if isinstance(item, UserMessage) and item.queue_id:
                    pending.steering.appendleft(item)
            break
        turn += 1
        yield TurnStart(turn=turn)

        # 第一次请求之前先拉一次 steering (与 pi 相同: 用户在等待时可能已经插话).
        if turn == 1:
            injected = await _drain_steering(config, pending)
        if injected:
            messages.extend(injected)
            # 带排队标识的用户输入在实际采用时落盘, 钩子返回的内部通知已经落盘。
            for item in injected:
                if isinstance(item, UserMessage) and item.queue_id:
                    if review_input is not None:
                        review_input = item.original_text
                    yield MessageStart(message=item)
                    yield MessageEnd(message=item)

        if config.request_config is not None:
            current = config.request_config()
            if (config.provider, config.model) != (current.provider, current.model):
                model = current.model
            config = current

        # prepare_request 看到的是追加之后的状态, 返回的字段覆盖这一次及其后的请求.
        alignment = align_request(turn, injected) if align_request else None
        injected = []
        prompt = config.final_prompt().strip() if config.final_prompt else ""
        finalizing = finalizing and bool(prompt)
        if not finalizing and config.prepare_request is not None:
            request_state = RequestContext(messages=list(messages), tools=tools, model=model)
            update = cast(
                RequestUpdate | None,
                await _maybe_await(config.prepare_request(request_state, config.signal)),
            )
            if update is not None:
                if update.messages is not None:
                    messages[:] = update.messages
                if update.tools is not None:
                    tools = dict(update.tools)
                if update.model is not None:
                    model = update.model

        request_messages = list(messages)
        if config.transform_context is not None:
            request_messages = cast(
                list[Message],
                await _maybe_await(config.transform_context(request_messages, config.signal)),
            )
        request_messages = cast(
            list[Message],
            await _maybe_await((config.to_llm or _identity)(request_messages)),
        )
        request_messages = _with_fallback_system(config, request_messages)
        if config.permissions.mode == "read-only":
            tools = {name: tool for name, tool in tools.items() if tool.category == "read"}
        finish = _finish_declaration(tools) if prompt and not finalizing else None
        if (
            finalizing
            or _ALIGN_REQUEST.name in tools
            or config.permissions.policy_for(_ALIGN_REQUEST.name) == "deny"
        ):
            alignment = None
        final_system = None
        if finalizing:
            final_system = SystemMessage(
                content=prompt, timestamp=config.now_ms(), sections={"tools": None}
            )
        single_system = final_system or alignment
        if single_system is not None:
            # 只修改请求副本。放在最后一份完整系统提示之后, 避免被 complete 重置。
            index = max(
                (i + 1 for i, m in enumerate(request_messages) if isinstance(m, SystemMessage)),
                default=0,
            )
            request_messages = [*request_messages[:index], single_system, *request_messages[index:]]
        elif (
            request_messages
            and isinstance(last := request_messages[-1], AssistantMessage)
            and last.alignment
        ):
            # 不让供应商把复述当作待补全的 assistant 前缀。提醒只进入本次请求。
            request_messages = [
                *request_messages,
                UserMessage(
                    content=(
                        "<system-reminder>Proceed with the original request now. "
                        "Do not repeat the restatement.</system-reminder>"
                    ),
                    timestamp=config.now_ms(),
                ),
            ]

        stream_state = _StreamState()
        async for event in _stream_turn(
            config,
            request_messages,
            model,
            tools,
            stream_state,
            finish,
            final_system,
            can_align=alignment is not None,
        ):
            yield event
        assistant = stream_state.assistant
        if assistant is None:
            raise RuntimeError("流没有给出定稿的助手消息")
        messages.append(assistant)
        produced.append(assistant)

        if assistant.stop_reason == "error":
            yield TurnEnd(turn=turn, message=assistant, tool_results=[])
            break
        if assistant.alignment:
            yield TurnEnd(turn=turn, message=assistant, tool_results=[])
            if config.signal.aborted or assistant.stop_reason != "stop":
                break
            injected = await _drain_steering(config, pending)
            continue
        if finalizing:
            yield TurnEnd(turn=turn, message=assistant, tool_results=[])
            if config.signal.aborted:
                break
            injected = await _drain_steering(config, pending) or await _drain_follow_up(
                config, pending
            )
            if not injected:
                break
            finalizing = False
            continue

        batch = _BatchState()
        if config.signal.aborted:
            # pi 的硬退出同样走 finish_turn, 工具结果为空.
            await _finish_turn(config, assistant, batch, messages, produced)
            yield TurnEnd(turn=turn, message=assistant, tool_results=[])
            break

        calls = [block for block in assistant.content if isinstance(block, ToolCall)]
        if calls:
            tool_config = config
            if config.permissions.mode == "auto-review":
                tool_config = replace(
                    config, review_input=review_input, stream=stream_state.stream or config.stream
                )
            async for event in _run_tools(
                tool_config, calls, tools, messages, model, batch, finish
            ):
                yield event
            messages.extend(batch.messages)

        if config.signal.aborted:
            await _finish_turn(config, assistant, batch, messages, produced)
            yield TurnEnd(turn=turn, message=assistant, tool_results=list(batch.messages))
            break

        decision = await _finish_turn(config, assistant, batch, messages, produced)
        yield TurnEnd(turn=turn, message=assistant, tool_results=list(batch.messages))
        if decision == "end":
            break

        # 一轮结束后的 steering drain 点. 钩子在前, 本地队列在后.
        injected = await _drain_steering(config, pending)
        has_more_tools = bool(calls) and not batch.terminate
        if injected or has_more_tools:
            model = await _prepare_next_turn(config, assistant, batch, messages, produced, model)
            if not injected:
                # pi 在 prepare_next_turn 之后补拉一次, 接住准备期间入队的消息.
                injected = await _drain_steering(config, pending)
            continue

        # 本来要停, follow-up 才有机会.
        injected = await _drain_follow_up(config, pending)
        if injected:
            model = await _prepare_next_turn(config, assistant, batch, messages, produced, model)
            continue

        if decision == "continue":
            model = await _prepare_next_turn(config, assistant, batch, messages, produced, model)
            injected = await _drain_steering(config, pending)
            continue
        if not batch.ready_to_answer:
            break
        finalizing = True

    yield AgentEnd(messages=produced)


async def _finish_turn(
    config: LoopConfig,
    assistant: AssistantMessage,
    batch: _BatchState,
    messages: list[Message],
    produced: list[Message],
) -> TurnDecision | None:
    """跑一次 finish_turn. 没有钩子时返回 None, 沿用正常调度."""
    if config.finish_turn is None:
        return None
    turn_context = TurnContext(
        message=assistant,
        tool_results=list(batch.messages),
        messages=list(messages),
        new_messages=list(produced),
    )
    return cast(
        TurnDecision | None,
        await _maybe_await(config.finish_turn(turn_context, config.signal)),
    )


async def _prepare_next_turn(
    config: LoopConfig,
    assistant: AssistantMessage,
    batch: _BatchState,
    messages: list[Message],
    produced: list[Message],
    model: str,
) -> str:
    """跑 prepare_next_turn, 把附件消息追加进上下文, 返回下一轮模型."""
    if config.prepare_next_turn is None:
        return model
    turn_context = TurnContext(
        message=assistant,
        tool_results=list(batch.messages),
        messages=list(messages),
        new_messages=list(produced),
    )
    update = cast(TurnUpdate | None, await _maybe_await(config.prepare_next_turn(turn_context)))
    if update is None:
        return model
    if update.messages:
        messages.extend(update.messages)
    return update.model if update.model is not None else model


def _queued_user_messages(
    items: list[str | UserMessage], now_ms: Callable[[], int]
) -> list[UserMessage]:
    return [
        item if isinstance(item, UserMessage) else UserMessage(content=item, timestamp=now_ms())
        for item in items
    ]


def _with_fallback_system(config: LoopConfig, messages: list[Message]) -> list[Message]:
    """旧调用方只给 config.system 时补一条前置 SystemMessage."""
    if any(isinstance(message, SystemMessage) for message in messages):
        return messages
    text = config.system
    if not text:
        return messages
    return [SystemMessage(content=text, timestamp=config.now_ms()), *messages]


class ThreadedStream:
    """对同步网络流逐片让出事件循环, 子代理之间不互相阻塞。"""

    def __init__(self, source: StreamFn) -> None:
        self.source = source

    def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
        has_text = False
        for chunk in self.source(request):
            if isinstance(chunk, TextDelta) and chunk.text:
                has_text = True
            elif isinstance(chunk, StreamDone) and not has_text and chunk.content:
                yield TextDelta(text=chunk.content)
            yield chunk


async def _threaded_chunk(chunks: Iterator[StreamChunk], signal: AbortHandle) -> StreamChunk | None:
    read = asyncio.create_task(asyncio.to_thread(next, chunks, None))
    try:
        while not read.done() and not signal.aborted:
            await asyncio.wait({read}, timeout=0.1)
        return read.result() if read.done() else None
    finally:
        read.cancel()


def _response_content(chunk: StreamDone) -> list[AssistantContent]:
    if chunk.content_blocks:
        return list(chunk.content_blocks)
    content: list[AssistantContent] = []
    if chunk.thinking:
        content.append(ThinkingContent(thinking=chunk.thinking))
    if chunk.content:
        content.append(TextContent(text=chunk.content))
    content.extend(chunk.tool_calls)
    return content


async def _stream_turn(
    config: LoopConfig,
    messages: list[Message],
    model: str,
    tools: Mapping[str, Tool],
    state: _StreamState,
    finish: ToolDeclaration | None,
    final_system: SystemMessage | None,
    *,
    can_align: bool,
) -> AsyncIterator[AgentEvent]:
    """发一次请求, 把流翻译成事件, 把定稿消息放进 state.

    每次请求前先跑 resolve_stream, 模型切换因此能换到另一条流上. 中止发生在
    流中就收一条 stop_reason="aborted" 的助手消息, 已生成的文字与思考原样保留.
    """
    api_key: str | None = None
    if config.get_api_key is not None:
        api_key = cast(str | None, await _maybe_await(config.get_api_key(config.provider)))
    stream = config.stream
    if config.resolve_stream is not None:
        resolved = cast(
            StreamFn | None,
            await _maybe_await(config.resolve_stream(config.provider, model)),
        )
        if resolved is not None:
            stream = resolved
    state.stream = stream
    declarations = tool_declarations(tools) if final_system is None else []
    if can_align:
        declarations.append(_ALIGN_REQUEST)
    if finish is not None:
        declarations.append(finish)
    request = StreamRequest(
        messages=messages,
        tools=declarations,
        tool_choice="required" if finish else "none" if final_system else None,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        thinking_level=config.thinking_level,
        session_id=config.session_id,
        api_key=api_key,
        cancelled=lambda: config.signal.aborted,
    )
    partial = AssistantMessage(
        content=[],
        provider=config.provider,
        model=model,
        usage=Usage(),
        stop_reason="pending",
        timestamp=config.now_ms(),
    )
    started = partial.timestamp
    first_token_ms = None
    yield MessageStart(message=partial)
    text = ""
    thinking = ""
    if final_system is not None and config.on_final_request is not None:
        config.on_final_request(config.provider, model, final_system)
    chunks = iter(stream(request))
    while True:
        # 在取下一片之前查中止: 消费者刚在上一片的事件里按了停止, 这里立即收尾.
        if config.signal.aborted:
            final = _aborted_message(config, model, text, thinking, partial.usage)
            yield MessageEnd(message=final)
            state.assistant = final
            return
        if isinstance(stream, ThreadedStream):
            chunk = await _threaded_chunk(chunks, config.signal)
            if config.signal.aborted:
                continue
        else:
            chunk = next(chunks, None)
        if chunk is None:
            raise RuntimeError("流在给出 StreamDone 之前就结束了")
        match chunk:
            case ThinkingDelta():
                thinking += chunk.text
                partial = _partial_message(config, model, thinking, text, partial.usage)
                if first_token_ms is None and chunk.text:
                    first_token_ms = max(0, partial.timestamp - started)
                yield MessageUpdate(message=partial, delta="", thinking_delta=chunk.text)
            case TextDelta():
                text += chunk.text
                partial = _partial_message(config, model, thinking, text, partial.usage)
                if first_token_ms is None and chunk.text:
                    first_token_ms = max(0, partial.timestamp - started)
                yield MessageUpdate(message=partial, delta=chunk.text)
            case RunIssue(phase="retrying"):
                if text or thinking:
                    text = ""
                    thinking = ""
                    timestamp = config.now_ms()
                    partial = AssistantMessage(
                        content=[],
                        provider=config.provider,
                        model=model,
                        usage=Usage(),
                        stop_reason="pending",
                        timestamp=timestamp,
                    )
                    started = timestamp
                    first_token_ms = None
                    yield MessageReset()
                yield chunk
            case RunIssue():
                yield chunk
                final = replace(
                    partial, stop_reason="error", issue=chunk, error_message=chunk.message
                )
                yield MessageEnd(message=final)
                state.assistant = final
                return
            case ToolArgsProgress():
                if chunk.name == _ALIGN_REQUEST.name and chunk.name not in tools:
                    continue
                if final_system is None and (not finish or chunk.name != finish.name):
                    yield chunk
            case StreamDone():
                completed = config.now_ms()
                reason = chunk.stop_reason
                content: list[AssistantContent] = _response_content(chunk)
                calls = [block for block in content if isinstance(block, ToolCall)]
                alignment_requested = _ALIGN_REQUEST.name not in tools and any(
                    call.name == _ALIGN_REQUEST.name for call in calls
                )
                include_calls = final_system is None and reason in ("stop", "toolUse")
                if alignment_requested or not include_calls:
                    content = [block for block in content if not isinstance(block, ToolCall)]

                issue = None
                summary = None
                if reason == "error":
                    issue = RunIssue(phase="failed", code="REQUEST", message="模型请求失败")
                elif alignment_requested and reason != "aborted":
                    if can_align and include_calls:
                        summary = _alignment_text(calls)
                    if not summary:
                        issue = RunIssue(
                            phase="failed",
                            code="ALIGNMENT",
                            message="智能对齐须在操作前单独调用一次并填全参数。已停止执行。",
                        )
                if issue:
                    yield issue
                if summary:
                    if text:
                        yield MessageReset()
                    content = [block for block in content if isinstance(block, ThinkingContent)]
                    content.append(TextContent(text=summary))
                    partial = replace(partial, content=content, alignment=True)
                    yield MessageUpdate(message=partial, delta=summary)
                    reason = "aborted" if config.signal.aborted else "stop"
                final = AssistantMessage(
                    content=content,
                    alignment=summary is not None,
                    provider=config.provider,
                    model=model,
                    usage=chunk.usage,
                    stop_reason="error" if issue else reason,
                    issue=issue,
                    error_message=issue.message if issue else None,
                    timestamp=completed,
                    duration_ms=max(0, completed - started),
                    first_token_ms=first_token_ms,
                )
                yield MessageEnd(message=final)
                state.assistant = final
                return
            case _:
                raise AssertionError(f"未知的流片段: {type(chunk).__name__}")


def _partial_message(
    config: LoopConfig,
    model: str,
    thinking: str,
    text: str,
    usage: Usage,
) -> AssistantMessage:
    """流式中的助手快照. 思考块在最前, 文字块在后; 工具调用只在定稿时出现."""
    content: list[AssistantContent] = []
    if thinking:
        content.append(ThinkingContent(thinking=thinking))
    if text:
        content.append(TextContent(text=text))
    return AssistantMessage(
        content=content,
        provider=config.provider,
        model=model,
        usage=usage,
        stop_reason="pending",
        timestamp=config.now_ms(),
    )


def _aborted_message(
    config: LoopConfig,
    model: str,
    text: str,
    thinking: str,
    usage: Usage,
) -> AssistantMessage:
    """把流式已生成的部分收成一条 aborted 助手消息. 没有内容时收一条空消息."""
    content: list[AssistantContent] = []
    if thinking:
        content.append(ThinkingContent(thinking=thinking))
    if text:
        content.append(TextContent(text=text))
    return AssistantMessage(
        content=content,
        provider=config.provider,
        model=model,
        usage=usage,
        stop_reason="aborted",
        timestamp=config.now_ms(),
        error_message="已中止",
    )


async def _run_tools(
    config: LoopConfig,
    calls: list[ToolCall],
    tools: Mapping[str, Tool],
    messages: list[Message],
    model: str,
    batch: _BatchState,
    finish: ToolDeclaration | None,
) -> AsyncIterator[AgentEvent]:
    """按调用顺序跑一个工具批, 把结果消息填进 batch."""
    if len(calls) > 1 and any(
        getattr(tools.get(call.name), "requires_single_call", False) for call in calls
    ):
        for call in calls:
            result = replace(
                _error_result("本批未执行, 请单独调用需要用户回答的工具, 收到回答后再继续"),
                details={"code": "TOOL_REQUIRES_SINGLE_CALL"},
            )
            yield ToolExecutionStart(tool_call_id=call.id, tool_name=call.name, args=call.arguments)
            yield ToolExecutionEnd(tool_call_id=call.id, tool_name=call.name, result=result)
            message = _result_message(config, call, _Finalized(call=call, result=result))
            yield MessageStart(message=message)
            yield MessageEnd(message=message)
            batch.messages.append(message)
        return

    def execution(call: ToolCall) -> Literal["finish", "parallel", "sequential"]:
        if finish is not None and call.name == finish.name:
            return "finish"
        tool = tools.get(call.name)
        if (
            config.tool_execution == "parallel"
            and tool is not None
            and tool.read_only
            and tool.execution_mode == "parallel"
        ):
            return "parallel"
        return "sequential"

    # 串行调用隔开前后的只读组。每组完成后才能启动下一组。
    terminate = bool(calls)
    for mode, group in groupby(calls, execution):
        if mode == "finish":
            # 控制信号也要配对结果, 但不走扩展、审批或后台任务。
            for call in group:
                ready = len(calls) == 1 and not call.arguments and not call.arguments_error
                batch.ready_to_answer = ready
                result = ToolResultMessage(
                    tool_call_id=call.id,
                    tool_name=call.name,
                    timestamp=config.now_ms(),
                    is_error=not ready,
                    content=[
                        TextContent(
                            text="Ready to answer."
                            if ready
                            else f"Call {call.name} alone with {{}} when all work is complete."
                        )
                    ],
                )
                batch.messages.append(result)
                yield MessageStart(message=result)
                yield MessageEnd(message=result)
                terminate = terminate and ready
            continue
        run = _run_parallel if mode == "parallel" else _run_sequential
        async for event in run(config, list(group), tools, messages, model, batch):
            yield event
        terminate = terminate and batch.terminate
    batch.terminate = terminate


async def _run_sequential(
    config: LoopConfig,
    calls: list[ToolCall],
    tools: Mapping[str, Tool],
    messages: list[Message],
    model: str,
    batch: _BatchState,
) -> AsyncIterator[AgentEvent]:
    finals: list[_Finalized] = []
    for call in calls:
        yield ToolExecutionStart(tool_call_id=call.id, tool_name=call.name, args=call.arguments)
        prepared = await _prepare_tool_call(config, call, tools, messages)
        if isinstance(prepared, _Finalized):
            finalized = prepared
            yield ToolExecutionEnd(
                tool_call_id=call.id, tool_name=call.name, result=finalized.result
            )
        else:
            queue: asyncio.Queue[_ToolEvent] = asyncio.Queue()
            task = asyncio.create_task(
                _execute_tool(
                    config,
                    prepared.call,
                    prepared.tool,
                    messages,
                    model,
                    queue,
                    asyncio.Semaphore(1),
                )
            )
            try:
                finalized = None
                while finalized is None:
                    event = await queue.get()
                    if event.kind == "update":
                        yield _tool_event_to_agent(event)
                        continue
                    finalized = event.finalized
                    if finalized is None:
                        raise AssertionError("end 事件没有定稿结果")
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            yield ToolExecutionEnd(
                tool_call_id=call.id, tool_name=call.name, result=finalized.result
            )
        message = _result_message(config, call, finalized)
        yield MessageStart(message=message)
        yield MessageEnd(message=message)
        batch.messages.append(message)
        finals.append(finalized)
    batch.terminate = bool(finals) and all(final.result.terminate for final in finals)


async def _run_parallel(
    config: LoopConfig,
    calls: list[ToolCall],
    tools: Mapping[str, Tool],
    messages: list[Message],
    model: str,
    batch: _BatchState,
) -> AsyncIterator[AgentEvent]:
    queue: asyncio.Queue[_ToolEvent] = asyncio.Queue()
    semaphore = asyncio.Semaphore(max(1, config.max_parallel_tool_calls))
    ordered: list[_Finalized | None] = [None] * len(calls)
    tasks: list[tuple[int, asyncio.Task[_Finalized]]] = []

    # 准备阶段按源顺序: 先发 start, 能执行的进任务队列, 立即失败的直接结束.
    for index, call in enumerate(calls):
        yield ToolExecutionStart(tool_call_id=call.id, tool_name=call.name, args=call.arguments)
        prepared = await _prepare_tool_call(config, call, tools, messages)
        if isinstance(prepared, _Finalized):
            ordered[index] = prepared
            yield ToolExecutionEnd(
                tool_call_id=call.id, tool_name=call.name, result=prepared.result
            )
            continue
        task = asyncio.create_task(
            _execute_tool(config, prepared.call, prepared.tool, messages, model, queue, semaphore)
        )
        tasks.append((index, task))

    # 执行阶段按完成顺序发 update / end.
    while True:
        if not queue.empty():
            yield _tool_event_to_agent(queue.get_nowait())
            continue
        if all(task.done() for _, task in tasks):
            break
        getter: asyncio.Task[_ToolEvent] = asyncio.create_task(queue.get())
        done, _ = await asyncio.wait(
            [*(task for _, task in tasks if not task.done()), getter],
            return_when=asyncio.FIRST_COMPLETED,
        )
        if getter in done:
            yield _tool_event_to_agent(getter.result())
        else:
            getter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await getter

    for index, task in tasks:
        ordered[index] = task.result()

    # 结果消息按助手源顺序.
    finals: list[_Finalized] = []
    for call, finalized in zip(calls, ordered, strict=True):
        if finalized is None:
            raise AssertionError(f"工具调用没有定稿: {call.id}")
        message = _result_message(config, call, finalized)
        yield MessageStart(message=message)
        yield MessageEnd(message=message)
        batch.messages.append(message)
        finals.append(finalized)
    batch.terminate = bool(finals) and all(final.result.terminate for final in finals)


def _tool_event_to_agent(event: _ToolEvent) -> AgentEvent:
    if event.kind == "update":
        partial = event.partial
        if partial is None:
            raise AssertionError("update 事件没有部分结果")
        return ToolExecutionUpdate(
            tool_call_id=event.call.id,
            tool_name=event.call.name,
            args=event.call.arguments,
            partial_result=partial,
        )
    finalized = event.finalized
    if finalized is None:
        raise AssertionError("end 事件没有定稿结果")
    return ToolExecutionEnd(
        tool_call_id=event.call.id,
        tool_name=event.call.name,
        result=finalized.result,
    )


async def _prepare_tool_call(
    config: LoopConfig,
    call: ToolCall,
    tools: Mapping[str, Tool],
    messages: list[Message],
) -> _Prepared | _Finalized:
    """按权限与 before_tool_call 决定能不能执行."""
    if config.signal.aborted:
        result = replace(_error_result("操作已中止"), details={"code": "TOOL_ABORTED"})
        return _Finalized(call=call, result=result)
    # 取消只在准备阶段生效: 摘掉这一次, 结果为空; 已经开始执行的调用不受影响.
    if call.id in config.cancelled_tool_call_ids:
        config.cancelled_tool_call_ids.discard(call.id)
        return _Finalized(
            call=call, result=ToolResult(content=[], details={"code": "TOOL_ABORTED"})
        )
    if call.arguments_error is not None:
        return _Finalized(call=call, result=_error_result(call.arguments_error))
    tool = tools.get(call.name)
    if tool is None:
        return _Finalized(call=call, result=_error_result(f"没有名为 {call.name} 的工具"))
    bind_args = config.permissions.mode in {"auto-review", "workspace-write"} or (
        config.permissions.confirm is not None
        and config.permissions.policy_for(call.name, call.arguments) == "ask"
    )
    snapshot = deepcopy(call.arguments) if bind_args else call.arguments
    path = PathContext.from_cwd(config.cwd)

    async def review() -> ReviewResult:
        return await review_action(
            stream=config.stream,
            instruction=config.review_input or "",
            name=call.name,
            args=snapshot,
            cwd=path.root,
            signal=config.signal,
        )

    try:
        denied = await config.permissions.authorize(
            tool.category,
            call.name,
            call.arguments,
            path=path,
            review=review,
            cancelled=lambda: config.signal.aborted or call.id in config.cancelled_tool_call_ids,
        )
    except Exception as error:
        denied = f"工具审批失败: {error}"
    if denied is None and config.sandbox is not None and config.sandbox.enabled:
        try:
            denied = config.sandbox.check(tool.category, call.name, call.arguments, path)
        except Exception as error:
            denied = f"沙箱检查失败: {error}"
    if config.signal.aborted or call.id in config.cancelled_tool_call_ids:
        config.cancelled_tool_call_ids.discard(call.id)
        return _Finalized(
            call=call, result=ToolResult(content=[], details={"code": "TOOL_ABORTED"})
        )
    if denied is not None:
        result = _error_result(f"权限不足: {denied}")
        if denied.startswith("AUTO_REVIEW_DENIED:"):
            result = replace(result, details={"code": "AUTO_REVIEW_DENIED"})
        return _Finalized(call=call, result=result)
    if config.before_tool_call is not None:
        context = BeforeToolCallContext(
            tool_call=call,
            args=call.arguments,
            messages=list(messages),
        )
        try:
            outcome = cast(
                BeforeToolCallResult | None,
                await _maybe_await(config.before_tool_call(context, config.signal)),
            )
        except Exception as error:  # 钩子是外部代码, 异常变成错误结果
            return _Finalized(call=call, result=_error_result(str(error)))
        if outcome is not None and outcome.block:
            reason = outcome.reason or "工具执行被阻止"
            return _Finalized(
                call=call,
                result=ToolResult(
                    content=[TextContent(text=reason)],
                    is_error=True,
                    terminate=outcome.terminate,
                ),
            )
    if snapshot != call.arguments:
        return _Finalized(call=call, result=_error_result("审批后参数已改变, 请重新调用"))
    return _Prepared(call=replace(call, arguments=snapshot), tool=tool)


async def _execute_tool(
    config: LoopConfig,
    call: ToolCall,
    tool: Tool,
    messages: list[Message],
    model: str,
    queue: asyncio.Queue[_ToolEvent],
    semaphore: asyncio.Semaphore,
) -> _Finalized:
    """执行一个调用, 进度进队列, 定稿结果也进队列."""
    progress = _ProgressReporter(config, call, queue)
    path = PathContext.from_cwd(config.cwd)
    wrap_argv: ArgvWrapper | None = None
    if config.sandbox is not None and config.sandbox.enabled:
        sandbox = config.sandbox
        cwd = path.root

        def _wrap(argv: list[str]) -> list[str]:
            return sandbox.wrap_argv(argv, cwd=cwd)

        wrap_argv = _wrap

    context = ToolContext(
        cwd=path.root,
        signal=config.signal,
        on_update=progress,
        session_id=config.session_id,
        provider=config.provider,
        model=model,
        path=path,
        wrap_argv=wrap_argv,
    )
    async with semaphore:
        # 排队等槽位的时间不算执行耗时. 拿到槽位后才开始计时.
        started = config.now_ms()
        try:
            if config.signal.aborted or call.id in config.cancelled_tool_call_ids:
                config.cancelled_tool_call_ids.discard(call.id)
                result = ToolResult(content=[], details={"code": "TOOL_ABORTED"})
            elif config.tool_runner is not None:
                result = await config.tool_runner(tool, call.id, call.arguments, context)
            else:
                result = await tool.execute(call.id, call.arguments, context, progress)
        except TimeoutError as error:
            result = replace(
                _error_result(str(error) or f"{tool.name} 执行超时"),
                details={"code": "TOOL_TIMEOUT"},
            )
        except Exception as error:  # 工具是外部代码, 异常变成错误结果
            result = _error_result(str(error))
    duration = max(0, config.now_ms() - started)
    if config.signal.aborted and result.is_error and result.details is None:
        result = replace(result, details={"code": "TOOL_ABORTED"})
    result = replace(result, duration_ms=duration)
    finalized = await _finalize_tool_call(config, call, result, duration, messages)
    queue.put_nowait(_ToolEvent(kind="end", call=call, finalized=finalized))
    return finalized


async def _finalize_tool_call(
    config: LoopConfig,
    call: ToolCall,
    result: ToolResult,
    duration_ms: int,
    messages: list[Message],
) -> _Finalized:
    """跑 after_tool_call, 按字段覆盖执行结果."""
    if config.after_tool_call is None:
        return _Finalized(call=call, result=result, duration_ms=duration_ms)
    context = AfterToolCallContext(
        tool_call=call,
        args=call.arguments,
        result=result,
        is_error=result.is_error,
        messages=list(messages),
    )
    try:
        override = cast(
            AfterToolCallResult | None,
            await _maybe_await(config.after_tool_call(context, config.signal)),
        )
    except Exception as error:  # 钩子是外部代码, 异常变成错误结果
        return _Finalized(
            call=call,
            result=replace(_error_result(str(error)), duration_ms=duration_ms),
            duration_ms=duration_ms,
        )
    if override is None:
        return _Finalized(call=call, result=result, duration_ms=duration_ms)
    content = override.content if override.content is not None else result.content
    details: JsonValue = (
        result.details if isinstance(override.details, _Unset) else override.details
    )
    if override.content is not None:
        structured: JsonValue = (
            None if isinstance(override.structured_content, _Unset) else override.structured_content
        )
    else:
        structured = (
            result.structured_content
            if isinstance(override.structured_content, _Unset)
            else override.structured_content
        )
    merged = ToolResult(
        content=content,
        is_error=override.is_error if override.is_error is not None else result.is_error,
        details=details,
        structured_content=structured,
        usage=override.usage if override.usage is not None else result.usage,
        terminate=override.terminate if override.terminate is not None else result.terminate,
        duration_ms=duration_ms,
    )
    return _Finalized(call=call, result=merged, duration_ms=duration_ms)


class _ProgressReporter:
    """把工具的部分结果节流成事件, 放进执行队列."""

    def __init__(
        self,
        config: LoopConfig,
        call: ToolCall,
        queue: asyncio.Queue[_ToolEvent],
    ) -> None:
        self._config = config
        self._call = call
        self._queue = queue
        self._first = True
        self._last_ms = 0

    def __call__(self, partial_result: ToolResult) -> None:
        now = self._config.now_ms()
        if not self._first and now - self._last_ms < TOOL_UPDATE_THROTTLE_MS:
            return
        self._first = False
        self._last_ms = now
        self._queue.put_nowait(_ToolEvent(kind="update", call=self._call, partial=partial_result))


def _error_result(text: str) -> ToolResult:
    return ToolResult(content=[TextContent(text=text)], is_error=True)


def _result_message(config: LoopConfig, call: ToolCall, finalized: _Finalized) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=call.id,
        tool_name=call.name,
        content=finalized.result.content,
        is_error=finalized.result.is_error,
        details=finalized.result.details,
        duration_ms=finalized.duration_ms,
        usage=finalized.result.usage,
        timestamp=config.now_ms(),
    )
