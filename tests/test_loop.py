"""b5 循环与代理自检.

跑法 (在仓库根目录): `uv run pytest tests/test_loop.py -q -o addopts=""`.

覆盖点:
1. 单轮文本与事件顺序.
2. 工具批的九种事件与结果消息顺序.
3. steering / follow-up / abort 的排队语义, all / one-at-a-time 两种模式.
4. 七个钩子: to_llm, transform_context, prepare_request, prepare_next_turn,
   finish_turn, before_tool_call(block/terminate), after_tool_call(字段级覆盖).
   以及两个拉式钩子 get_steering_messages / get_follow_up_messages.
5. sequential / parallel 的完成顺序与源顺序, max_parallel_tool_calls 上限.
6. 工具进度 100ms 节流.
7. 提示作为首条 SystemMessage 落盘, 恢复, 段补丁与工具增删.
8. 模型变更落 model_change 条目.
9. 每轮动态密钥; Agent 只读状态面与失败/中止收尾.
10. 中止的 aborted 助手消息、wait_for_idle 排队、取消未执行调用、
    流式只读快照、resolve_stream 模型切换、turn_end 载荷.
"""

from __future__ import annotations

import asyncio
import itertools
import time
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import replace
from typing import ClassVar, cast

from agent import ManualAbort
from agent.agent import Agent as SlimAgent
from agent.entry import Event, MessageEntry
from agent.loop import (
    AfterToolCallContext,
    AfterToolCallResult,
    BeforeToolCallContext,
    BeforeToolCallResult,
    GetApiKeyHook,
    LoopConfig,
    PendingMessages,
    PullMessagesHook,
    QueueMode,
    RequestContext,
    RequestUpdate,
    ResolveStreamHook,
    ToolExecutionMode,
    TurnContext,
    TurnDecision,
    TurnUpdate,
    run_loop,
    run_loop_sync,
)
from agent.permissions import Permissions
from agent.runtime import Runtime as Agent
from agent.session import SessionStore
from ai.event import (
    EVENT_TYPES,
    AgentEnd,
    AgentEvent,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    RunIssue,
    ToolArgsProgress,
    ToolExecutionEnd,
    ToolExecutionStart,
    ToolExecutionUpdate,
    TurnEnd,
)
from ai.message import (
    AssistantMessage,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamFn, StreamRequest, TextDelta
from ai.tool import (
    AbortHandle,
    ConstrainedSampling,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)


def fixed_clock(start: int = 1_000, step: int = 1) -> Callable[[], int]:
    """每次调用前进 step 毫秒, 让时间戳与节流可预测."""
    counter = itertools.count(start, step)
    return lambda: next(counter)


def delay_of(params: dict[str, JsonValue]) -> float:
    value = params.get("delay")
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def text_of(params: dict[str, JsonValue]) -> str:
    value = params.get("text")
    return value if isinstance(value, str) else ""


class EchoTool:
    """最小只读工具. 先推一行进度, 可以按参数睡一会儿, 再回一声."""

    name = "echo"
    label = "回声"
    description = "把输入原样退回来, 用于测试."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = "echo 回声"
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(
        properties={"text": {"type": "string"}, "delay": {"type": "number"}},
        required=(),
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context
        if on_update is not None:
            on_update(ToolResult(content=[TextContent(text="正在回声")]))
        delay = delay_of(params)
        if delay > 0:
            await asyncio.sleep(delay)
        return ToolResult(content=[TextContent(text=f"echo: {text_of(params)}")])


class ProgressTool:
    """连续推两次进度, 用来观察 100ms 节流."""

    name = "progress"
    label = "进度"
    description = "推两次进度后回一声."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(properties={}, required=())

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, context
        if on_update is not None:
            on_update(ToolResult(content=[TextContent(text="一")]))
            on_update(ToolResult(content=[TextContent(text="二")]))
        return ToolResult(content=[TextContent(text="done")])


class ConcurrencyTool:
    """记录同时在跑的调用数, 用来验证并行上限与顺序模式."""

    name = "concurrency"
    label = "并发"
    description = "睡一会儿并记录并发数."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(
        properties={"text": {"type": "string"}, "delay": {"type": "number"}},
        required=(),
    )
    active = 0
    max_active = 0

    @classmethod
    def reset(cls) -> None:
        cls.active = 0
        cls.max_active = 0

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        ConcurrencyTool.active += 1
        ConcurrencyTool.max_active = max(ConcurrencyTool.max_active, ConcurrencyTool.active)
        try:
            await asyncio.sleep(delay_of(params))
        finally:
            ConcurrencyTool.active -= 1
        return ToolResult(content=[TextContent(text=f"echo: {text_of(params)}")])


class ExplodingTool:
    """执行时抛异常的工具, 用来验证循环不会因此中断."""

    name = "boom"
    label = "炸"
    description = "总是抛异常."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(properties={}, required=())

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, context, on_update
        raise RuntimeError("坏了")


class GuardedTool:
    """记录自己有没有真正被执行, 用来验证 block."""

    name = "guarded"
    label = "守卫"
    description = "不该执行的工具."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(properties={}, required=())
    executions = 0

    @classmethod
    def reset(cls) -> None:
        cls.executions = 0

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, context, on_update
        GuardedTool.executions += 1
        return ToolResult(content=[TextContent(text="不该出现")])


class InspectorTool:
    """记录 ToolContext 里的会话身份, 并故意填一个会被覆盖的耗时."""

    name = "inspect"
    label = "检查"
    description = "记录上下文."
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: ToolExecutionMode = "parallel"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(properties={}, required=())
    records: ClassVar[list[tuple[str | None, str | None, str | None]]] = []

    @classmethod
    def reset(cls) -> None:
        cls.records = []

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], args) if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, on_update
        InspectorTool.records.append((context.session_id, context.provider, context.model))
        return ToolResult(content=[TextContent(text="ok")], duration_ms=999)


class FailingStream:
    """第一次请求就抛异常, 用来验证 Agent 的失败路径."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
        del request
        self.calls += 1
        raise RuntimeError(self.text)


class FakeSession:
    """只实现 Runtime 用到的会话接口: 消息走事件流, 其余字段原样记录."""

    def __init__(self) -> None:
        self._messages: list[Message] = []
        self._events: list[Event] = []
        self._models: list[tuple[str, str]] = []
        self._thinking_levels: list[str] = []

    def events(self) -> list[Event]:
        return list(self._events)

    @property
    def leaf(self) -> str | None:
        return self._events[-1].id if self._events else None

    def messages(self) -> list[Message]:
        return list(self._messages)

    @property
    def header(self) -> None:
        return None

    def append_message(self, message: Message) -> MessageEntry:
        seq = len(self._events) + 1
        entry = MessageEntry(id=f"f{seq}", parent_id=self.leaf, at="", message=message)
        self._events.append(entry.to_event(seq=seq))
        self._messages.append(message)
        return entry

    def append_event(self, event: Event) -> Event:
        seq = len(self._events) + 1
        stored = replace(
            event,
            seq=seq,
            id=event.id or f"f{seq}",
            parent_id=self.leaf if event.parent_id is None else event.parent_id,
            at=event.at or "",
        )
        self._events.append(stored)
        return stored

    def append_model_change(
        self, provider: str, model: str, thinking_level: str | None = None
    ) -> None:
        del thinking_level
        self._models.append((provider, model))

    def append_thinking_level_change(self, level: str) -> None:
        self._thinking_levels.append(level)

    def last_thinking_level(self, leaf_id: str | None = None) -> str | None:
        del leaf_id
        return self._thinking_levels[-1] if self._thinking_levels else None

    @property
    def models(self) -> list[tuple[str, str]]:
        return list(self._models)


def types_of(events: list[AgentEvent]) -> list[str]:
    return [event.type for event in events]


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


async def drive(
    agent: Agent | SlimAgent,
    text: str,
    action: Callable[[AgentEvent], Awaitable[None]],
) -> list[AgentEvent]:
    events: list[AgentEvent] = []
    async for event in agent.run(text):
        events.append(event)
        await action(event)
    return events


def tool_call(call_id: str, name: str = "echo", **arguments: JsonValue) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=dict(arguments))


def user_texts(request: StreamRequest) -> list[str]:
    """请求里可见的用户消息文本, 用来断言排队与钩子的合并顺序."""
    texts: list[str] = []
    for message in request.messages:
        if isinstance(message, UserMessage) and isinstance(message.content, str):
            texts.append(message.content)
    return texts


class LoopTest(unittest.TestCase):
    def make_agent(
        self,
        stream: FauxStream,
        *,
        tools: Mapping[str, Tool] | None = None,
        session: SessionStore | None = None,
        tool_execution: ToolExecutionMode = "parallel",
        max_parallel_tool_calls: int = 8,
        queue_mode: QueueMode = "all",
        get_steering_messages: PullMessagesHook | None = None,
        get_follow_up_messages: PullMessagesHook | None = None,
        get_api_key: GetApiKeyHook | None = None,
    ) -> Agent:
        return Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="你是测试用的助手.",
            tools=tools or {"echo": EchoTool()},
            cwd="/repo",
            now_ms=fixed_clock(),
            session=session,
            tool_execution=tool_execution,
            max_parallel_tool_calls=max_parallel_tool_calls,
            queue_mode=queue_mode,
            get_steering_messages=get_steering_messages,
            get_follow_up_messages=get_follow_up_messages,
            get_api_key=get_api_key,
        )

    def make_config(
        self,
        stream: FauxStream,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        session_id: str | None = None,
        now_ms: Callable[[], int] | None = None,
        tools: Mapping[str, Tool] | None = None,
    ) -> LoopConfig:
        return LoopConfig(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            signal=ManualAbort(),
            now_ms=now_ms or fixed_clock(),
            tools=tools or {},
            system="你是测试用的助手.",
            session_id=session_id,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    def make_slim_agent(
        self,
        stream: StreamFn,
        *,
        tools: Mapping[str, Tool] | None = None,
        queue_mode: QueueMode = "all",
        tool_execution: ToolExecutionMode = "parallel",
        resolve_stream: ResolveStreamHook | None = None,
    ) -> SlimAgent:
        """构造精简 Agent. 循环层新语义直接打在它上面, 不经过 Runtime."""
        return SlimAgent(
            stream=stream,
            provider="faux",
            model="faux-1",
            tools=tools or {"echo": EchoTool()},
            cwd="/repo",
            now_ms=fixed_clock(),
            queue_mode=queue_mode,
            tool_execution=tool_execution,
            resolve_stream=resolve_stream,
        )

    def test_single_turn_text(self) -> None:
        stream = FauxStream([FauxStep(text="你好")])
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("在吗")))
        types = types_of(events)
        self.assertEqual(types[0], "agent_start")
        self.assertEqual(types[1], "turn_start")
        self.assertEqual(types[2], "message_start")
        self.assertEqual(types.count("message_update"), 2)
        self.assertEqual(types.count("message_end"), 1)
        self.assertEqual(types[-1], "agent_end")
        self.assertEqual(len(stream.requests), 1)
        request = stream.requests[0]
        self.assertEqual([message.role for message in request.messages], ["system", "user"])
        first = request.messages[0]
        self.assertIsInstance(first, SystemMessage)
        assert isinstance(first, SystemMessage)
        self.assertIn("preamble", first.sections or {})
        self.assertEqual([declaration.name for declaration in first.tools_added or []], ["echo"])

    def test_final_prompt_runs_after_tools_follow_up_and_continuation(self) -> None:
        stream = FauxStream(
            [
                FauxStep(tool_calls=(tool_call("a", text="a"),), stop_reason="toolUse"),
                FauxStep(tool_calls=(tool_call("wait", "finish"),), stop_reason="toolUse"),
                FauxStep(text="继续"),
                FauxStep(tool_calls=(tool_call("done", "finish"),), stop_reason="toolUse"),
                FauxStep(text="答复"),
            ]
        )

        def finish(turn: TurnContext, signal: AbortHandle) -> TurnDecision | None:
            return "continue" if turn.message.content == [TextContent(text="继续")] else None

        pending = PendingMessages()
        pending.follow_up.append("追问")
        messages: list[Message] = [UserMessage(content="问题", timestamp=1)]
        config = replace(
            self.make_config(stream, tools={"echo": EchoTool()}),
            finish_turn=finish,
            final_prompt=lambda: "收尾提示",
        )
        events = list(run_loop_sync(config=config, messages=messages, pending=pending))
        self.assertEqual(user_texts(stream.requests[2]), ["问题", "追问"])
        self.assertTrue(all(r.tools for r in stream.requests[:-1]))
        final = stream.requests[-1]
        for request in stream.requests[:-1]:
            self.assertEqual(request.tool_choice, "required")
            self.assertNotIn("收尾提示", str(request.messages))
        self.assertEqual(user_texts(final), ["问题", "追问"])
        self.assertIn("收尾提示", str(final.messages))
        self.assertEqual(
            [m.tool_call_id for m in final.messages if isinstance(m, ToolResultMessage)],
            ["a", "wait", "done"],
        )
        self.assertEqual(final.tool_choice, "none")
        self.assertEqual(final.tools, [])
        self.assertEqual(
            [m.content for m in messages if isinstance(m, UserMessage)], ["问题", "追问"]
        )
        self.assertEqual([e.turn for e in events if isinstance(e, TurnEnd)], [1, 2, 3, 4, 5])
        self.assertEqual(types_of(events).count("agent_end"), 1)
        end = events[-1]
        assert isinstance(end, AgentEnd)
        self.assertEqual(end.messages[-1].content, [TextContent(text="答复")])

    def test_finish_must_be_alone_and_empty_and_not_shadow_registered_tools(self) -> None:
        registered = EchoTool()
        registered.name = "finish"
        stream = FauxStream(
            [
                FauxStep(
                    tool_calls=(
                        tool_call("a", "finish", text="work"),
                        tool_call("b", "tao_finish"),
                    ),
                    stop_reason="toolUse",
                ),
                FauxStep(
                    tool_calls=(tool_call("c", "tao_finish", draft="no"),), stop_reason="toolUse"
                ),
                FauxStep(tool_calls=(tool_call("d", "tao_finish"),), stop_reason="toolUse"),
                FauxStep(text="answer"),
            ]
        )
        config = replace(
            self.make_config(stream, tools={"finish": registered}),
            final_prompt=lambda: "final only",
        )
        messages: list[Message] = []
        events = list(run_loop_sync(config=config, messages=messages, pending=PendingMessages()))
        self.assertEqual(types_of(events).count("tool_execution_start"), 1)
        self.assertEqual([r.tool_choice for r in stream.requests], ["required"] * 3 + ["none"])
        self.assertEqual(
            {m.tool_call_id: m.is_error for m in messages if isinstance(m, ToolResultMessage)},
            {"a": False, "b": True, "c": True, "d": False},
        )
        self.assertEqual({t.name for t in stream.requests[0].tools}, {"finish", "tao_finish"})

    def test_final_request_never_runs_tools_or_repeats_itself(self) -> None:
        stream = FauxStream(
            [
                FauxStep(tool_calls=(tool_call("done", "finish"),), stop_reason="toolUse"),
                FauxStep(text="答复", tool_calls=(tool_call("unexpected"),), stop_reason="toolUse"),
            ]
        )
        config = replace(
            self.make_config(stream, tools={"echo": EchoTool()}), final_prompt=lambda: "收尾提示"
        )
        messages: list[Message] = []
        events = list(run_loop_sync(config=config, messages=messages, pending=PendingMessages()))
        self.assertNotIn("tool_execution_start", types_of(events))
        self.assertEqual(len(stream.requests), 2)
        self.assertEqual(messages[-1].content, [TextContent(text="答复")])

    def test_final_prompt_skips_incomplete_or_forced_end(self) -> None:
        for step in (
            FauxStep(text="直接作答"),
            FauxStep(text="部分", stop_reason="length"),
            FauxStep(text="失败", stop_reason="error"),
            FauxStep(text="中断", stop_reason="aborted"),
            FauxStep(thinking="思考"),
            FauxStep(text="   "),
        ):
            stream = FauxStream([step])
            config = replace(self.make_config(stream), final_prompt=lambda: "答复")
            list(run_loop_sync(config=config, messages=[], pending=PendingMessages()))
            self.assertEqual(len(stream.requests), 1)

        def force_end(_turn: TurnContext, _signal: AbortHandle) -> TurnDecision:
            return "end"

        stream = FauxStream(
            [FauxStep(tool_calls=(tool_call("done", "finish"),), stop_reason="toolUse")]
        )
        config = replace(
            self.make_config(stream), final_prompt=lambda: "答复", finish_turn=force_end
        )
        list(run_loop_sync(config=config, messages=[], pending=PendingMessages()))
        self.assertEqual(len(stream.requests), 1)

    def test_steering_during_final_request_restores_normal_tools(self) -> None:
        stream = FauxStream(
            [
                FauxStep(tool_calls=(tool_call("first", "finish"),), stop_reason="toolUse"),
                FauxStep(text="简"),
                FauxStep(tool_calls=(tool_call("second", "finish"),), stop_reason="toolUse"),
                FauxStep(text="新答复"),
            ]
        )
        config = replace(
            self.make_config(stream, tools={"echo": EchoTool()}), final_prompt=lambda: "收尾提示"
        )
        pending = PendingMessages()
        messages: list[Message] = []

        async def scenario() -> None:
            async for event in run_loop(config=config, messages=messages, pending=pending):
                if isinstance(event, MessageUpdate) and event.delta == "简":
                    pending.steering.append("新问题")

        asyncio.run(scenario())
        self.assertEqual([bool(r.tools) for r in stream.requests], [True, False, True, False])
        self.assertEqual(user_texts(stream.requests[2]), ["新问题"])
        self.assertEqual(user_texts(stream.requests[3]), ["新问题"])

    def test_abort_during_final_request_leaves_pending_messages(self) -> None:
        stream = FauxStream(
            [
                FauxStep(tool_calls=(tool_call("done", "finish"),), stop_reason="toolUse"),
                FauxStep(text="答复"),
            ]
        )
        signal = ManualAbort()
        config = replace(self.make_config(stream), signal=signal, final_prompt=lambda: "收尾提示")
        pending = PendingMessages()
        messages: list[Message] = []

        async def scenario() -> None:
            async for event in run_loop(config=config, messages=messages, pending=pending):
                if isinstance(event, MessageUpdate) and event.delta == "答":
                    pending.follow_up.append("后续")
                    signal.abort()

        asyncio.run(scenario())
        last = messages[-1]
        assert isinstance(last, AssistantMessage)
        self.assertEqual(last.stop_reason, "aborted")
        self.assertEqual(last.content, [TextContent(text="答")])
        self.assertEqual(pending.drain_follow_up(), ["后续"])

    def test_first_thinking_delta_starts_decode_timing(self) -> None:
        agent = self.make_agent(FauxStream([FauxStep(thinking="想", text="你好")]))
        events = asyncio.run(collect(agent.run("在吗")))
        message = next(e.message for e in events if isinstance(e, MessageEnd))
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.first_token_ms, 1)
        self.assertEqual(message.duration_ms, 4)
        self.assertEqual(AssistantMessage.from_dict(message.to_dict()), message)

    def test_tool_batch_order_and_all_events(self) -> None:
        class ProgressStream(FauxStream):
            def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
                if not self.requests:
                    yield TextDelta(text="半截")
                    yield RunIssue(
                        phase="retrying",
                        code="TIMEOUT",
                        message="读取超时",
                        attempt=1,
                        max_retries=2,
                    )
                    yield ToolArgsProgress(index=0, name="echo", bytes=14)
                yield from super().__call__(request)

        call = tool_call("c1", text="hi")
        stream = ProgressStream(
            [
                FauxStep(text="我先回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("回声一下")))
        types = types_of(events)
        self.assertEqual(set(types), set(EVENT_TYPES))
        first_end = types.index("message_end")
        expected = [
            "tool_execution_start",
            "tool_execution_update",
            "tool_execution_end",
            "message_start",
            "message_end",
            "turn_end",
            "turn_start",
        ]
        self.assertEqual(types[first_end + 1 : first_end + 8], expected)
        self.assertEqual(types[-1], "agent_end")
        self.assertEqual(len(stream.requests), 2)
        second_roles = [message.role for message in stream.requests[1].messages]
        self.assertEqual(second_roles, ["system", "user", "assistant", "toolResult"])

    def test_message_reset_discards_streamed_partial_before_retry(self) -> None:
        class ResetStream(FauxStream):
            def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
                if not self.requests:
                    yield TextDelta(text="旧")
                    yield RunIssue(
                        phase="retrying",
                        code="SERVER",
                        message="模型服务暂时不可用",
                        attempt=1,
                        max_retries=3,
                    )
                yield from super().__call__(request)

        stream = ResetStream([FauxStep(text="新")])
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("在吗")))
        types = types_of(events)
        self.assertLess(types.index("message_reset"), types.index("run_issue"))
        final = next(event.message for event in events if isinstance(event, MessageEnd))
        assert isinstance(final, AssistantMessage)
        self.assertEqual(
            [block.text for block in final.content if isinstance(block, TextContent)],
            ["新"],
        )
        self.assertEqual(len(stream.requests), 1)

    def test_steering_inserted_after_tool_batch(self) -> None:
        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="我先回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="换了方向之后"),
            ]
        )
        agent = self.make_agent(stream)

        async def steer(event: AgentEvent) -> None:
            if event.type == "tool_execution_end":
                await agent.steer("换个方向")

        events = asyncio.run(drive(agent, "回声一下", steer))
        self.assertEqual(len(stream.requests), 2)
        last = stream.requests[1].messages[-1]
        self.assertIsInstance(last, UserMessage)
        assert isinstance(last, UserMessage)
        self.assertEqual(last.content, "换个方向")
        self.assertEqual(types_of(events)[-1], "agent_end")

    def test_follow_up_runs_one_more_turn(self) -> None:
        stream = FauxStream([FauxStep(text="第一句"), FauxStep(text="第二句")])
        agent = self.make_agent(stream)
        sent = False

        async def follow(event: AgentEvent) -> None:
            nonlocal sent
            if event.type == "message_end" and not sent:
                await agent.follow_up("还有吗")
                sent = True

        events = asyncio.run(drive(agent, "说吧", follow))
        self.assertEqual(len(stream.requests), 2)
        last = stream.requests[1].messages[-1]
        self.assertIsInstance(last, UserMessage)
        assert isinstance(last, UserMessage)
        self.assertEqual(last.content, "还有吗")
        self.assertEqual(types_of(events).count("turn_start"), 2)

    def test_follow_up_user_message_keeps_queue_id(self) -> None:
        stream = FauxStream([FauxStep(text="第一句"), FauxStep(text="第二句")])
        agent = self.make_agent(stream)
        queued = UserMessage(content="排队原文", queue_id="q-follow", timestamp=1)
        agent.pending.follow_up.append(queued)
        events = asyncio.run(collect(agent.run("说吧")))
        last = stream.requests[1].messages[-1]
        self.assertIsInstance(last, UserMessage)
        assert isinstance(last, UserMessage)
        self.assertEqual(last.content, "排队原文")
        self.assertEqual(last.queue_id, "q-follow")
        queued_ids = [
            event.message.queue_id
            for event in events
            if isinstance(event, MessageStart) and isinstance(event.message, UserMessage)
        ]
        self.assertIn("q-follow", queued_ids)

    def test_no_follow_up_means_one_turn(self) -> None:
        stream = FauxStream([FauxStep(text="只有一句")])
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("说吧")))
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(types_of(events).count("turn_start"), 1)

    def test_queue_mode_all_drains_every_steering_message(self) -> None:
        stream = FauxStream([FauxStep(text="一次答完")])
        agent = self.make_agent(stream, queue_mode="all")
        asyncio.run(agent.steer("排一"))
        asyncio.run(agent.steer("排二"))
        asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(user_texts(stream.requests[0]), ["在吗", "排一", "排二"])

    def test_queue_mode_one_at_a_time_drains_oldest_steering_message(self) -> None:
        stream = FauxStream([FauxStep(text="答一"), FauxStep(text="答二")])
        agent = self.make_agent(stream, queue_mode="one-at-a-time")
        asyncio.run(agent.steer("排一"))
        asyncio.run(agent.steer("排二"))
        asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(len(stream.requests), 2)
        self.assertEqual(user_texts(stream.requests[0]), ["在吗", "排一"])
        self.assertEqual(user_texts(stream.requests[1]), ["在吗", "排一", "排二"])

    def test_queue_mode_all_drains_every_follow_up(self) -> None:
        stream = FauxStream([FauxStep(text="答一"), FauxStep(text="答二")])
        agent = self.make_agent(stream, queue_mode="all")
        asyncio.run(agent.follow_up("补一"))
        asyncio.run(agent.follow_up("补二"))
        asyncio.run(collect(agent.run("说吧")))
        self.assertEqual(len(stream.requests), 2)
        self.assertEqual(user_texts(stream.requests[1]), ["说吧", "补一", "补二"])

    def test_queue_mode_one_at_a_time_drains_oldest_follow_up(self) -> None:
        stream = FauxStream([FauxStep(text="答一"), FauxStep(text="答二"), FauxStep(text="答三")])
        agent = self.make_agent(stream, queue_mode="one-at-a-time")
        asyncio.run(agent.follow_up("补一"))
        asyncio.run(agent.follow_up("补二"))
        asyncio.run(collect(agent.run("说吧")))
        self.assertEqual(len(stream.requests), 3)
        self.assertEqual(user_texts(stream.requests[1]), ["说吧", "补一"])
        self.assertEqual(user_texts(stream.requests[2]), ["说吧", "补一", "补二"])

    def test_pull_hooks_merge_before_queues(self) -> None:
        steering_calls: list[int] = []

        def get_steering() -> list[Message]:
            steering_calls.append(1)
            if len(steering_calls) == 1:
                return [UserMessage(content="钩子舵", timestamp=0)]
            return []

        follow_up_calls: list[int] = []

        async def get_follow_up() -> list[Message]:
            follow_up_calls.append(1)
            if len(follow_up_calls) == 1:
                return [UserMessage(content="钩子补", timestamp=0)]
            return []

        stream = FauxStream([FauxStep(text="答一"), FauxStep(text="答二")])
        agent = self.make_agent(
            stream,
            get_steering_messages=get_steering,
            get_follow_up_messages=get_follow_up,
        )
        agent.pending.steering.append("队列舵")
        agent.pending.follow_up.append("队列补")
        asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(len(stream.requests), 2)
        self.assertEqual(user_texts(stream.requests[0]), ["在吗", "钩子舵", "队列舵"])
        self.assertEqual(
            user_texts(stream.requests[1]),
            ["在吗", "钩子舵", "队列舵", "钩子补", "队列补"],
        )
        # 每个 turn 结束都会拉一次 steering; follow-up 只在要停时拉.
        self.assertEqual(len(steering_calls), 3)
        self.assertEqual(len(follow_up_calls), 2)

    def test_pull_hook_errors_become_empty(self) -> None:
        def broken_steering() -> list[Message]:
            raise RuntimeError("钩子坏了")

        def broken_follow_up() -> list[Message]:
            raise RuntimeError("钩子坏了")

        stream = FauxStream([FauxStep(text="照常")])
        agent = self.make_agent(
            stream,
            get_steering_messages=broken_steering,
            get_follow_up_messages=broken_follow_up,
        )
        events = asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(types_of(events)[-1], "agent_end")
        self.assertIsNone(agent.error_message)

    def test_get_api_key_resolved_once_per_request(self) -> None:
        keys = iter(["sk-1", "sk-2"])
        seen: list[str] = []

        def get_key(provider: str) -> str:
            seen.append(provider)
            return next(keys)

        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_agent(stream, get_api_key=get_key)
        asyncio.run(collect(agent.run("在吗")))
        self.assertEqual([request.api_key for request in stream.requests], ["sk-1", "sk-2"])
        self.assertEqual(seen, ["faux", "faux"])

    def test_state_surface_follows_stream_and_tool_events(self) -> None:
        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_agent(stream)
        saw_streaming = False
        saw_pending = False

        async def watch(event: AgentEvent) -> None:
            nonlocal saw_streaming, saw_pending
            if isinstance(event, MessageStart) and isinstance(event.message, AssistantMessage):
                saw_streaming = True
                self.assertTrue(agent.is_streaming)
                self.assertIs(agent.streaming_message, event.message)
            if isinstance(event, ToolExecutionStart):
                saw_pending = True
                self.assertEqual(agent.pending_tool_calls, frozenset({event.tool_call_id}))
            if isinstance(event, ToolExecutionEnd):
                self.assertEqual(agent.pending_tool_calls, frozenset())

        asyncio.run(drive(agent, "回声一下", watch))
        self.assertTrue(saw_streaming)
        self.assertTrue(saw_pending)
        self.assertFalse(agent.is_streaming)
        self.assertIsNone(agent.streaming_message)
        self.assertEqual(agent.pending_tool_calls, frozenset())
        self.assertIsNone(agent.error_message)

    def test_failure_becomes_error_message_without_rollback(self) -> None:
        stream = FailingStream("上游坏了")
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="提示",
            cwd="/repo",
            now_ms=fixed_clock(),
        )
        events = asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(stream.calls, 1)
        self.assertIsInstance(events[-1], AgentEnd)
        self.assertEqual(agent.error_message, "上游坏了")
        self.assertFalse(agent.is_streaming)
        self.assertIsNone(agent.streaming_message)
        last = agent.messages[-1]
        self.assertIsInstance(last, AssistantMessage)
        assert isinstance(last, AssistantMessage)
        self.assertEqual(last.stop_reason, "error")
        self.assertEqual(last.error_message, "上游坏了")
        users = [message for message in agent.messages if isinstance(message, UserMessage)]
        self.assertEqual(len(users), 1)
        turns = [event for event in events if isinstance(event, TurnEnd)]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].message, last)
        self.assertIsNone(turns[0].turn)
        self.assertEqual(turns[0].tool_results, [])

    def test_abort_stops_and_keeps_queued_messages(self) -> None:
        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="我先回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="不该到这里"),
            ]
        )
        agent = self.make_agent(stream)

        async def stop(event: AgentEvent) -> None:
            if event.type == "tool_execution_start":
                await agent.steer("排队中的一句")
                await agent.abort()

        events = asyncio.run(drive(agent, "回声一下", stop))
        types = types_of(events)
        self.assertEqual(types.count("turn_start"), 1)
        self.assertEqual(types[-1], "agent_end")
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(len(agent.pending.steering), 1)
        self.assertTrue(agent.aborted)
        # pi 的中止语义: 不回溯已经写下的消息, 只收尾状态面.
        self.assertFalse(agent.is_streaming)
        self.assertIsNone(agent.streaming_message)
        self.assertEqual(agent.pending_tool_calls, frozenset())
        self.assertEqual(agent.error_message, "已中止")
        assistants = [
            message for message in agent.messages if isinstance(message, AssistantMessage)
        ]
        results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].is_error)
        turns = [event for event in events if isinstance(event, TurnEnd)]
        self.assertEqual(len(turns), 1)
        self.assertEqual([result.tool_call_id for result in turns[0].tool_results], ["c1"])

    def test_abort_during_stream_keeps_partial_aborted_message(self) -> None:
        stream = FauxStream([FauxStep(text="abcd")])
        agent = self.make_slim_agent(stream)

        async def stop(event: AgentEvent) -> None:
            if isinstance(event, MessageUpdate) and event.delta == "a":
                await agent.abort()

        events = asyncio.run(drive(agent, "在吗", stop))
        types = types_of(events)
        self.assertEqual(types.count("message_update"), 1)
        self.assertEqual(types[-2:], ["turn_end", "agent_end"])
        self.assertEqual(types.count("turn_start"), 1)
        self.assertEqual(len(stream.requests), 1)
        ends = [event for event in events if isinstance(event, MessageEnd)]
        self.assertEqual(len(ends), 1)
        final = ends[0].message
        assert isinstance(final, AssistantMessage)
        self.assertEqual(final.stop_reason, "aborted")
        self.assertEqual(final.error_message, "已中止")
        block = final.content[0]
        assert isinstance(block, TextContent)
        self.assertEqual(block.text, "a")
        # 中止只收尾, 不回滚: 用户消息与这条部分助手消息都留在历史里.
        assistants = [
            message for message in agent.messages if isinstance(message, AssistantMessage)
        ]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0], final)
        users = [message for message in agent.messages if isinstance(message, UserMessage)]
        self.assertEqual(len(users), 1)
        self.assertFalse(agent.is_streaming)
        self.assertIsNone(agent.streaming_message)
        self.assertEqual(agent.error_message, "已中止")
        turns = [event for event in events if isinstance(event, TurnEnd)]
        self.assertEqual([turn.turn for turn in turns], [1])
        self.assertEqual(turns[0].tool_results, [])

    def test_wait_for_idle_queues_until_queued_messages_drain(self) -> None:
        call = tool_call("c1", text="hi", delay=0.05)
        stream = FauxStream(
            [
                FauxStep(text="回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="答一"),
                FauxStep(text="答二"),
            ]
        )
        agent = self.make_slim_agent(stream, queue_mode="one-at-a-time")

        async def scenario() -> bool:
            async def consume() -> None:
                async for event in agent.run("在吗"):
                    if isinstance(event, ToolExecutionStart):
                        await agent.steer("补一")
                        await agent.steer("补二")

            task = asyncio.create_task(consume())
            while not agent.is_streaming:
                await asyncio.sleep(0)
            self.assertTrue(agent.is_streaming)
            idle = asyncio.create_task(agent.wait_for_idle())
            await asyncio.sleep(0.01)
            resolved_early = idle.done()
            await asyncio.wait_for(task, 5)
            await asyncio.wait_for(idle, 1)
            self.assertFalse(agent.is_streaming)
            return resolved_early

        resolved_early = asyncio.run(scenario())
        self.assertFalse(resolved_early)
        # 忙碌期间排队的消息在空闲前按 one-at-a-time 各自占一轮.
        self.assertEqual(len(stream.requests), 3)
        self.assertEqual(user_texts(stream.requests[0]), ["在吗"])
        self.assertEqual(user_texts(stream.requests[1]), ["在吗", "补一"])
        self.assertEqual(user_texts(stream.requests[2]), ["在吗", "补一", "补二"])
        self.assertEqual(len(agent.pending.steering), 0)
        # 已空闲时立即返回.
        asyncio.run(agent.wait_for_idle())
        self.assertFalse(agent.is_streaming)

    def test_cancel_tool_call_skips_execution_and_yields_empty_result(self) -> None:
        GuardedTool.reset()
        calls = (tool_call("c1", "guarded"), tool_call("c2", "guarded"))
        stream = FauxStream(
            [
                FauxStep(text="跑", tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_slim_agent(
            stream,
            tools={"guarded": GuardedTool()},
            tool_execution="sequential",
        )

        async def stop(event: AgentEvent) -> None:
            if isinstance(event, ToolExecutionEnd) and event.tool_call_id == "c1":
                await agent.cancel_tool_call("c2")

        events = asyncio.run(drive(agent, "试试", stop))
        self.assertEqual(GuardedTool.executions, 1)
        ends = {
            event.tool_call_id: event.result
            for event in events
            if isinstance(event, ToolExecutionEnd)
        }
        self.assertEqual(ends["c2"].content, [])
        self.assertFalse(ends["c2"].is_error)
        text = ends["c1"].content[0]
        assert isinstance(text, TextContent)
        self.assertEqual(text.text, "不该出现")
        results = {
            message.tool_call_id: message
            for message in agent.messages
            if isinstance(message, ToolResultMessage)
        }
        self.assertEqual(results["c2"].content, [])
        self.assertFalse(results["c2"].is_error)
        self.assertEqual(results["c2"].details, {"code": "TOOL_ABORTED"})
        self.assertEqual(len(results), 2)

    def test_streaming_message_is_partial_assistant_read_only(self) -> None:
        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_slim_agent(stream)
        partials: list[str] = []
        saw_tool_result_slot_empty = False

        async def watch(event: AgentEvent) -> None:
            nonlocal saw_tool_result_slot_empty
            if isinstance(event, MessageUpdate):
                current = agent.streaming_message
                assert isinstance(current, AssistantMessage)
                self.assertEqual(current.stop_reason, "pending")
                block = current.content[0]
                assert isinstance(block, TextContent)
                partials.append(block.text)
            if isinstance(event, MessageStart) and isinstance(event.message, ToolResultMessage):
                saw_tool_result_slot_empty = agent.streaming_message is None
            if isinstance(event, MessageEnd):
                self.assertIsNone(agent.streaming_message)

        asyncio.run(drive(agent, "回声一下", watch))
        self.assertEqual(partials, ["回", "回声", "好", "好了"])
        self.assertTrue(saw_tool_result_slot_empty)
        # 只读: 属性没有 setter.
        self.assertIsNone(SlimAgent.streaming_message.fset)

    def test_resolve_stream_hook_switches_stream_per_request(self) -> None:
        call = tool_call("c1", text="hi")
        first = FauxStream([FauxStep(text="回声", tool_calls=(call,), stop_reason="toolUse")])
        second = FauxStream([FauxStep(text="好了")])
        unused = FauxStream([])
        seen: list[tuple[str, str]] = []

        def resolve(provider: str, model: str) -> StreamFn:
            seen.append((provider, model))
            return first if model == "faux-1" else second

        async def prepare_next(turn: TurnContext) -> TurnUpdate:
            del turn
            return TurnUpdate(model="faux-2")

        agent = SlimAgent(
            stream=unused,
            provider="faux",
            model="faux-1",
            tools={"echo": EchoTool()},
            cwd="/repo",
            now_ms=fixed_clock(),
            resolve_stream=resolve,
            prepare_next_turn=prepare_next,
        )
        asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(seen, [("faux", "faux-1"), ("faux", "faux-2")])
        self.assertEqual(len(first.requests), 1)
        self.assertEqual(len(second.requests), 1)
        self.assertEqual(unused.requests, [])
        assistants = [
            message for message in agent.messages if isinstance(message, AssistantMessage)
        ]
        self.assertEqual([message.model for message in assistants], ["faux-1", "faux-2"])
        resolutions = agent.resolved_streams
        self.assertEqual(
            [(resolution.provider, resolution.model) for resolution in resolutions],
            [("faux", "faux-1"), ("faux", "faux-2")],
        )
        self.assertIs(resolutions[0].stream, first)
        self.assertIs(resolutions[1].stream, second)

    def test_turn_end_carries_message_and_tool_results(self) -> None:
        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="回声", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_slim_agent(stream)
        events = asyncio.run(collect(agent.run("回声一下")))
        turns = [event for event in events if isinstance(event, TurnEnd)]
        self.assertEqual([event.turn for event in turns], [1, 2])
        assistants = [
            message for message in agent.messages if isinstance(message, AssistantMessage)
        ]
        self.assertEqual(len(assistants), 2)
        self.assertEqual(turns[0].message, assistants[0])
        self.assertEqual(turns[0].message.stop_reason, "toolUse")
        self.assertEqual([result.tool_call_id for result in turns[0].tool_results], ["c1"])
        self.assertEqual([result.tool_name for result in turns[0].tool_results], ["echo"])
        block = turns[0].tool_results[0].content[0]
        assert isinstance(block, TextContent)
        self.assertEqual(block.text, "echo: hi")
        self.assertEqual(turns[1].message, assistants[1])
        self.assertEqual(turns[1].tool_results, [])
        types = types_of(events)
        self.assertEqual(types[-2:], ["turn_end", "agent_end"])
        self.assertEqual(types.count("turn_end"), types.count("turn_start"))

    def test_tool_exception_becomes_error_result(self) -> None:
        call = tool_call("c1", "boom")
        stream = FauxStream(
            [
                FauxStep(text="试一下", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="知道了"),
            ]
        )
        agent = self.make_agent(stream, tools={"boom": ExplodingTool()})
        events = asyncio.run(collect(agent.run("炸一下")))
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(ends), 1)
        self.assertTrue(ends[0].result.is_error)
        text = ends[0].result.content[0]
        self.assertIsInstance(text, TextContent)
        assert isinstance(text, TextContent)
        self.assertIn("坏了", text.text)
        self.assertEqual(events[-1].type, "agent_end")

    def test_abort_before_run_yields_no_request(self) -> None:
        stream = FauxStream([FauxStep(text="不该发")])
        agent = self.make_agent(stream)

        async def abort() -> None:
            await agent.abort()

        asyncio.run(abort())
        events = asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(types_of(events), ["agent_start", "agent_end"])
        self.assertEqual(len(stream.requests), 0)

    def test_abort_signal_notifies_listeners(self) -> None:
        signal = ManualAbort()
        called: list[bool] = []
        signal.add_listener(lambda: called.append(True))
        signal.abort()
        signal.abort()
        self.assertTrue(signal.aborted)
        self.assertEqual(len(called), 1)

    def test_unknown_tool_returns_error_result(self) -> None:
        call = tool_call("c1", "nope")
        stream = FauxStream(
            [
                FauxStep(text="试试", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="知道了"),
            ]
        )
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("试一下")))
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(ends), 1)
        self.assertTrue(ends[0].result.is_error)
        results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].is_error)
        text = results[0].content[0]
        self.assertIsInstance(text, TextContent)
        assert isinstance(text, TextContent)
        self.assertIn("nope", text.text)

    def test_history_accumulates_across_runs(self) -> None:
        stream = FauxStream([FauxStep(text="第一次"), FauxStep(text="第二次")])
        agent = self.make_agent(stream)
        asyncio.run(collect(agent.run("第一问")))
        asyncio.run(collect(agent.run("第二问")))
        roles = [message.role for message in stream.requests[1].messages]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        assistants = [
            message for message in agent.messages if isinstance(message, AssistantMessage)
        ]
        texts = [
            block.text
            for message in assistants
            for block in message.content
            if isinstance(block, TextContent)
        ]
        self.assertEqual(texts, ["第一次", "第二次"])

    def test_streamed_partial_uses_pending_stop_reason(self) -> None:
        stream = FauxStream([FauxStep(text="ab")])
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("在吗")))
        updates = [event for event in events if isinstance(event, MessageUpdate)]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0].message.stop_reason, "pending")
        ends = [event for event in events if isinstance(event, MessageEnd)]
        message = ends[0].message
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.stop_reason, "stop")
        self.assertIsInstance(events[-1], AgentEnd)

    def test_hook_order_and_llm_transform(self) -> None:
        order: list[str] = []

        async def transform(messages: list[Message], abort: AbortHandle) -> list[Message]:
            del abort
            order.append("transform")
            return messages

        def to_llm(messages: list[Message]) -> list[Message]:
            order.append("to_llm")
            return messages

        async def prepare_request(request: RequestContext, abort: AbortHandle) -> RequestUpdate:
            del abort
            order.append("prepare_request")
            return RequestUpdate(
                model="faux-2",
                messages=[*request.messages, UserMessage(content="补充", timestamp=0)],
            )

        async def finish(turn: TurnContext, abort: AbortHandle) -> TurnDecision:
            del turn, abort
            order.append("finish")
            return "end"

        stream = FauxStream([FauxStep(text="一次")])
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="提示",
            cwd="/repo",
            now_ms=fixed_clock(),
            transform_context=transform,
            to_llm=to_llm,
            prepare_request=prepare_request,
            finish_turn=finish,
        )
        asyncio.run(collect(agent.run("在吗")))
        self.assertEqual(order, ["prepare_request", "transform", "to_llm", "finish"])
        assistant = agent.messages[-1]
        assert isinstance(assistant, AssistantMessage)
        self.assertEqual(assistant.model, "faux-2")
        last = stream.requests[0].messages[-1]
        self.assertIsInstance(last, UserMessage)
        assert isinstance(last, UserMessage)
        self.assertEqual(last.content, "补充")

    def test_prepare_next_turn_appends_messages_and_model(self) -> None:
        decisions = 0

        async def finish(turn: TurnContext, abort: AbortHandle) -> TurnDecision:
            del turn, abort
            nonlocal decisions
            decisions += 1
            return "continue" if decisions == 1 else "end"

        async def prepare_next(turn: TurnContext) -> TurnUpdate:
            del turn
            return TurnUpdate(messages=[UserMessage(content="下一轮", timestamp=0)], model="faux-2")

        stream = FauxStream([FauxStep(text="第一句"), FauxStep(text="第二句")])
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="提示",
            cwd="/repo",
            now_ms=fixed_clock(),
            finish_turn=finish,
            prepare_next_turn=prepare_next,
        )
        asyncio.run(collect(agent.run("说吧")))
        self.assertEqual(len(stream.requests), 2)
        assistant = agent.messages[-1]
        assert isinstance(assistant, AssistantMessage)
        self.assertEqual(assistant.model, "faux-2")
        last = stream.requests[1].messages[-1]
        self.assertIsInstance(last, UserMessage)
        assert isinstance(last, UserMessage)
        self.assertEqual(last.content, "下一轮")

    def test_finish_turn_end_stops_before_follow_up(self) -> None:
        async def finish(turn: TurnContext, abort: AbortHandle) -> TurnDecision:
            del turn, abort
            return "end"

        stream = FauxStream([FauxStep(text="只有一句")])
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            now_ms=fixed_clock(),
            finish_turn=finish,
        )

        async def follow(event: AgentEvent) -> None:
            if event.type == "message_end":
                await agent.follow_up("不该跑")

        asyncio.run(drive(agent, "说吧", follow))
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(len(agent.pending.follow_up), 1)

    def test_approval_is_bound_to_the_reviewed_arguments(self) -> None:
        async def change_target(context: BeforeToolCallContext, signal: AbortHandle) -> None:
            context.args["path"] = "other.txt"

        for policy, expected in (("ask", 0), ("allow", 1)):
            GuardedTool.reset()
            call = ToolCall(id="c", name="guarded", arguments={"path": "original.txt"})
            stream = FauxStream(
                [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="结束")]
            )
            agent = Agent(
                stream=stream,
                provider="faux",
                model="faux-1",
                tools={"guarded": GuardedTool()},
                permissions=Permissions(
                    mode="allow" if policy == "allow" else "ask", confirm=lambda name, args: True
                ),
                before_tool_call=change_target,
            )
            events = asyncio.run(collect(agent.run("试试")))
            result = next(e.result for e in events if isinstance(e, ToolExecutionEnd))
            self.assertEqual(result.is_error, policy == "ask")
            self.assertEqual(GuardedTool.executions, expected)

    def test_before_tool_call_blocks_execution(self) -> None:
        GuardedTool.reset()
        call = tool_call("c1", "guarded")
        stream = FauxStream(
            [
                FauxStep(text="试试", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="知道了"),
            ]
        )

        async def before(
            context: BeforeToolCallContext, abort: AbortHandle
        ) -> BeforeToolCallResult:
            del context, abort
            return BeforeToolCallResult(block=True, reason="不许跑")

        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"guarded": GuardedTool()},
            now_ms=fixed_clock(),
            before_tool_call=before,
        )
        events = asyncio.run(collect(agent.run("试试")))
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(GuardedTool.executions, 0)
        self.assertEqual(len(ends), 1)
        self.assertTrue(ends[0].result.is_error)
        text = ends[0].result.content[0]
        self.assertIsInstance(text, TextContent)
        assert isinstance(text, TextContent)
        self.assertEqual(text.text, "不许跑")
        self.assertEqual(len(stream.requests), 2)

    def test_before_tool_call_terminates_batch(self) -> None:
        call = tool_call("c1", "guarded")
        stream = FauxStream([FauxStep(text="试试", tool_calls=(call,), stop_reason="toolUse")])

        async def before(
            context: BeforeToolCallContext, abort: AbortHandle
        ) -> BeforeToolCallResult:
            del context, abort
            return BeforeToolCallResult(block=True, reason="到此为止", terminate=True)

        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"guarded": GuardedTool()},
            now_ms=fixed_clock(),
            before_tool_call=before,
        )
        events = asyncio.run(collect(agent.run("试试")))
        types = types_of(events)
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(types.count("turn_start"), 1)
        self.assertTrue(ends[0].result.terminate)
        self.assertTrue(ends[0].result.is_error)

    def test_after_tool_call_overrides_fields(self) -> None:
        call = tool_call("c1", text="hi")
        stream = FauxStream(
            [
                FauxStep(text="试试", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="知道了"),
            ]
        )

        async def after(context: AfterToolCallContext, abort: AbortHandle) -> AfterToolCallResult:
            del context, abort
            return AfterToolCallResult(
                content=[TextContent(text="改过")],
                details={"x": 1},
                is_error=True,
                usage=Usage(input=1, output=2, total_tokens=3),
                terminate=False,
                structured_content={"s": 1},
            )

        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"echo": EchoTool()},
            now_ms=fixed_clock(),
            after_tool_call=after,
        )
        events = asyncio.run(collect(agent.run("试试")))
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        result = ends[0].result
        text = result.content[0]
        self.assertIsInstance(text, TextContent)
        assert isinstance(text, TextContent)
        self.assertEqual(text.text, "改过")
        self.assertEqual(result.details, {"x": 1})
        self.assertTrue(result.is_error)
        self.assertEqual(result.usage, Usage(input=1, output=2, total_tokens=3))
        self.assertEqual(result.structured_content, {"s": 1})
        results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
        self.assertTrue(results[0].is_error)

    def test_parallel_completion_order_vs_source_order(self) -> None:
        calls = (
            tool_call("c1", text="慢", delay=0.03),
            tool_call("c2", text="快", delay=0.001),
            tool_call("c3", text="中", delay=0.01),
        )
        stream = FauxStream(
            [
                FauxStep(text="并行", tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_agent(stream)
        events = asyncio.run(collect(agent.run("并行")))
        starts = [event for event in events if event.type == "tool_execution_start"]
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual([event.tool_call_id for event in starts], ["c1", "c2", "c3"])
        self.assertEqual([event.tool_call_id for event in ends], ["c2", "c3", "c1"])
        result_starts = [
            event.message.tool_call_id
            for event in events
            if isinstance(event, MessageStart) and isinstance(event.message, ToolResultMessage)
        ]
        self.assertEqual(result_starts, ["c1", "c2", "c3"])

    def test_max_parallel_tool_calls(self) -> None:
        ConcurrencyTool.reset()
        calls = tuple(
            tool_call(f"c{index}", "concurrency", text=str(index), delay=0.01) for index in range(4)
        )
        stream = FauxStream(
            [
                FauxStep(text="并发", tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_agent(
            stream, tools={"concurrency": ConcurrencyTool()}, max_parallel_tool_calls=2
        )
        asyncio.run(collect(agent.run("并发")))
        self.assertLessEqual(ConcurrencyTool.max_active, 2)
        self.assertGreaterEqual(ConcurrencyTool.max_active, 2)

    def test_parallel_reads_stop_at_each_sequential_call(self) -> None:
        ConcurrencyTool.reset()
        barrier = EchoTool()
        barrier.name = "barrier"
        barrier.execution_mode = "sequential"
        calls = (
            tool_call("a", "concurrency", delay=0.01),
            tool_call("b", "concurrency", delay=0.01),
            tool_call("c", "barrier"),
            tool_call("d", "concurrency", delay=0.01),
            tool_call("e", "concurrency", delay=0.01),
        )
        stream = FauxStream(
            [FauxStep(tool_calls=calls, stop_reason="toolUse"), FauxStep(text="好了")]
        )
        agent = self.make_agent(
            stream, tools={"concurrency": ConcurrencyTool(), "barrier": barrier}
        )
        events = asyncio.run(collect(agent.run("读写混合")))
        self.assertEqual(ConcurrencyTool.max_active, 2)
        timeline = [
            (event.tool_call_id, event.type)
            for event in events
            if isinstance(event, (ToolExecutionStart, ToolExecutionEnd))
        ]
        self.assertEqual(
            timeline[4:6], [("c", "tool_execution_start"), ("c", "tool_execution_end")]
        )
        for index in (0, 6):
            self.assertTrue(
                all(kind == "tool_execution_start" for _, kind in timeline[index : index + 2])
            )
        results = [
            msg.tool_call_id
            for msg in stream.requests[1].messages
            if isinstance(msg, ToolResultMessage)
        ]
        self.assertEqual(results, ["a", "b", "c", "d", "e"])

    def test_sequential_execution_never_overlaps(self) -> None:
        ConcurrencyTool.reset()
        calls = (
            tool_call("c1", "concurrency", text="一", delay=0.01),
            tool_call("c2", "concurrency", text="二", delay=0.01),
        )
        stream = FauxStream(
            [
                FauxStep(text="串行", tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = self.make_agent(
            stream,
            tools={"concurrency": ConcurrencyTool()},
            tool_execution="sequential",
        )
        events = asyncio.run(collect(agent.run("串行")))
        types = types_of(events)
        first_end = types.index("tool_execution_end")
        second_start = types.index("tool_execution_start", types.index("tool_execution_start") + 1)
        self.assertLess(first_end, second_start)
        self.assertEqual(ConcurrencyTool.max_active, 1)
        ends = [event.tool_call_id for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(ends, ["c1", "c2"])

    def test_tool_progress_is_throttled_to_100ms(self) -> None:
        call = tool_call("c1", "progress")
        stream = FauxStream(
            [
                FauxStep(text="进度", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"progress": ProgressTool()},
            now_ms=fixed_clock(step=1),
        )
        events = asyncio.run(collect(agent.run("进度")))
        updates = [event for event in events if isinstance(event, ToolExecutionUpdate)]
        self.assertEqual(len(updates), 1)
        partial_block = updates[0].partial_result.content[0]
        self.assertIsInstance(partial_block, TextContent)
        assert isinstance(partial_block, TextContent)
        self.assertEqual(partial_block.text, "一")

        stream2 = FauxStream(
            [
                FauxStep(text="进度", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent2 = Agent(
            stream=stream2,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"progress": ProgressTool()},
            now_ms=fixed_clock(step=200),
        )
        events2 = asyncio.run(collect(agent2.run("进度")))
        updates2 = [event for event in events2 if isinstance(event, ToolExecutionUpdate)]
        self.assertEqual(len(updates2), 2)

    def test_stream_request_carries_sampling_options(self) -> None:
        stream = FauxStream([FauxStep(text="ok")])
        config = self.make_config(stream, temperature=0.3, max_tokens=128, session_id="sess-9")
        messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        asyncio.run(collect(run_loop(config=config, messages=messages, pending=PendingMessages())))
        request = stream.requests[0]
        self.assertEqual(request.temperature, 0.3)
        self.assertEqual(request.max_tokens, 128)
        self.assertEqual(request.session_id, "sess-9")

        default_stream = FauxStream([FauxStep(text="ok")])
        default_config = self.make_config(default_stream)
        default_messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        asyncio.run(
            collect(
                run_loop(
                    config=default_config,
                    messages=default_messages,
                    pending=PendingMessages(),
                )
            )
        )
        default_request = default_stream.requests[0]
        self.assertIsNone(default_request.temperature)
        self.assertIsNone(default_request.max_tokens)
        self.assertIsNone(default_request.session_id)
        self.assertIsNone(default_request.api_key)

    def test_run_loop_sync_buffers_a_real_run(self) -> None:
        stream = FauxStream([FauxStep(text="同步")])
        config = self.make_config(stream)
        messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        events = list(run_loop_sync(config=config, messages=messages, pending=PendingMessages()))
        types = types_of(events)
        self.assertEqual(types[0], "agent_start")
        self.assertEqual(types[-1], "agent_end")
        self.assertEqual(len(messages), 2)
        assistant = messages[-1]
        self.assertIsInstance(assistant, AssistantMessage)
        final = events[-1]
        self.assertIsInstance(final, AgentEnd)
        assert isinstance(final, AgentEnd)
        self.assertEqual(final.messages, [assistant])

    def test_tool_duration_excludes_semaphore_wait(self) -> None:
        ConcurrencyTool.reset()
        calls = tuple(
            tool_call(f"c{index}", "concurrency", text=str(index), delay=0.2) for index in range(3)
        )
        stream = FauxStream(
            [
                FauxStep(text="并发", tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"concurrency": ConcurrencyTool()},
            max_parallel_tool_calls=2,
            now_ms=lambda: int(time.monotonic() * 1000),
        )
        events = asyncio.run(collect(agent.run("并发")))
        durations = {
            event.tool_call_id: event.result.duration_ms
            for event in events
            if isinstance(event, ToolExecutionEnd)
        }
        first = durations["c0"]
        second = durations["c1"]
        third = durations["c2"]
        assert first is not None
        assert second is not None
        assert third is not None
        self.assertGreaterEqual(min(first, second), 150)
        # 旧实现从建任务时开始计时, 第三个包含一个槽位的等待, 约 400ms.
        # 两个阈值都留出三分之一个睡眠时长的余量, 机器忙时不误报.
        self.assertLess(third, 320)
        self.assertLess(third - min(first, second), 120)

    def test_prompt_is_system_message_and_survives_restore(self) -> None:
        session = cast(SessionStore, FakeSession())
        stream = FauxStream([FauxStep(text="你好")])
        agent = self.make_agent(stream, session=session)
        asyncio.run(collect(agent.run("在吗")))

        first = session.messages()[0]
        self.assertIsInstance(first, SystemMessage)
        assert isinstance(first, SystemMessage)
        self.assertIn("preamble", first.sections or {})
        self.assertEqual([declaration.name for declaration in first.tools_added or []], ["echo"])

        restored = self.make_agent(FauxStream([]), session=session)
        self.assertIn("你是测试用的助手", restored.prompt_text)

        agent.update_prompt({"rules": "新规则: 只说一个字"})
        delta = session.messages()[-1]
        self.assertIsInstance(delta, SystemMessage)
        assert isinstance(delta, SystemMessage)
        self.assertEqual(delta.content, "")
        self.assertEqual(delta.sections, {"rules": "新规则: 只说一个字"})

        restored_again = self.make_agent(FauxStream([]), session=session)
        self.assertIn("新规则", restored_again.prompt_text)

    def test_update_tools_writes_add_and_remove_delta(self) -> None:
        session = cast(SessionStore, FakeSession())
        agent = self.make_agent(FauxStream([]), session=session)
        agent.update_tools({})
        removed = session.messages()[-1]
        self.assertIsInstance(removed, SystemMessage)
        assert isinstance(removed, SystemMessage)
        self.assertEqual(removed.tools_removed, ["echo"])
        self.assertIsNone(removed.tools_added)

        agent.update_tools({"echo": EchoTool()})
        added = session.messages()[-1]
        assert isinstance(added, SystemMessage)
        self.assertEqual([declaration.name for declaration in added.tools_added or []], ["echo"])
        self.assertIsNone(added.tools_removed)

    def test_model_change_is_recorded(self) -> None:
        fake = FakeSession()
        session = cast(SessionStore, fake)
        agent = self.make_agent(FauxStream([]), session=session)
        agent.set_model("faux", "faux-2")
        self.assertEqual(fake.models, [("faux", "faux-2")])

    def test_tool_context_identity_and_measured_duration(self) -> None:
        InspectorTool.reset()
        call = tool_call("c1", "inspect")
        stream = FauxStream(
            [
                FauxStep(text="检查", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="好了"),
            ]
        )
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            tools={"inspect": InspectorTool()},
            session=cast(SessionStore, FakeSession()),
            session_id="session-1",
            now_ms=fixed_clock(step=1),
        )
        events = asyncio.run(collect(agent.run("检查")))
        self.assertEqual(InspectorTool.records, [("session-1", "faux", "faux-1")])
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(ends[0].result.duration_ms, 1)


if __name__ == "__main__":
    unittest.main()
