"""spawn 版 subagent 工具与后台完成通知自检.

覆盖六类行为: 工具立即返回名字; 成功收尾向父会话追加 user 角色通知并唤醒
wait_for_idle; 失败与中止也通知且不挂住父; 深度与活跃上限拒绝; 两子消息
与 scoped context 互不污染; fork 的前缀等于父会话当前分支.

跑法(在 learn 目录下):

    uv run pytest tests/test_subagent_tool.py -q --no-cov
"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from agent.agent import ManualAbort
from agent.permissions import Permissions
from ai.event import AgentEvent
from ai.message import (
    JsonValue,
    Message,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers.config import ProviderError
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamFn
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)
from runtime.agents import (
    AgentDescriptor,
    AgentHandle,
    AgentPreset,
    AgentRegistry,
    AgentRegistryError,
    AgentScope,
    SubagentManager,
)
from runtime.multiagent import SubagentTool
from runtime.runtime import Runtime
from runtime.session import SessionStore


class ProbeTool:
    """测试用只读探针. 只为一个名字与一段声明, 不真的碰文件."""

    name: str
    label: str
    description: str
    parameters: JsonSchemaObject
    constrained_sampling: ConstrainedSampling | None
    read_only: bool
    category: ToolCategory
    execution_mode: Literal["sequential", "parallel"]
    output_schema: JsonValue
    prompt_snippet: str | None
    prompt_guidelines: str | None

    def __init__(self, name: str) -> None:
        self.name = name
        self.label = name
        self.description = f"{name} 探针工具."
        self.parameters = JsonSchemaObject(properties={})
        self.constrained_sampling = None
        self.read_only = True
        self.category = "read"
        self.execution_mode = "parallel"
        self.output_schema = None
        self.prompt_snippet = None
        self.prompt_guidelines = None

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if isinstance(args, dict):
            return args
        return {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, context, on_update
        return ToolResult(content=[TextContent(text="ok")])


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def user_texts(messages: list[Message]) -> list[str]:
    return [
        message.content
        for message in messages
        if isinstance(message, UserMessage) and isinstance(message.content, str)
    ]


def last_notice(messages: list[Message]) -> str:
    notices = [text for text in user_texts(messages) if text.startswith("source=subagent")]
    assert notices, "父会话没有子代理通知"
    return notices[-1]


def require_handle(registry: AgentRegistry, name: str) -> AgentHandle:
    handle = registry.get(name)
    assert handle is not None
    return handle


def require_session(handle: AgentHandle) -> SessionStore:
    assert handle.session is not None
    return handle.session


def make_lead(
    tmp: str,
    *,
    stream: StreamFn,
    tools: Mapping[str, Tool] | None,
    permissions: Permissions | None = None,
) -> AgentHandle:
    path = Path(tmp) / "lead.jsonl"
    store = SessionStore(path, cwd=tmp)
    runtime = Runtime(
        stream=stream,
        provider="faux",
        model="faux-1",
        cwd=tmp,
        session=store,
        tools=tools,
        permissions=permissions,
    )
    descriptor = AgentDescriptor(
        name="lead",
        parent=None,
        provider="faux",
        model="faux-1",
        cwd=tmp,
        preset=None,
        session_path=str(path),
    )
    return AgentHandle(descriptor=descriptor, runtime=runtime, session=store, scope=AgentScope())


async def call_tool(tool: SubagentTool, params: dict[str, JsonValue], cwd: str) -> ToolResult:
    context = ToolContext(cwd=cwd, signal=ManualAbort())
    return await tool.execute("call-1", params, context)


class SubagentTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp = self._tmp.name
        self.registry = AgentRegistry()
        self.streams: dict[str, StreamFn] = {}
        self.manager = SubagentManager(
            registry=self.registry,
            stream_for=self.stream_for,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def stream_for(self, full_name: str, provider: str, model: str) -> StreamFn:
        del provider, model
        return self.streams[full_name]

    def install_lead(
        self,
        *,
        stream: StreamFn | None = None,
        tools: Mapping[str, Tool] | None = None,
        permissions: Permissions | None = None,
    ) -> AgentHandle:
        lead = make_lead(
            self.tmp,
            stream=stream if stream is not None else FauxStream([]),
            tools=tools,
            permissions=permissions,
        )
        self.registry.register(lead)
        return lead

    def child_stream(self, name: str, steps: list[FauxStep]) -> None:
        self.streams[f"lead/{name}"] = FauxStream(steps)


class ImmediateReturnTest(SubagentTestCase):
    def test_tool_returns_name_before_child_finishes(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="子答复")])
        tool = SubagentTool(self.manager)
        params: dict[str, JsonValue] = {"task": "做一遍", "name": "worker"}

        async def scenario() -> tuple[ToolResult, tuple[str, ...]]:
            result = await call_tool(tool, params, self.tmp)
            running = self.manager.running
            await lead.runtime.wait_for_idle()
            return result, running

        result, running = asyncio.run(scenario())

        self.assertFalse(result.is_error)
        first = result.content[0]
        self.assertIsInstance(first, TextContent)
        assert isinstance(first, TextContent)
        self.assertEqual(first.text, "spawned lead/worker")
        self.assertEqual(running, ("lead/worker",))
        self.assertEqual(self.manager.running, ())
        self.assertEqual(
            require_handle(self.registry, "lead/worker").runtime.messages[-1].role, "assistant"
        )
        self.assertIn("status=completed", last_notice(lead.runtime.messages))

    def test_auto_names_skip_taken_siblings(self) -> None:
        lead = self.install_lead()
        self.child_stream("scout", [FauxStep(text="一")])
        self.child_stream("scout-2", [FauxStep(text="二")])

        async def scenario() -> tuple[str, str]:
            first = await self.manager.spawn(task="第一")
            second = await self.manager.spawn(task="第二")
            await lead.runtime.wait_for_idle()
            return first, second

        first, second = asyncio.run(scenario())

        self.assertEqual((first, second), ("lead/scout", "lead/scout-2"))

    def test_bad_arguments_are_rejected(self) -> None:
        lead = self.install_lead()
        del lead
        tool = SubagentTool(self.manager)
        cases: list[dict[str, JsonValue]] = [
            {},
            {"task": ""},
            {"task": "x", "name": ""},
            {"task": "x", "mode": "bogus"},
            {"task": "x", "preset": 3},
        ]
        for params in cases:
            with self.subTest(params=params), self.assertRaises(ValueError):
                asyncio.run(call_tool(tool, params, self.tmp))

    def test_prepare_arguments_requires_object(self) -> None:
        tool = SubagentTool(self.manager)
        self.assertEqual(tool.prepare_arguments(cast(JsonValue, {"task": "x"})), {"task": "x"})
        with self.assertRaises(ValueError):
            tool.prepare_arguments(cast(JsonValue, []))

    def test_registry_rejection_becomes_error_result(self) -> None:
        lead = self.install_lead()
        for name in ("a", "b", "c", "d"):
            self.child_stream(name, [FauxStep(text=name)])
        self.child_stream("e", [FauxStep(text="e")])
        tool = SubagentTool(self.manager)

        async def scenario() -> ToolResult:
            for name in ("a", "b", "c", "d"):
                await self.manager.spawn(task=f"任务{name}", name=name)
            result = await call_tool(tool, {"task": "第五个", "name": "e"}, self.tmp)
            await lead.runtime.wait_for_idle()
            return result

        result = asyncio.run(scenario())

        self.assertTrue(result.is_error)
        first = result.content[0]
        self.assertIsInstance(first, TextContent)
        assert isinstance(first, TextContent)
        self.assertIn("活跃子代理已达上限 4", first.text)
        self.assertIsNone(self.registry.get("lead/e"))


class CompletionNoticeTest(SubagentTestCase):
    def test_parent_turn_spawns_then_notice_arrives(self) -> None:
        parent_stream = FauxStream(
            [
                FauxStep(
                    tool_calls=(
                        ToolCall(
                            id="call-1",
                            name="subagent",
                            arguments={"task": "算", "name": "worker"},
                        ),
                    ),
                    stop_reason="toolUse",
                ),
                FauxStep(text="收到"),
            ]
        )
        lead = self.install_lead(
            stream=parent_stream,
            tools={"subagent": SubagentTool(self.manager)},
            permissions=Permissions(mode="allow"),
        )
        self.child_stream("worker", [FauxStep(text="子答复")])

        async def scenario() -> None:
            await collect(lead.runtime.run("派个子代理"))
            await lead.runtime.wait_for_idle()

        asyncio.run(scenario())
        results = [
            message for message in lead.runtime.messages if isinstance(message, ToolResultMessage)
        ]
        notice = last_notice(lead.runtime.messages)

        self.assertEqual(len(results), 1)
        first = results[0].content[0]
        self.assertIsInstance(first, TextContent)
        assert isinstance(first, TextContent)
        self.assertEqual(first.text, "spawned lead/worker")
        self.assertTrue(notice.startswith("source=subagent name=lead/worker status=completed"))

    def test_successful_child_appends_completed_notice(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="算好了")])

        async def scenario() -> str:
            name = await self.manager.spawn(task="算 1+1", name="worker")
            await lead.runtime.wait_for_idle()
            return name

        name = asyncio.run(scenario())
        notice = last_notice(lead.runtime.messages)

        self.assertEqual(name, "lead/worker")
        self.assertTrue(notice.startswith("source=subagent name=lead/worker status=completed"))
        self.assertIn("算好了", notice)
        self.assertIn("算 1+1", user_texts(require_handle(self.registry, name).runtime.messages))

    def test_aborted_child_appends_aborted_notice(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="来不及")])

        async def scenario() -> str:
            name = await self.manager.spawn(task="长任务", name="worker")
            await self.manager.end(name)
            await lead.runtime.wait_for_idle()
            return name

        name = asyncio.run(scenario())
        handle = require_handle(self.registry, name)
        notice = last_notice(lead.runtime.messages)

        self.assertTrue(notice.startswith("source=subagent name=lead/worker status=aborted"))
        self.assertEqual(handle.status, "ended")

    def test_empty_output_and_long_output_are_summarized(self) -> None:
        lead = self.install_lead()
        manager = SubagentManager(
            registry=self.registry,
            tools={"probe": ProbeTool("probe")},
            stream_for=self.stream_for,
        )
        self.child_stream(
            "quiet",
            [
                FauxStep(
                    tool_calls=(ToolCall(id="call-1", name="probe", arguments={}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text=""),
            ],
        )
        self.child_stream("loud", [FauxStep(text="x" * 600)])

        async def scenario() -> None:
            await manager.spawn(task="只调工具", name="quiet")
            await manager.spawn(task="说很多", name="loud")
            await lead.runtime.wait_for_idle()

        asyncio.run(scenario())
        notices = user_texts(lead.runtime.messages)

        self.assertTrue(any("name=lead/quiet status=completed" in notice for notice in notices))
        self.assertTrue(any("(无输出)" in notice for notice in notices))
        loud = next(notice for notice in notices if "name=lead/loud" in notice)
        self.assertIn("x" * 500 + "...", loud)
        self.assertNotIn("x" * 501, loud)


class FailureNoticeTest(SubagentTestCase):
    def test_child_agent_failure_notifies_and_does_not_hang(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [])

        async def scenario() -> None:
            await self.manager.spawn(task="会失败", name="worker")
            await lead.runtime.wait_for_idle()

        asyncio.run(scenario())
        notice = last_notice(lead.runtime.messages)

        self.assertTrue(notice.startswith("source=subagent name=lead/worker status=failed"))
        self.assertIn("剧本用完了", notice)

    def test_child_runtime_failure_notifies(self) -> None:
        lead = self.install_lead()
        self.child_stream("broken", [FauxStep(text="不会跑到")])

        async def scenario() -> str:
            name = await self.manager.spawn(task="落盘坏掉", name="broken")
            Path(require_session(require_handle(self.registry, name)).path).mkdir(parents=True)
            await lead.runtime.wait_for_idle()
            return name

        asyncio.run(scenario())
        notice = last_notice(lead.runtime.messages)

        self.assertTrue(notice.startswith("source=subagent name=lead/broken status=failed"))
        self.assertTrue(notice.split("\n\n", 1)[1])


class LimitTest(SubagentTestCase):
    def test_active_limit_rejects_fifth_and_end_releases_slot(self) -> None:
        lead = self.install_lead()
        for name in ("a", "b", "c", "d"):
            self.child_stream(name, [FauxStep(text=name)])
        self.child_stream("e", [FauxStep(text="e")])

        async def scenario() -> AgentRegistryError:
            for name in ("a", "b", "c", "d"):
                await self.manager.spawn(task=f"任务{name}", name=name)
            rejected = AgentRegistryError("第五个本应被拒绝")
            try:
                await self.manager.spawn(task="第五个", name="e")
            except AgentRegistryError as error:
                rejected = error
            else:
                raise AssertionError("第五个活跃子代理本应被拒绝")
            await self.manager.end("lead/a")
            fifth = await self.manager.spawn(task="第五个", name="e")
            assert fifth == "lead/e"
            await lead.runtime.wait_for_idle()
            return rejected

        error = asyncio.run(scenario())

        self.assertIn("活跃子代理已达上限 4", str(error))
        self.assertEqual(self.registry.active_count, 4)

    def test_depth_limit_rejects_grandchild(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="子")])

        async def scenario() -> AgentRegistryError:
            child = await self.manager.spawn(task="子任务", name="worker")
            nested = SubagentManager(
                registry=self.registry,
                parent=child,
                stream_for=self.stream_for,
            )
            rejected = AgentRegistryError("孙代理本应被拒绝")
            try:
                await nested.spawn(task="孙任务", name="deep")
            except AgentRegistryError as error:
                rejected = error
            else:
                raise AssertionError("孙代理本应被深度上限拒绝")
            await lead.runtime.wait_for_idle()
            return rejected

        error = asyncio.run(scenario())

        self.assertIn("深度超过上限 1", str(error))
        self.assertIsNone(self.registry.get("lead/worker/deep"))

    def test_parent_must_be_registered(self) -> None:
        orphan = SubagentManager(registry=AgentRegistry(), stream_for=self.stream_for)
        with self.assertRaises(AgentRegistryError):
            asyncio.run(orphan.spawn(task="没有父", name="worker"))

    def test_unknown_preset_is_rejected(self) -> None:
        self.install_lead()
        with self.assertRaises(AgentRegistryError):
            asyncio.run(self.manager.spawn(task="没有配方", name="worker", preset="missing"))

    def test_default_stream_factory_reports_provider_error(self) -> None:
        self.install_lead()
        manager = SubagentManager(registry=self.registry)
        with self.assertRaises(ProviderError):
            asyncio.run(manager.spawn(task="真流", name="worker"))


class IsolationTest(SubagentTestCase):
    def test_two_children_keep_their_own_messages(self) -> None:
        lead = self.install_lead()
        self.child_stream("alpha", [FauxStep(text="答A")])
        self.child_stream("beta", [FauxStep(text="答B")])

        async def scenario() -> tuple[AgentHandle, AgentHandle]:
            await self.manager.spawn(task="问A", name="alpha")
            await self.manager.spawn(task="问B", name="beta")
            await lead.runtime.wait_for_idle()
            return (
                require_handle(self.registry, "lead/alpha"),
                require_handle(self.registry, "lead/beta"),
            )

        alpha, beta = asyncio.run(scenario())

        self.assertEqual(user_texts(alpha.runtime.messages), ["问A"])
        self.assertEqual(user_texts(beta.runtime.messages), ["问B"])
        notices = user_texts(lead.runtime.messages)
        self.assertEqual(len(notices), 2)
        self.assertTrue(any("name=lead/alpha" in notice for notice in notices))
        self.assertTrue(any("name=lead/beta" in notice for notice in notices))
        self.assertNotEqual(
            require_session(alpha).path,
            require_session(beta).path,
        )

    def test_scoped_context_comes_from_manager_not_parent(self) -> None:
        lead = self.install_lead()
        lead.runtime.update_tools({"lead-probe": ProbeTool("lead-probe")})
        manager = SubagentManager(
            registry=self.registry,
            tools={"child-probe": ProbeTool("child-probe")},
            stream_for=self.stream_for,
        )
        self.child_stream("worker", [FauxStep(text="答")])

        async def scenario() -> AgentHandle:
            name = await manager.spawn(task="看工具", name="worker")
            handle = require_handle(self.registry, name)
            await lead.runtime.wait_for_idle()
            return handle

        handle = asyncio.run(scenario())

        self.assertIn("- lead-probe:", lead.runtime.prompt_text)
        self.assertIn("- child-probe:", handle.runtime.prompt_text)
        self.assertNotIn("- lead-probe:", handle.runtime.prompt_text)
        assert handle.scope is not None
        self.assertEqual(set(handle.scope.tools or {}), {"child-probe"})

    def test_preset_supplies_scoped_context_and_model(self) -> None:
        lead = self.install_lead()
        permissions = Permissions(mode="allow")
        preset = AgentPreset(
            name="auditor",
            provider="faux-2",
            model="faux-2",
            tools={"preset-probe": ProbeTool("preset-probe")},
            permissions=permissions,
        )
        manager = SubagentManager(
            registry=self.registry,
            presets={"auditor": preset},
            stream_for=self.stream_for,
        )
        self.child_stream("audited", [FauxStep(text="审完")])

        async def scenario() -> AgentHandle:
            name = await manager.spawn(task="审一遍", name="audited", preset="auditor")
            handle = require_handle(self.registry, name)
            await lead.runtime.wait_for_idle()
            return handle

        handle = asyncio.run(scenario())

        self.assertEqual(handle.descriptor.provider, "faux-2")
        self.assertEqual(handle.descriptor.model, "faux-2")
        self.assertEqual(handle.descriptor.preset, "auditor")
        self.assertIn("- preset-probe:", handle.runtime.prompt_text)
        assert handle.scope is not None
        self.assertIs(handle.scope.permissions, permissions)


class ForkPrefixTest(SubagentTestCase):
    def test_fork_starts_from_parent_prefix_then_detaches(self) -> None:
        lead = self.install_lead()
        session = require_session(lead)
        session.append_message(UserMessage(content="一", timestamp=1))
        session.append_message(UserMessage(content="二", timestamp=2))
        prefix = lead.runtime.messages
        self.child_stream("branch", [FauxStep(text="接着做")])

        async def scenario() -> tuple[list[Message], AgentHandle]:
            name = await self.manager.spawn(task="子任务", name="branch", mode="fork")
            handle = require_handle(self.registry, name)
            before = handle.runtime.messages
            await lead.runtime.wait_for_idle()
            return before, handle

        before, handle = asyncio.run(scenario())

        self.assertEqual(before, prefix)
        self.assertEqual(user_texts(handle.runtime.messages), ["一", "二", "子任务"])
        self.assertEqual(handle.runtime.messages[0].role, "system")
        self.assertNotEqual(require_session(handle).path, session.path)
        self.assertFalse(
            any(event.type == "subagent/descriptor" for event in require_session(handle).events())
        )


if __name__ == "__main__":
    unittest.main()
