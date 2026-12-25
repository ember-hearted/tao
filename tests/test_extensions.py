"""扩展宿主自检: 加载, 收集, 钩子合成与端到端验收.

跑法 (在仓库根目录): `uv run pytest tests/test_extensions.py -q -o addopts=""`.

覆盖点:
1. 工具, 命令, 钩子与 send_message 被收集, 下划线开头的文件被跳过.
2. to_llm / transform_context 按加载顺序串联, 前一个输出进入后一个.
3. before_tool_call 任一阻止即阻止, 原因取第一个有值的原因.
4. after_tool_call 按字段合并, 顺序执行.
5. prepare_request / prepare_next_turn / finish_turn 后一个覆盖前一个的非空字段.
6. 坏扩展进 errors 且不拖垮其它扩展, 失败扩展的半截注册被丢弃.
7. 空目录与不存在的目录得到空注册表.
8. 端到端: 注册表产出的 tools 与 loop_hooks 直接驱动 LoopConfig 与 Agent.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import tempfile
import textwrap
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import cast

from agent import ManualAbort
from agent.ask_user import Question
from agent.entry import CustomEntry
from agent.extensions import (
    ExtensionDraft,
    ExtensionRegistry,
    RegisteredCommand,
    SessionHost,
    load_extensions,
)
from agent.loop import (
    AfterToolCallContext,
    AfterToolCallHook,
    AfterToolCallResult,
    BeforeToolCallContext,
    BeforeToolCallHook,
    BeforeToolCallResult,
    FinishTurnHook,
    LoopConfig,
    PendingMessages,
    PrepareNextTurnHook,
    PrepareRequestHook,
    RequestContext,
    RequestUpdate,
    ToLlmHook,
    TransformContextHook,
    TurnContext,
    TurnUpdate,
    run_loop,
)
from agent.runtime import Runtime as Agent
from agent.session import SessionStore
from ai.event import AgentEvent, ToolExecutionEnd
from ai.message import (
    AssistantMessage,
    Message,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import ToolResult

# 好扩展: 注册一个工具, 一条命令, 一个 to_llm 钩子, 并发一条消息.
GOOD_SOURCE = """
from __future__ import annotations

from ai.message import JsonValue, Message, TextContent, UserMessage
from ai.tool import JsonSchemaObject, ToolContext, ToolResult, ToolUpdate
from agent.extensions import ExtensionAPI, RegisteredCommand


class UpperTool:
    name = "upper"
    label = "大写"
    description = "把输入文本转成大写."
    prompt_guidelines = "upper 大写"
    constrained_sampling = None
    read_only = True
    category = "read"
    execution_mode = "parallel"
    output_schema = None
    parameters = JsonSchemaObject(
        properties={"text": {"type": "string"}}, required=("text",)
    )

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
        text = params.get("text")
        value = text.upper() if isinstance(text, str) else ""
        return ToolResult(content=[TextContent(text=value)])


def ping(args: str) -> str:
    return f"pong {args}"


def add_marker(messages: list[Message]) -> list[Message]:
    return [*messages, UserMessage(content="ext-marker", timestamp=0)]


def activate(api: ExtensionAPI) -> None:
    api.register_tool(UpperTool())
    api.register_command(RegisteredCommand(name="ping", description="回一声", handler=ping))
    api.on("to_llm", add_marker)
    api.send_message("from-good")
"""

# 只阻止符合条件的调用, 用来验证 before_tool_call 在真循环里的效果.
GUARD_SOURCE = """
from __future__ import annotations

from agent.loop import BeforeToolCallContext, BeforeToolCallResult
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def guard(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult | None:
    del signal
    if context.tool_call.name == "upper" and context.args.get("text") == "blocked":
        return BeforeToolCallResult(block=True, reason="扩展不允许")
    return None


def activate(api: ExtensionAPI) -> None:
    api.on("before_tool_call", guard)
"""

CHAIN_A_SOURCE = """
from __future__ import annotations

from ai.message import Message, UserMessage
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def to_llm(messages: list[Message]) -> list[Message]:
    return [*messages, UserMessage(content="to-a", timestamp=0)]


def transform(messages: list[Message], signal: AbortHandle) -> list[Message]:
    del signal
    return [*messages, UserMessage(content="ctx-a", timestamp=0)]


def activate(api: ExtensionAPI) -> None:
    api.on("to_llm", to_llm)
    api.on("transform_context", transform)
"""

CHAIN_B_SOURCE = """
from __future__ import annotations

from ai.message import Message, UserMessage
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


async def to_llm(messages: list[Message]) -> list[Message]:
    return [*messages, UserMessage(content="to-b", timestamp=0)]


def transform(messages: list[Message], signal: AbortHandle) -> list[Message]:
    del signal
    return [*messages, UserMessage(content="ctx-b", timestamp=0)]


def activate(api: ExtensionAPI) -> None:
    api.on("to_llm", to_llm)
    api.on("transform_context", transform)
"""

BLOCK_NONE_SOURCE = """
from __future__ import annotations

from agent.loop import BeforeToolCallContext, BeforeToolCallResult
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def block(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult:
    del context, signal
    return BeforeToolCallResult(block=True)


def activate(api: ExtensionAPI) -> None:
    api.on("before_tool_call", block)
"""

BLOCK_REASON_SOURCE = """
from __future__ import annotations

from agent.loop import BeforeToolCallContext, BeforeToolCallResult
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def block(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult:
    del context, signal
    return BeforeToolCallResult(block=True, reason="扩展禁止")


def activate(api: ExtensionAPI) -> None:
    api.on("before_tool_call", block)
"""

ALLOW_SOURCE = """
from __future__ import annotations

from agent.loop import BeforeToolCallContext, BeforeToolCallResult
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def allow(context: BeforeToolCallContext, signal: AbortHandle) -> BeforeToolCallResult | None:
    del context, signal
    return None


def activate(api: ExtensionAPI) -> None:
    api.on("before_tool_call", allow)
"""

AFTER_DETAILS_SOURCE = """
from __future__ import annotations

from agent.loop import AfterToolCallContext, AfterToolCallResult
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def add_details(context: AfterToolCallContext, signal: AbortHandle) -> AfterToolCallResult:
    del context, signal
    return AfterToolCallResult(details={"from": "a"})


def activate(api: ExtensionAPI) -> None:
    api.on("after_tool_call", add_details)
"""

AFTER_CONTENT_SOURCE = """
from __future__ import annotations

from agent.loop import AfterToolCallContext, AfterToolCallResult
from ai.message import TextContent
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def replace_content(context: AfterToolCallContext, signal: AbortHandle) -> AfterToolCallResult:
    del context, signal
    return AfterToolCallResult(content=[TextContent(text="改过")], is_error=True)


def activate(api: ExtensionAPI) -> None:
    api.on("after_tool_call", replace_content)
"""

PREPARE_REQUEST_MODEL_SOURCE = """
from __future__ import annotations

from agent.loop import RequestContext, RequestUpdate
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def set_model(context: RequestContext, signal: AbortHandle) -> RequestUpdate:
    del context, signal
    return RequestUpdate(model="faux-2")


def activate(api: ExtensionAPI) -> None:
    api.on("prepare_request", set_model)
"""

PREPARE_REQUEST_MESSAGES_SOURCE = """
from __future__ import annotations

from agent.loop import RequestContext, RequestUpdate
from ai.message import UserMessage
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def add_messages(context: RequestContext, signal: AbortHandle) -> RequestUpdate:
    del signal
    if context.model != "faux-2":
        raise RuntimeError("没有看到前一个扩展改的模型")
    return RequestUpdate(messages=[UserMessage(content="prep", timestamp=0)])


def activate(api: ExtensionAPI) -> None:
    api.on("prepare_request", add_messages)
"""

TURN_A_SOURCE = """
from __future__ import annotations

from agent.loop import TurnContext, TurnDecision, TurnUpdate
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def set_model(context: TurnContext) -> TurnUpdate:
    del context
    return TurnUpdate(model="faux-2")


def end(context: TurnContext, signal: AbortHandle) -> TurnDecision:
    del context, signal
    return "end"


def activate(api: ExtensionAPI) -> None:
    api.on("prepare_next_turn", set_model)
    api.on("finish_turn", end)
"""

TURN_B_SOURCE = """
from __future__ import annotations

from agent.loop import TurnContext, TurnDecision, TurnUpdate
from ai.message import UserMessage
from ai.tool import AbortHandle
from agent.extensions import ExtensionAPI


def add_messages(context: TurnContext) -> TurnUpdate:
    del context
    return TurnUpdate(messages=[UserMessage(content="next", timestamp=0)])


def keep_going(context: TurnContext, signal: AbortHandle) -> TurnDecision:
    del context, signal
    return "continue"


def activate(api: ExtensionAPI) -> None:
    api.on("prepare_next_turn", add_messages)
    api.on("finish_turn", keep_going)
"""

BAD_SOURCE = """
from agent.extensions import ExtensionAPI


def activate(api: ExtensionAPI) -> None:
    raise RuntimeError("坏了")
"""

# 注册工具之后才抛错. 半截注册必须被丢掉.
PARTIAL_SOURCE = """
from workspace.tools.read import ReadTool
from agent.extensions import ExtensionAPI


def activate(api: ExtensionAPI) -> None:
    api.register_tool(ReadTool())
    raise RuntimeError("装到一半坏了")
"""


def _write(root: Path, name: str, source: str) -> Path:
    path = root / name
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    return path


def fixed_clock() -> Callable[[], int]:
    counter = itertools.count(1)
    return lambda: next(counter)


async def _resolve(value: object) -> object:
    if inspect.isawaitable(value):
        return await cast(Awaitable[object], value)
    return value


async def _call_to_llm(hook: ToLlmHook, messages: list[Message]) -> list[Message]:
    return cast(list[Message], await _resolve(hook(messages)))


async def _call_transform(
    hook: TransformContextHook, messages: list[Message], signal: ManualAbort
) -> list[Message]:
    return cast(list[Message], await _resolve(hook(messages, signal)))


async def _call_before(
    hook: BeforeToolCallHook, context: BeforeToolCallContext, signal: ManualAbort
) -> object:
    return await _resolve(hook(context, signal))


async def _call_after(
    hook: AfterToolCallHook, context: AfterToolCallContext, signal: ManualAbort
) -> object:
    return await _resolve(hook(context, signal))


async def _call_prepare_request(
    hook: PrepareRequestHook, context: RequestContext, signal: ManualAbort
) -> object:
    return await _resolve(hook(context, signal))


async def _call_prepare_next(hook: PrepareNextTurnHook, context: TurnContext) -> object:
    return await _resolve(hook(context))


async def _call_finish(hook: FinishTurnHook, context: TurnContext, signal: ManualAbort) -> object:
    return await _resolve(hook(context, signal))


async def _call_command(command: RegisteredCommand, args: str) -> object:
    return await _resolve(command.handler(args))


def user_texts(messages: list[Message]) -> list[str]:
    return [
        message.content
        for message in messages
        if isinstance(message, UserMessage) and isinstance(message.content, str)
    ]


def tool_context() -> BeforeToolCallContext:
    return BeforeToolCallContext(
        tool_call=ToolCall(id="c1", name="upper", arguments={}),
        args={},
        messages=[],
    )


def after_context(base: ToolResult) -> AfterToolCallContext:
    return AfterToolCallContext(
        tool_call=ToolCall(id="c1", name="upper", arguments={}),
        args={},
        result=base,
        is_error=False,
        messages=[],
    )


def turn_context() -> TurnContext:
    assistant = AssistantMessage(
        content=[],
        provider="faux",
        model="faux-1",
        usage=Usage(),
        stop_reason="stop",
        timestamp=0,
    )
    return TurnContext(message=assistant, tool_results=[], messages=[], new_messages=[])


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


class ExtensionLoadingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def write(self, name: str, source: str) -> Path:
        return _write(self.root, name, source)

    def load(self) -> ExtensionRegistry:
        return load_extensions([self.root])

    def test_collects_tools_commands_hooks_and_messages(self) -> None:
        self.write("good.py", GOOD_SOURCE)
        # 下划线开头的文件不是扩展, 也不应该被执行.
        self.write("_skipped.py", "raise RuntimeError('不该加载')\n")

        registry = self.load()

        self.assertEqual(registry.errors, [])
        self.assertEqual(sorted(registry.tools()), ["upper"])
        self.assertEqual(registry.tools()["upper"].name, "upper")
        self.assertEqual(sorted(registry.commands()), ["ping"])
        command = registry.commands()["ping"]
        self.assertEqual(command.description, "回一声")
        self.assertEqual(asyncio.run(_call_command(command, "hi")), "pong hi")
        self.assertEqual(registry.messages, ["from-good"])
        self.assertEqual(sorted(registry.loop_hooks()), ["to_llm"])

        hook = cast(ToLlmHook, registry.loop_hooks()["to_llm"])
        messages = asyncio.run(_call_to_llm(hook, []))
        self.assertEqual(user_texts(messages), ["ext-marker"])

    def test_to_llm_and_transform_context_chain_in_load_order(self) -> None:
        self.write("a_marker.py", CHAIN_A_SOURCE)
        self.write("b_marker.py", CHAIN_B_SOURCE)

        hooks = self.load().loop_hooks()

        to_llm = cast(ToLlmHook, hooks["to_llm"])
        chained = asyncio.run(_call_to_llm(to_llm, []))
        self.assertEqual(user_texts(chained), ["to-a", "to-b"])

        transform = cast(TransformContextHook, hooks["transform_context"])
        transformed = asyncio.run(_call_transform(transform, [], ManualAbort()))
        self.assertEqual(user_texts(transformed), ["ctx-a", "ctx-b"])

    def test_before_tool_call_any_block_wins_with_first_reason(self) -> None:
        self.write("a_noreason.py", BLOCK_NONE_SOURCE)
        self.write("b_reason.py", BLOCK_REASON_SOURCE)
        self.write("c_allow.py", ALLOW_SOURCE)

        hook = cast(BeforeToolCallHook, self.load().loop_hooks()["before_tool_call"])
        result = asyncio.run(_call_before(hook, tool_context(), ManualAbort()))

        self.assertIsInstance(result, BeforeToolCallResult)
        assert isinstance(result, BeforeToolCallResult)
        self.assertTrue(result.block)
        self.assertEqual(result.reason, "扩展禁止")
        self.assertFalse(result.terminate)

    def test_after_tool_call_merges_fields_in_order(self) -> None:
        self.write("a_details.py", AFTER_DETAILS_SOURCE)
        self.write("b_content.py", AFTER_CONTENT_SOURCE)

        hook = cast(AfterToolCallHook, self.load().loop_hooks()["after_tool_call"])
        base = ToolResult(
            content=[TextContent(text="base")],
            details={"base": True},
            structured_content={"s": 1},
        )
        merged = asyncio.run(_call_after(hook, after_context(base), ManualAbort()))

        self.assertIsInstance(merged, AfterToolCallResult)
        assert isinstance(merged, AfterToolCallResult)
        content = merged.content
        self.assertIsNotNone(content)
        assert content is not None
        self.assertIsInstance(content[0], TextContent)
        assert isinstance(content[0], TextContent)
        self.assertEqual(content[0].text, "改过")
        self.assertEqual(merged.details, {"from": "a"})
        self.assertTrue(merged.is_error)
        # content 被替换且没有重新给 structured_content 时, 旧结构化结果作废.
        self.assertIsNone(merged.structured_content)
        # 原执行结果不被修改.
        self.assertEqual(base.details, {"base": True})
        self.assertEqual(base.structured_content, {"s": 1})
        self.assertFalse(base.is_error)

    def test_prepare_request_later_non_empty_fields_win(self) -> None:
        self.write("a_model.py", PREPARE_REQUEST_MODEL_SOURCE)
        self.write("b_messages.py", PREPARE_REQUEST_MESSAGES_SOURCE)

        hook = cast(PrepareRequestHook, self.load().loop_hooks()["prepare_request"])
        context = RequestContext(messages=[], tools={}, model="faux-1")
        update = asyncio.run(_call_prepare_request(hook, context, ManualAbort()))

        self.assertIsInstance(update, RequestUpdate)
        assert isinstance(update, RequestUpdate)
        self.assertEqual(update.model, "faux-2")
        self.assertIsNone(update.tools)
        self.assertIsNotNone(update.messages)
        assert update.messages is not None
        self.assertEqual(user_texts(update.messages), ["prep"])
        # 后一个处理器看到前一个处理器改过的模型; 看不到就会抛错.
        self.assertEqual(context.model, "faux-1")

    def test_prepare_next_turn_and_finish_turn_later_wins(self) -> None:
        self.write("a_turn.py", TURN_A_SOURCE)
        self.write("b_turn.py", TURN_B_SOURCE)

        hooks = self.load().loop_hooks()
        turn = turn_context()

        prepare = cast(PrepareNextTurnHook, hooks["prepare_next_turn"])
        update = asyncio.run(_call_prepare_next(prepare, turn))
        self.assertIsInstance(update, TurnUpdate)
        assert isinstance(update, TurnUpdate)
        self.assertEqual(update.model, "faux-2")
        self.assertIsNotNone(update.messages)
        assert update.messages is not None
        self.assertEqual(user_texts(update.messages), ["next"])

        finish = cast(FinishTurnHook, hooks["finish_turn"])
        decision = asyncio.run(_call_finish(finish, turn, ManualAbort()))
        self.assertEqual(decision, "continue")

    def test_bad_extension_is_isolated(self) -> None:
        self.write("bad.py", BAD_SOURCE)
        self.write("good.py", GOOD_SOURCE)

        registry = self.load()

        self.assertEqual(len(registry.errors), 1)
        error = registry.errors[0]
        self.assertTrue(error.path.endswith("bad.py"))
        self.assertIn("RuntimeError", error.error)
        self.assertIn("坏了", error.error)
        self.assertEqual(sorted(registry.tools()), ["upper"])

    def test_failed_extension_leaves_no_partial_registration(self) -> None:
        self.write("half.py", PARTIAL_SOURCE)

        registry = self.load()

        self.assertEqual(len(registry.errors), 1)
        self.assertIn("装到一半坏了", registry.errors[0].error)
        self.assertEqual(registry.tools(), {})
        self.assertEqual(registry.commands(), {})
        self.assertEqual(registry.loop_hooks(), {})

    def test_empty_and_missing_directories(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()

        registry = load_extensions([empty, self.root / "missing"])

        self.assertEqual(registry.errors, [])
        self.assertEqual(registry.tools(), {})
        self.assertEqual(registry.commands(), {})
        self.assertEqual(registry.loop_hooks(), {})
        self.assertEqual(registry.messages, [])

    def test_draft_without_host_reads_empty_and_rejects_writes(self) -> None:
        draft = ExtensionDraft()

        self.assertEqual(draft.cwd, ".")
        self.assertIsNone(draft.session_backend)
        self.assertIsNone(draft.session_path)
        self.assertEqual(draft.session_entries(), [])
        with self.assertRaises(RuntimeError) as caught:
            draft.append_record("tao.test", {"a": 1})
        self.assertEqual(str(caught.exception), "当前宿主不支持会话记录写入")
        with self.assertRaises(RuntimeError) as spawned:
            asyncio.run(draft.spawn_subagent("做事"))
        self.assertEqual(str(spawned.exception), "当前宿主不支持子代理")

    def test_session_host_delegates_spawn_subagent_to_injected_spawner(self) -> None:
        calls: list[tuple[str, str | None]] = []
        host = SessionHost(cwd=".", session=None)

        async def spawner(task: str, *, name: str | None = None) -> str:
            calls.append((task, name))
            return "lead/reviewer"

        with self.assertRaises(RuntimeError) as missing:
            asyncio.run(host.spawn_subagent("做事"))
        self.assertEqual(str(missing.exception), "当前宿主不支持子代理")
        host.set_spawner(spawner)
        draft = ExtensionDraft(host)
        self.assertEqual(asyncio.run(draft.spawn_subagent("审一遍")), "lead/reviewer")
        self.assertEqual(
            asyncio.run(draft.spawn_subagent("再评审", name="custom")), "lead/reviewer"
        )
        self.assertEqual(calls, [("审一遍", None), ("再评审", "custom")])
        host.set_spawner(None)
        with self.assertRaises(RuntimeError):
            asyncio.run(draft.spawn_subagent("做事"))

    def test_session_host_delegates_ask_and_complete_to_injected_callbacks(self) -> None:
        asked: list[Question] = []
        completed: list[tuple[str, str]] = []
        host = SessionHost(cwd=".", session=None)
        draft = ExtensionDraft(host)

        with self.assertRaises(RuntimeError) as missing:
            asyncio.run(draft.ask_user(Question(text="要生成吗?")))
        self.assertEqual(str(missing.exception), "当前宿主不支持向用户提问")
        with self.assertRaises(RuntimeError) as no_complete:
            asyncio.run(draft.complete("规则", "输入"))
        self.assertEqual(str(no_complete.exception), "当前宿主不支持模型补全")

        async def asker(question: Question) -> str | None:
            asked.append(question)
            return "生成"

        async def completer(instructions: str, prompt: str) -> str | None:
            completed.append((instructions, prompt))
            return '{"intent":"change"}'

        host.set_asker(asker)
        host.set_completer(completer)
        self.assertEqual(asyncio.run(draft.ask_user(Question(text="要生成吗?"))), "生成")
        self.assertEqual(asyncio.run(draft.complete("规则", "输入")), '{"intent":"change"}')
        self.assertEqual([question.text for question in asked], ["要生成吗?"])
        self.assertEqual(completed, [("规则", "输入")])
        host.set_asker(None)
        host.set_completer(None)
        with self.assertRaises(RuntimeError):
            asyncio.run(draft.ask_user(Question(text="要生成吗?")))
        with self.assertRaises(RuntimeError):
            asyncio.run(draft.complete("规则", "输入"))

    def test_host_exposes_session_entries_and_append_record(self) -> None:
        store = SessionStore(self.root / "session.jsonl", cwd=str(self.root))
        store.append_message(UserMessage(content="需求", timestamp=0))
        host = SessionHost(cwd="/repo", session=store)
        draft = ExtensionDraft(host)

        self.assertEqual(draft.cwd, "/repo")
        self.assertIs(draft.session_backend, store.backend)
        self.assertEqual(draft.session_path, str(store.path))
        entries = draft.session_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(host.session_entries(), entries)
        draft.append_record("tao.test", {"a": 1})
        latest = store.branch()[-1]
        self.assertIsInstance(latest, CustomEntry)
        assert isinstance(latest, CustomEntry)
        self.assertEqual(latest.custom_kind, "tao.test")
        self.assertEqual(latest.data, {"a": 1})

    def test_session_host_without_session_reads_empty_and_rejects_writes(self) -> None:
        host = SessionHost(cwd=".", session=None)

        self.assertEqual(host.session_entries(), [])
        with self.assertRaises(RuntimeError):
            host.append_record("tao.test", None)


class ExtensionEndToEndTest(unittest.TestCase):
    """注册表产出的 tools 与 loop_hooks 不改 agent.py 就能改行为."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _write(self.root, "good.py", GOOD_SOURCE)
        _write(self.root, "guard.py", GUARD_SOURCE)
        self.registry = load_extensions([self.root])

    def test_agent_and_loop_config_use_registry_outputs(self) -> None:
        self.assertEqual(self.registry.errors, [])
        hooks = self.registry.loop_hooks()

        # 第一段: Agent 用扩展工具与 to_llm 钩子跑一轮.
        stream = FauxStream(
            [
                FauxStep(
                    text="先来",
                    tool_calls=(ToolCall(id="c1", name="upper", arguments={"text": "hi"}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text="好了"),
            ]
        )
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="提示",
            tools=self.registry.tools(),
            cwd="/repo",
            now_ms=fixed_clock(),
            to_llm=cast(ToLlmHook | None, hooks.get("to_llm")),
        )
        events = asyncio.run(collect(agent.run("跑一下")))

        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(ends), 1)
        result_text = ends[0].result.content[0]
        self.assertIsInstance(result_text, TextContent)
        assert isinstance(result_text, TextContent)
        self.assertEqual(result_text.text, "HI")
        results = [message for message in agent.messages if isinstance(message, ToolResultMessage)]
        self.assertEqual(len(results), 1)
        stored_block = results[0].content[0]
        self.assertIsInstance(stored_block, TextContent)
        assert isinstance(stored_block, TextContent)
        self.assertEqual(stored_block.text, "HI")
        # to_llm 真的改到了供应商看到的请求.
        first_request = stream.requests[0].messages
        self.assertEqual(user_texts(first_request), ["跑一下", "ext-marker"])
        second_request = stream.requests[1].messages
        self.assertEqual(
            [message.role for message in second_request],
            ["system", "user", "assistant", "toolResult", "user"],
        )
        self.assertEqual(user_texts(second_request)[-1], "ext-marker")

        # 第二段: 直接用 LoopConfig 跑, before_tool_call 钩子阻止调用.
        blocked_stream = FauxStream(
            [
                FauxStep(
                    text="试试",
                    tool_calls=(ToolCall(id="c1", name="upper", arguments={"text": "blocked"}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text="知道了"),
            ]
        )
        config = LoopConfig(
            stream=blocked_stream,
            provider="faux",
            model="faux-1",
            cwd="/repo",
            signal=ManualAbort(),
            now_ms=fixed_clock(),
            tools=self.registry.tools(),
            system="提示",
            to_llm=cast(ToLlmHook | None, hooks.get("to_llm")),
            before_tool_call=cast(BeforeToolCallHook | None, hooks.get("before_tool_call")),
        )
        messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        blocked_events = asyncio.run(
            collect(run_loop(config=config, messages=messages, pending=PendingMessages()))
        )

        blocked_ends = [event for event in blocked_events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(blocked_ends), 1)
        self.assertTrue(blocked_ends[0].result.is_error)
        reason = blocked_ends[0].result.content[0]
        self.assertIsInstance(reason, TextContent)
        assert isinstance(reason, TextContent)
        self.assertEqual(reason.text, "扩展不允许")
        self.assertEqual(len(blocked_stream.requests), 2)


if __name__ == "__main__":
    unittest.main()
