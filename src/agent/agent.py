"""精简 Agent. 只处理代理内容: 消息列表、循环、排队消息、中止与运行状态.

会话、提示、压缩、扩展与技能由同包的 Runtime 负责. 本类不碰磁盘, 消息只追加进
调用方交来的列表. 失败与中止都收尾成一条助手消息, 并折叠进只读状态面.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import replace

from ai.event import (
    AgentEnd,
    AgentEvent,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    TurnEnd,
)
from ai.message import AssistantMessage, Message, SystemMessage, TextContent, Usage, UserMessage
from ai.providers import ProviderError, run_failure
from ai.sandbox import SandboxAdapter
from ai.stream import StreamFn
from ai.tool import Tool

from .loop import (
    AfterToolCallHook,
    AlignRequestHook,
    BeforeToolCallHook,
    FinishTurnHook,
    GetApiKeyHook,
    LoopConfig,
    PendingMessages,
    PrepareNextTurnHook,
    PrepareRequestHook,
    PullMessagesHook,
    QueueMode,
    ResolveStreamHook,
    StreamResolution,
    ToLlmHook,
    ToolExecutionMode,
    ToolRunner,
    TransformContextHook,
    run_loop,
)
from .permissions import Permissions


class ManualAbort:
    """手动中止信号. 满足 AbortHandle 的两个成员, 不依赖 asyncio 的类型."""

    def __init__(self) -> None:
        self._aborted = False
        self._listeners: list[Callable[[], None]] = []

    @property
    def aborted(self) -> bool:
        return self._aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def abort(self) -> None:
        if self._aborted:
            return
        self._aborted = True
        for listener in self._listeners:
            listener()

    def reset(self) -> None:
        """清掉上一轮的中止标记, 让下一次 run 从干净状态开始."""
        self._aborted = False


def _default_now_ms() -> int:
    return int(time.time() * 1000)


class Agent:
    """一条 agent 运行臂. 持有消息列表、两条队列与一个中止信号."""

    def __init__(
        self,
        *,
        stream: StreamFn,
        provider: str,
        model: str,
        messages: list[Message] | None = None,
        tools: Mapping[str, Tool] | None = None,
        cwd: str = ".",
        now_ms: Callable[[], int] | None = None,
        session_id: str | None = None,
        permissions: Permissions | None = None,
        sandbox: SandboxAdapter | None = None,
        tool_runner: ToolRunner | None = None,
        tool_execution: ToolExecutionMode = "parallel",
        max_parallel_tool_calls: int = 8,
        queue_mode: QueueMode = "all",
        final_prompt: Callable[[], str] | None = None,
        on_final_request: Callable[[str, str, SystemMessage], None] | None = None,
        step_messages: Callable[[], list[Message]] | None = None,
        get_steering_messages: PullMessagesHook | None = None,
        get_follow_up_messages: PullMessagesHook | None = None,
        get_api_key: GetApiKeyHook | None = None,
        resolve_stream: ResolveStreamHook | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        to_llm: ToLlmHook | None = None,
        transform_context: TransformContextHook | None = None,
        prepare_request: PrepareRequestHook | None = None,
        prepare_next_turn: PrepareNextTurnHook | None = None,
        finish_turn: FinishTurnHook | None = None,
        before_tool_call: BeforeToolCallHook | None = None,
        after_tool_call: AfterToolCallHook | None = None,
    ) -> None:
        self._stream = stream
        self._provider = provider
        self._model = model
        self._active_route = (provider, model)
        self._final_prompt = final_prompt
        self._on_final_request = on_final_request
        self._step_messages = step_messages
        self._cwd = cwd
        self._now_ms = now_ms or _default_now_ms
        self._session_id = session_id
        self._permissions = permissions or Permissions(mode="read-only")
        self._sandbox = sandbox
        self._tool_runner = tool_runner
        self._tool_execution: ToolExecutionMode = tool_execution
        self._max_parallel_tool_calls = max_parallel_tool_calls
        self._queue_mode: QueueMode = queue_mode
        self._get_steering_messages = get_steering_messages
        self._get_follow_up_messages = get_follow_up_messages
        self._get_api_key = get_api_key
        self._resolve_stream = resolve_stream
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._thinking_level: str | None = thinking_level
        self._to_llm = to_llm
        self._transform_context = transform_context
        self._prepare_request = prepare_request
        self._prepare_next_turn = prepare_next_turn
        self._finish_turn = finish_turn
        self._before_tool_call = before_tool_call
        self._after_tool_call = after_tool_call
        self._abort = ManualAbort()
        self._abort_handled = False
        # 工具映射与消息列表都由调用方持有, 本类不复制也不回写.
        self._tools: Mapping[str, Tool] = tools if tools is not None else {}
        self.messages: list[Message] = messages if messages is not None else []
        self.pending = PendingMessages()
        # 只读状态面. 只记录循环事件折叠出的快照, 不改历史.
        self._is_streaming = False
        self._streaming_message: Message | None = None
        self._pending_tool_calls: set[str] = set()
        self._error_message: str | None = None
        self.rate_limit_until: int | None = None
        # 已取消但还没执行的调用 id; 每次 run 重新开始.
        self._cancelled_tool_call_ids: set[str] = set()
        # 每次请求解析到的流函数, 只增不删, 便于回看模型切换落在哪条流上.
        self._resolved_streams: list[StreamResolution] = []
        # 当前 run 的空闲信号; 没有 run 时为 None.
        self._idle_event: asyncio.Event | None = None

    @property
    def aborted(self) -> bool:
        return self._abort.aborted

    @property
    def is_streaming(self) -> bool:
        """是否有一个 run 正在跑. run 结束(含失败与中止)后才变 False."""
        return self._is_streaming

    @property
    def streaming_message(self) -> Message | None:
        """当前流式助手消息的部分快照; 没有正在生成的助手消息时为 None."""
        return self._streaming_message

    @property
    def pending_tool_calls(self) -> frozenset[str]:
        """正在执行的工具调用 id 集合. 返回只读快照."""
        return frozenset(self._pending_tool_calls)

    @property
    def error_message(self) -> str | None:
        """最近一次失败或中止的助手轮次的错误文本; 没有则为 None."""
        return self._error_message

    @property
    def thinking_level(self) -> str | None:
        """当前生效的思考档位. 只读; 由 Runtime 在每次 run 时传入."""
        return self._thinking_level

    @property
    def resolved_streams(self) -> tuple[StreamResolution, ...]:
        """每次请求前解析到的流函数记录. 返回只读快照."""
        return tuple(self._resolved_streams)

    async def steer(self, text: str) -> None:
        """插一句. 只会落在当前工具批之后, 不会打断正在跑的工具."""
        self.pending.steering.append(text)

    async def follow_up(self, text: str) -> None:
        """补一句. 只在循环本来要停时才生效."""
        self.pending.follow_up.append(text)

    async def abort(self) -> None:
        self._abort.abort()

    async def cancel_tool_call(self, tool_call_id: str) -> None:
        """取消一个还没执行的工具调用. 结果为空, 已开始执行的调用不受影响."""
        self._cancelled_tool_call_ids.add(tool_call_id)

    async def wait_for_idle(self) -> None:
        """等当前 run 结束. 忙碌时排队等待, 空闲时立即返回.

        结束的含义与 run 一致: 已入队的消息也按 queue_mode 走完各自的轮次,
        run 的异步生成器收尾后这里才醒.
        """
        event = self._idle_event
        if not self._is_streaming or event is None:
            return
        await event.wait()

    def set_model(self, provider: str, model: str) -> None:
        """换模型. 下一条请求生效; 是否落盘由调用方决定."""
        if provider == self._provider and model == self._model:
            return
        self._provider = provider
        self._model = model
        self.rate_limit_until = None

    def set_thinking_level(self, level: str) -> None:
        self._thinking_level = level

    def set_stream(self, stream: StreamFn) -> None:
        """换流函数. 只换下一条请求用的流; 消息、队列与运行状态都不动."""
        self._stream = stream

    def set_session_id(self, session_id: str | None) -> None:
        """更新工具上下文里的会话身份; 新会话首条事件生成 header id 后由 Runtime 调."""
        self._session_id = session_id

    async def run(
        self,
        user_text: str | None = None,
        *,
        thinking_level: str | None = None,
        review_input: str | None = None,
        align_request: AlignRequestHook | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """跑一次 run. 给了 user_text 就只往消息列表追加, 不落盘.

        thinking_level 为 None 时沿用当前档位。
        """
        if thinking_level is not None:
            self._thinking_level = thinking_level
        if user_text is not None:
            self.messages.append(UserMessage(content=user_text, timestamp=self._now_ms()))
        self._is_streaming = True
        self._streaming_message = None
        self._pending_tool_calls = set()
        self._error_message = None
        self.rate_limit_until = None
        self._cancelled_tool_call_ids = set()
        self._idle_event = asyncio.Event()
        # 上一轮用过的中止标记到下一轮才清; 空闲时新按的中止仍能拦住这一次 run.
        if self._abort_handled:
            # 上轮的网络线程可能仍在退出, 不能让它看到下一轮已复位的信号。
            self._abort = ManualAbort()
            self._abort_handled = False
        config = replace(self._build_config(), align_request=align_request)
        if self._permissions.mode == "auto-review":
            config = replace(
                config, review_input=user_text if user_text is not None else review_input
            )
        produced: list[Message] = []
        try:
            async for event in run_loop(
                config=config, messages=self.messages, pending=self.pending
            ):
                self._track(event)
                if isinstance(event, MessageEnd):
                    produced.append(event.message)
                yield event
            if self._abort.aborted and self._error_message is None:
                self._error_message = "已中止"
        except Exception as error:  # 循环是外部代码; 按 pi 的失败路径转成一条助手消息
            limited = (
                error.status == 429
                if isinstance(error, ProviderError) and error.status is not None
                else re.search(r"\bHTTP\s*429\b|\bTPM (?:limit|exceeded)\b", str(error), re.I)
            )
            if limited and self._active_route == (self._provider, self._model):
                delay = error.retry_after if isinstance(error, ProviderError) else None
                if not delay or delay < 0 or not math.isfinite(delay * 1000):
                    delay = 60
                self.rate_limit_until = int(time.time() * 1000) + math.ceil(delay * 1000)
            failure = self._failure_message(error)
            self._error_message = failure.error_message
            self.messages.append(failure)
            produced.append(failure)
            if self._streaming_message is None:
                yield MessageStart(message=failure)
            if failure.issue is not None:
                yield failure.issue
            yield MessageEnd(message=failure)
            yield TurnEnd(message=failure, tool_results=[])
            yield AgentEnd(messages=produced)
        finally:
            self._is_streaming = False
            self._streaming_message = None
            self._pending_tool_calls = set()
            idle_event = self._idle_event
            self._idle_event = None
            idle_event.set()
            # 中止只作用于当前轮; 记下已被本轮消费, 下一次 run 开始前清掉.
            if self._abort.aborted:
                self._abort_handled = True

    def _request_config(self) -> LoopConfig:
        self._active_route = (self._provider, self._model)
        if self._step_messages is not None:
            self.messages.extend(self._step_messages())
        return self._build_config()

    def _build_config(self) -> LoopConfig:
        return LoopConfig(
            stream=self._stream,
            request_config=self._request_config,
            provider=self._provider,
            model=self._model,
            cwd=self._cwd,
            signal=self._abort,
            now_ms=self._now_ms,
            tools=self._tools,
            session_id=self._session_id,
            permissions=self._permissions,
            sandbox=self._sandbox,
            tool_runner=self._tool_runner,
            tool_execution=self._tool_execution,
            max_parallel_tool_calls=self._max_parallel_tool_calls,
            queue_mode=self._queue_mode,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            thinking_level=self._thinking_level,
            to_llm=self._to_llm,
            transform_context=self._transform_context,
            prepare_request=self._prepare_request,
            prepare_next_turn=self._prepare_next_turn,
            finish_turn=self._finish_turn,
            final_prompt=self._final_prompt,
            on_final_request=self._on_final_request,
            before_tool_call=self._before_tool_call,
            after_tool_call=self._after_tool_call,
            get_steering_messages=self._get_steering_messages,
            get_follow_up_messages=self._get_follow_up_messages,
            get_api_key=self._get_api_key,
            resolve_stream=(
                self._resolve_stream_and_record if self._resolve_stream is not None else None
            ),
            cancelled_tool_call_ids=self._cancelled_tool_call_ids,
        )

    async def _resolve_stream_and_record(self, provider: str, model: str) -> StreamFn | None:
        """调一次调用方钩子, 把解析到的流函数记进只读历史."""
        assert self._resolve_stream is not None
        outcome = self._resolve_stream(provider, model)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if outcome is None:
            return None
        self._resolved_streams.append(
            StreamResolution(provider=provider, model=model, stream=outcome)
        )
        return outcome

    def _track(self, event: AgentEvent) -> None:
        """把事件折叠进只读状态面. 只记快照, 不改历史."""
        if isinstance(event, (MessageStart, MessageUpdate)):
            # 只暴露流式的助手消息; 工具结果消息的开始不占这个槽位.
            if isinstance(event.message, AssistantMessage):
                self._streaming_message = event.message
        elif isinstance(event, MessageEnd):
            self._streaming_message = None
            if (
                isinstance(event.message, AssistantMessage)
                and event.message.error_message is not None
            ):
                self._error_message = event.message.error_message
        elif isinstance(event, TurnEnd):
            self._streaming_message = None
            if event.message.error_message is not None:
                self._error_message = event.message.error_message
        elif isinstance(event, ToolExecutionStart):
            self._pending_tool_calls.add(event.tool_call_id)
        elif isinstance(event, ToolExecutionEnd):
            self._pending_tool_calls.discard(event.tool_call_id)
        elif isinstance(event, AgentEnd):
            self._streaming_message = None

    def _failure_message(self, error: Exception) -> AssistantMessage:
        """造一条定稿的失败助手消息. 已有历史保持原样, 不做回滚."""
        partial = self._streaming_message
        issue = None if self._abort.aborted else run_failure(error)
        return AssistantMessage(
            content=partial.content
            if isinstance(partial, AssistantMessage) and partial.content
            else [TextContent(text="")],
            provider=self._active_route[0],
            model=self._active_route[1],
            usage=Usage(),
            stop_reason="aborted" if self._abort.aborted else "error",
            timestamp=self._now_ms(),
            error_message=(str(error) or issue.message) if issue else "已中止",
            issue=issue,
        )


__all__ = ("Agent", "ManualAbort")
