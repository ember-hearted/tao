"""子代理收口自检: send_message, list_agents, wait_agent 与冷恢复.

覆盖六类行为:
1. 忙时投递走 steer, 空闲投递走 follow_up 并唤醒;
2. 已收尾与离线的子代理按描述符冷恢复 Runtime 后投递;
3. list_agents 的行与状态 (含被截断的描述);
4. wait_agent 的成功, 失败, 中止与超时 pending;
5. 收尾通知去重与活跃名额;
6. 三个工具的协议面: 参数校验, 错误结果与结构化输出.

跑法(在仓库根目录):

    uv run pytest tests/test_subagent_tools.py -q --no-cov
"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from agent.agent import ManualAbort
from agent.agents import (
    AgentDescriptor,
    AgentHandle,
    AgentInfo,
    AgentPreset,
    AgentRegistry,
    AgentRegistryError,
    AgentScope,
    AgentWaitInfo,
    SubagentManager,
)
from agent.multiagent import (
    AgentRow,
    AgentWaitRow,
    ListAgentsTool,
    SendMessageTool,
    WaitAgentTool,
)
from agent.permissions import Permissions
from agent.runtime import Runtime
from agent.session import SessionStore
from ai.message import (
    JsonValue,
    Message,
    TextContent,
    ToolCall,
    UserMessage,
)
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


class RaisingLister:
    """列表适配器失败: 工具应把它转成 is_error 结果."""

    def list_agents(self) -> Sequence[AgentRow]:
        raise RuntimeError("列表坏了")


class RaisingWaiter:
    """等待适配器失败: 工具应把它转成 is_error 结果."""

    async def wait_agent(
        self,
        *,
        names: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> Sequence[AgentWaitRow]:
        del names, timeout
        raise RuntimeError("等待坏了")


class GateTool:
    """测试用只读工具: 等到 gate 放开才返回, 让子代理停在工具批中间."""

    name = "gate"
    label = "gate"
    description = "gate 测试工具."
    parameters = JsonSchemaObject(properties={})
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None

    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate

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
        await self._gate.wait()
        return ToolResult(content=[TextContent(text="放开了")])


async def call_tool(tool: Tool, params: dict[str, JsonValue], cwd: str) -> ToolResult:
    context = ToolContext(cwd=cwd, signal=ManualAbort())
    return await tool.execute("call-1", params, context)


async def drain(handle: AgentHandle, text: str) -> None:
    async for _ in handle.runtime.run(text):
        pass


def user_texts(messages: Sequence[Message]) -> list[str]:
    return [
        message.content
        for message in messages
        if isinstance(message, UserMessage) and isinstance(message.content, str)
    ]


def notices(messages: Sequence[Message]) -> list[str]:
    return [text for text in user_texts(messages) if text.startswith("source=subagent")]


def text_of(result: ToolResult) -> str:
    first = result.content[0]
    assert isinstance(first, TextContent)
    return first.text


def require_handle(registry: AgentRegistry, name: str) -> AgentHandle:
    handle = registry.get(name)
    assert handle is not None
    return handle


def require_session(handle: AgentHandle) -> SessionStore:
    assert handle.session is not None
    return handle.session


def make_lead(tmp: str, *, stream: StreamFn, tools: Mapping[str, Tool] | None) -> AgentHandle:
    path = Path(tmp) / "lead.jsonl"
    store = SessionStore(path, cwd=tmp)
    runtime = Runtime(
        stream=stream,
        provider="faux",
        model="faux-1",
        cwd=tmp,
        session=store,
        tools=tools,
        permissions=Permissions(mode="allow"),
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


def reopen_lead(tmp: str, handle: AgentHandle, *, stream: StreamFn) -> AgentHandle:
    """在同一个会话文件上重开一份 lead, 模拟进程重启后的冷启动."""
    session = require_session(handle)
    descriptor = handle.descriptor
    store = SessionStore(session.path, cwd=tmp)
    runtime = Runtime(
        stream=stream,
        provider=descriptor.provider,
        model=descriptor.model,
        cwd=descriptor.cwd,
        session=store,
    )
    return AgentHandle(
        descriptor=descriptor,
        runtime=runtime,
        session=store,
        scope=AgentScope(),
    )


class SubagentToolsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp = self._tmp.name
        self.registry = AgentRegistry()
        self.streams: dict[str, StreamFn] = {}
        self.manager = SubagentManager(registry=self.registry, stream_for=self.stream_for)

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
    ) -> AgentHandle:
        lead = make_lead(
            self.tmp,
            stream=stream if stream is not None else FauxStream([]),
            tools=tools,
        )
        self.registry.register(lead)
        return lead

    def child_stream(self, name: str, steps: list[FauxStep]) -> FauxStream:
        stream = FauxStream(steps)
        self.streams[f"lead/{name}"] = stream
        return stream


class BusySteerTest(SubagentToolsTestCase):
    def test_running_child_receives_steer_after_its_tool_batch(self) -> None:
        lead = self.install_lead()
        stream = self.child_stream(
            "worker",
            [
                FauxStep(
                    tool_calls=(ToolCall(id="call-1", name="gate", arguments={}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text="收到"),
            ],
        )

        async def scenario() -> str:
            gate = asyncio.Event()
            manager = SubagentManager(
                registry=self.registry,
                tools={"gate": GateTool(gate)},
                stream_for=self.stream_for,
            )
            name = await manager.spawn(task="先做事", name="worker")
            await asyncio.sleep(0)
            delivery = await manager.send_message(name=name, text="换个方向")
            gate.set()
            await lead.runtime.wait_for_idle()
            return delivery

        delivery = asyncio.run(scenario())

        self.assertEqual(delivery, "steered")
        self.assertEqual(user_texts(stream.requests[1].messages), ["先做事", "换个方向"])
        self.assertIn("status=completed", notices(lead.runtime.messages)[-1])

    def test_lead_and_unknown_targets_are_rejected(self) -> None:
        self.install_lead()

        with self.subTest(target="lead"), self.assertRaises(AgentRegistryError):
            asyncio.run(self.manager.send_message(name="lead", text="喂"))
        with self.subTest(target="missing"), self.assertRaises(AgentRegistryError):
            asyncio.run(self.manager.send_message(name="lead/missing", text="喂"))


class IdleFollowUpTest(SubagentToolsTestCase):
    def test_idle_child_is_woken_with_follow_up(self) -> None:
        lead = self.install_lead()
        stream = self.child_stream("worker", [FauxStep(text="先答"), FauxStep(text="再答")])
        self.registry.spawn(name="worker", stream=stream)

        async def scenario() -> str:
            delivery = await self.manager.send_message(name="lead/worker", text="补一句")
            await lead.runtime.wait_for_idle()
            return delivery

        delivery = asyncio.run(scenario())
        handle = require_handle(self.registry, "lead/worker")

        self.assertEqual(delivery, "followed-up")
        self.assertEqual(user_texts(stream.requests[1].messages), ["补一句"])
        self.assertEqual(handle.run_status, "completed")
        self.assertIn("status=completed", notices(lead.runtime.messages)[-1])


class ColdRecoveryTest(SubagentToolsTestCase):
    def test_finished_child_is_restored_then_delivered(self) -> None:
        lead = self.install_lead()
        stream = self.child_stream("worker", [FauxStep(text="第一答"), FauxStep(text="第二答")])

        async def scenario() -> tuple[str, str, Runtime]:
            name = await self.manager.spawn(task="做一遍", name="worker")
            await lead.runtime.wait_for_idle()
            old_runtime = require_handle(self.registry, name).runtime
            delivery = await self.manager.send_message(name=name, text="接着做")
            await lead.runtime.wait_for_idle()
            return name, delivery, old_runtime

        name, delivery, old_runtime = asyncio.run(scenario())
        handle = require_handle(self.registry, name)

        self.assertEqual(delivery, "recovered")
        self.assertIsNot(handle.runtime, old_runtime)
        self.assertEqual(user_texts(handle.runtime.messages), ["做一遍", "接着做"])
        self.assertEqual(len(notices(lead.runtime.messages)), 2)
        self.assertIn("第二答", notices(lead.runtime.messages)[-1])
        self.assertEqual(user_texts(stream.requests[-1].messages), ["做一遍", "接着做"])

    def test_offline_child_is_recovered_from_the_parent_log(self) -> None:
        old_lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="第一答")])

        async def first_run() -> None:
            await self.manager.spawn(task="做一遍", name="worker")
            await old_lead.runtime.wait_for_idle()

        asyncio.run(first_run())
        child_path = Path(require_handle(self.registry, "lead/worker").descriptor.session_path)
        self.streams["lead/worker"] = FauxStream([FauxStep(text="离线答")])

        new_lead = reopen_lead(self.tmp, old_lead, stream=FauxStream([]))
        registry = AgentRegistry()
        registry.register(new_lead)
        manager = SubagentManager(registry=registry, stream_for=self.stream_for)

        async def second_run() -> tuple[str, AgentHandle, tuple[AgentInfo, ...]]:
            delivery = await manager.send_message(name="lead/worker", text="离线补一句")
            await new_lead.runtime.wait_for_idle()
            handle = require_handle(registry, "lead/worker")
            return delivery, handle, manager.list_agents()

        delivery, handle, rows = asyncio.run(second_run())

        self.assertEqual(delivery, "recovered")
        self.assertTrue(child_path.exists())
        self.assertEqual(user_texts(handle.runtime.messages), ["做一遍", "离线补一句"])
        self.assertIn("离线答", notices(new_lead.runtime.messages)[-1])
        self.assertEqual(handle.status, "ended")
        self.assertFalse(next(row for row in rows if row.name == "lead/worker").active)

    def test_preset_child_is_restored_with_its_scope(self) -> None:
        lead = self.install_lead()
        manager = SubagentManager(
            registry=self.registry,
            presets={"auditor": AgentPreset(name="auditor", provider="faux-2", model="faux-2")},
            stream_for=self.stream_for,
        )
        self.child_stream("audited", [FauxStep(text="审完"), FauxStep(text="再审")])

        async def scenario() -> tuple[str, str]:
            name = await manager.spawn(task="审一遍", name="audited", preset="auditor")
            await lead.runtime.wait_for_idle()
            delivery = await manager.send_message(name=name, text="再补一句")
            await lead.runtime.wait_for_idle()
            return name, delivery

        name, delivery = asyncio.run(scenario())
        handle = require_handle(self.registry, name)

        self.assertEqual(delivery, "recovered")
        self.assertEqual(handle.descriptor.preset, "auditor")
        self.assertEqual(handle.descriptor.provider, "faux-2")
        self.assertEqual(user_texts(handle.runtime.messages), ["审一遍", "再补一句"])

    def test_unknown_target_is_reported_by_the_tool(self) -> None:
        self.install_lead()
        tool = SendMessageTool(self.manager)
        result = asyncio.run(call_tool(tool, {"target": "lead/missing", "text": "喂"}, self.tmp))

        self.assertTrue(result.is_error)
        self.assertIn("没有这个子代理", text_of(result))


class ListAgentsTest(SubagentToolsTestCase):
    def test_rows_report_lifecycle_description_and_active(self) -> None:
        lead = self.install_lead()
        self.child_stream("done", [FauxStep(text="好了")])
        self.child_stream("bad", [])
        dormant = self.registry.spawn(name="dormant", stream=FauxStream([]))

        async def scenario() -> None:
            await self.manager.spawn(task="说一句", name="done")
            await self.manager.spawn(task="会失败", name="bad")
            await lead.runtime.wait_for_idle()

        asyncio.run(scenario())
        rows = {row.name: row for row in self.manager.list_agents()}

        self.assertEqual(rows["lead"].status, "idle")
        self.assertIsNone(rows["lead"].parent)
        self.assertFalse(rows["lead"].active)
        self.assertEqual(rows["lead/dormant"].status, "idle")
        self.assertTrue(rows["lead/dormant"].active)
        self.assertEqual(rows["lead/dormant"].session_path, dormant.descriptor.session_path)
        self.assertEqual(rows["lead/done"].status, "completed")
        self.assertEqual(rows["lead/done"].description, "说一句")
        self.assertTrue(rows["lead/done"].active)
        self.assertEqual(rows["lead/bad"].status, "failed")
        self.assertEqual(rows["lead/bad"].description, "会失败")

        result = asyncio.run(call_tool(ListAgentsTool(self.manager), {}, self.tmp))
        text = text_of(result)
        header, first_row = text.splitlines()[0], text.splitlines()[1]

        self.assertEqual(
            header.split(),
            ["name", "parent", "status", "active", "preset", "session_path", "description"],
        )
        self.assertIn("lead", first_row)
        self.assertIn("lead/done", text)
        self.assertIn("completed", text)
        structured = result.structured_content
        self.assertIsInstance(structured, list)
        assert isinstance(structured, list)
        self.assertEqual(len(structured), len(rows))

    def test_long_description_is_truncated(self) -> None:
        lead = self.install_lead()
        self.child_stream("wordy", [FauxStep(text="好")])

        async def scenario() -> None:
            await self.manager.spawn(task="x" * 200, name="wordy")
            await lead.runtime.wait_for_idle()

        asyncio.run(scenario())
        row = next(row for row in self.manager.list_agents() if row.name == "lead/wordy")

        self.assertEqual(row.description, "x" * 120 + "...")

    def test_empty_registry_renders_the_header_only(self) -> None:
        tool = ListAgentsTool(SubagentManager(registry=AgentRegistry()))
        result = asyncio.run(call_tool(tool, {}, self.tmp))

        self.assertEqual(len(text_of(result).splitlines()), 1)
        self.assertEqual(result.structured_content, [])


class WaitAgentTest(SubagentToolsTestCase):
    def test_waits_for_named_targets_and_all(self) -> None:
        lead = self.install_lead()
        self.child_stream("alpha", [FauxStep(text="答A")])
        self.child_stream("beta", [FauxStep(text="答B")])

        async def scenario() -> tuple[tuple[AgentWaitInfo, ...], tuple[AgentWaitInfo, ...]]:
            await self.manager.spawn(task="问A", name="alpha")
            await self.manager.spawn(task="问B", name="beta")
            named = await self.manager.wait_agent(names=("lead/alpha", "lead/beta"))
            everything = await self.manager.wait_agent()
            return named, everything

        named, everything = asyncio.run(scenario())

        self.assertEqual(
            [(row.name, row.status, row.pending) for row in named],
            [
                ("lead/alpha", "completed", False),
                ("lead/beta", "completed", False),
            ],
        )
        self.assertEqual([row.summary for row in named], ["答A", "答B"])
        self.assertEqual([row.name for row in everything], ["lead/alpha", "lead/beta"])
        self.assertEqual(len(notices(lead.runtime.messages)), 2)

    def test_failed_child_settles_with_error_summary(self) -> None:
        self.install_lead()
        self.child_stream("bad", [])

        async def scenario() -> tuple[AgentWaitInfo, ...]:
            name = await self.manager.spawn(task="会失败", name="bad")
            return await self.manager.wait_agent(names=(name,))

        rows = asyncio.run(scenario())

        self.assertEqual(rows[0].status, "failed")
        self.assertFalse(rows[0].pending)
        self.assertIn("剧本用完了", rows[0].summary)

    def test_aborted_child_settles(self) -> None:
        self.install_lead()
        self.child_stream(
            "slow",
            [
                FauxStep(
                    tool_calls=(ToolCall(id="call-1", name="gate", arguments={}),),
                    stop_reason="toolUse",
                )
            ],
        )

        async def scenario() -> tuple[AgentWaitInfo, ...]:
            gate = asyncio.Event()
            manager = SubagentManager(
                registry=self.registry,
                tools={"gate": GateTool(gate)},
                stream_for=self.stream_for,
            )
            name = await manager.spawn(task="慢活", name="slow")
            await asyncio.sleep(0)
            await manager.end(name)
            gate.set()
            return await manager.wait_agent(names=(name,))

        rows = asyncio.run(scenario())

        self.assertEqual(rows[0].status, "aborted")
        self.assertFalse(rows[0].pending)

    def test_timeout_returns_pending_without_hanging(self) -> None:
        lead = self.install_lead()
        self.child_stream(
            "slow",
            [
                FauxStep(
                    tool_calls=(ToolCall(id="call-1", name="gate", arguments={}),),
                    stop_reason="toolUse",
                )
            ],
        )

        async def scenario() -> tuple[AgentWaitInfo, ...]:
            gate = asyncio.Event()
            manager = SubagentManager(
                registry=self.registry,
                tools={"gate": GateTool(gate)},
                stream_for=self.stream_for,
            )
            name = await manager.spawn(task="慢活", name="slow")
            await asyncio.sleep(0)
            rows = await manager.wait_agent(names=(name,), timeout=0.01)
            gate.set()
            await lead.runtime.wait_for_idle()
            return rows

        rows = asyncio.run(scenario())

        self.assertEqual(rows[0].status, "pending")
        self.assertTrue(rows[0].pending)

    def test_idle_target_returns_immediately(self) -> None:
        self.install_lead()
        self.registry.spawn(name="dormant", stream=FauxStream([]))

        async def scenario() -> tuple[AgentWaitInfo, ...]:
            return await self.manager.wait_agent(names=("lead/dormant",))

        rows = asyncio.run(scenario())

        self.assertEqual(rows[0].status, "idle")
        self.assertFalse(rows[0].pending)

    def test_streaming_child_without_manager_task_is_waited(self) -> None:
        self.install_lead()
        stream = self.child_stream(
            "manual",
            [
                FauxStep(
                    tool_calls=(ToolCall(id="call-1", name="gate", arguments={}),),
                    stop_reason="toolUse",
                )
            ],
        )

        async def scenario() -> tuple[tuple[AgentWaitInfo, ...], AgentHandle]:
            gate = asyncio.Event()
            child = self.registry.spawn(
                name="manual", stream=stream, tools={"gate": GateTool(gate)}
            )
            job = asyncio.create_task(drain(child, "手动跑"))
            await asyncio.sleep(0)
            rows = await self.manager.wait_agent(names=("lead/manual",), timeout=0.01)
            gate.set()
            await job
            return rows, child

        rows, child = asyncio.run(scenario())

        self.assertEqual(rows[0].status, "pending")
        self.assertTrue(rows[0].pending)
        self.assertEqual(user_texts(child.runtime.messages), ["手动跑"])

    def test_unknown_and_lead_targets_are_rejected(self) -> None:
        self.install_lead()
        for name in ("lead", "lead/missing"):
            with self.subTest(name=name), self.assertRaises(AgentRegistryError):
                asyncio.run(self.manager.wait_agent(names=(name,)))

    def test_tool_reports_rows_and_validates_parameters(self) -> None:
        lead = self.install_lead()
        self.child_stream("alpha", [FauxStep(text="答A")])
        tool = WaitAgentTool(self.manager)

        async def scenario() -> ToolResult:
            await self.manager.spawn(task="问A", name="alpha")
            return await call_tool(tool, {"targets": ["lead/alpha"], "timeout": 5}, self.tmp)

        result = asyncio.run(scenario())
        text = text_of(result)

        self.assertIn("lead/alpha completed", text)
        self.assertIn("答A", text)
        structured = result.structured_content
        self.assertIsInstance(structured, list)
        assert isinstance(structured, list)
        self.assertEqual(len(structured), 1)
        self.assertTrue(notices(lead.runtime.messages))

        invalid: list[dict[str, JsonValue]] = [
            {"targets": "lead/alpha"},
            {"targets": [""]},
            {"targets": [3]},
            {"timeout": True},
            {"timeout": -1},
        ]
        for params in invalid:
            with self.subTest(params=params), self.assertRaises(ValueError):
                asyncio.run(call_tool(tool, params, self.tmp))

    def test_empty_registry_reports_no_children(self) -> None:
        tool = WaitAgentTool(SubagentManager(registry=AgentRegistry()))
        result = asyncio.run(call_tool(tool, {}, self.tmp))

        self.assertEqual(text_of(result), "没有子代理")


class NoticeAndCapacityTest(SubagentToolsTestCase):
    def test_settle_notifies_only_once_per_run(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="答")])

        async def scenario() -> tuple[AgentHandle, int, int, bool]:
            name = await self.manager.spawn(task="做一遍", name="worker")
            await lead.runtime.wait_for_idle()
            handle = require_handle(self.registry, name)
            before = len(notices(lead.runtime.messages))
            self.manager._settle(
                lead.runtime,
                require_session(lead),
                handle,
                "completed",
                None,
            )
            second_claim = handle.settle("completed")
            await asyncio.wait_for(lead.runtime.wait_for_idle(), timeout=1)
            return handle, before, len(notices(lead.runtime.messages)), second_claim

        handle, before, after, second_claim = asyncio.run(scenario())

        self.assertEqual(before, 1)
        self.assertEqual(after, 1)
        self.assertFalse(second_claim)
        self.assertEqual(handle.run_status, "completed")

    def test_active_slots_are_listed_and_released_by_end(self) -> None:
        lead = self.install_lead()
        for name in ("a", "b", "c", "d"):
            self.registry.spawn(name=name, stream=FauxStream([]))

        active = [row.name for row in self.manager.list_agents() if row.active]
        self.assertEqual(active, ["lead/a", "lead/b", "lead/c", "lead/d"])
        with self.assertRaises(AgentRegistryError):
            asyncio.run(self.manager.spawn(task="第五个", name="e"))

        self.child_stream("e", [FauxStep(text="e")])

        async def scenario() -> str:
            await self.manager.end("lead/a")
            name = await self.manager.spawn(task="第五个", name="e")
            await lead.runtime.wait_for_idle()
            return name

        name = asyncio.run(scenario())
        rows = {row.name: row for row in self.manager.list_agents()}

        self.assertEqual(name, "lead/e")
        self.assertFalse(rows["lead/a"].active)
        self.assertTrue(rows["lead/e"].active)
        self.assertEqual(self.registry.active_count, 4)


class ToolProtocolTest(SubagentToolsTestCase):
    def test_tools_accept_only_object_arguments(self) -> None:
        self.install_lead()
        tools: list[Tool] = [
            SendMessageTool(self.manager),
            ListAgentsTool(self.manager),
            WaitAgentTool(self.manager),
        ]
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertEqual(tool.prepare_arguments(cast(JsonValue, {})), {})
                with self.assertRaises(ValueError):
                    tool.prepare_arguments(cast(JsonValue, []))

    def test_tools_turn_adapter_failures_into_error_results(self) -> None:
        lister = asyncio.run(call_tool(ListAgentsTool(RaisingLister()), {}, self.tmp))
        waiter = asyncio.run(call_tool(WaitAgentTool(RaisingWaiter()), {}, self.tmp))
        missing = asyncio.run(
            call_tool(WaitAgentTool(self.manager), {"targets": ["lead/missing"]}, self.tmp)
        )

        self.assertTrue(lister.is_error)
        self.assertIn("列表坏了", text_of(lister))
        self.assertTrue(waiter.is_error)
        self.assertIn("等待坏了", text_of(waiter))
        self.assertTrue(missing.is_error)
        self.assertIn("没有这个子代理", text_of(missing))

    def test_send_message_requires_text_and_validates_arguments(self) -> None:
        lead = self.install_lead()
        self.child_stream("worker", [FauxStep(text="答"), FauxStep(text="再答")])
        tool = SendMessageTool(self.manager)

        async def scenario() -> ToolResult:
            name = await self.manager.spawn(task="做一遍", name="worker")
            await lead.runtime.wait_for_idle()
            delivered = await call_tool(
                tool, {"target": name, "delivery": "x", "text": "接着做"}, self.tmp
            )
            await lead.runtime.wait_for_idle()
            return delivered

        delivered = asyncio.run(scenario())

        self.assertFalse(delivered.is_error)
        self.assertEqual(text_of(delivered), "recovered lead/worker")
        with self.subTest(params={}), self.assertRaises(ValueError):
            asyncio.run(call_tool(tool, {}, self.tmp))
        with self.subTest(params={"target": "lead/worker"}), self.assertRaises(ValueError):
            asyncio.run(call_tool(tool, {"target": "lead/worker"}, self.tmp))


class BackgroundSpawnTest(SubagentToolsTestCase):
    def test_background_child_is_silent_and_frees_active_slot(self) -> None:
        lead = self.install_lead()
        for suffix in ("", "-2", "-3", "-4"):
            self.child_stream(f"reviewer{suffix}", [FauxStep(text="完成")])

        async def first() -> tuple[str, ...]:
            names: list[str] = []
            for _ in range(4):
                names.append(await self.manager.spawn_background(task="审一遍"))
            with self.assertRaises(AgentRegistryError):
                await self.manager.spawn_background(task="第五个")
            await lead.runtime.wait_for_idle()
            return tuple(names)

        names = asyncio.run(first())

        self.assertEqual(names, tuple(f"lead/reviewer{s}" for s in ("", "-2", "-3", "-4")))
        self.assertEqual(notices(lead.runtime.messages), [])
        self.assertEqual(user_texts(lead.runtime.messages), [])
        self.assertEqual(self.registry.active_count, 0)
        rows = {row.name: row for row in self.manager.list_agents()}
        self.assertFalse(rows["lead/reviewer"].active)
        self.assertEqual(rows["lead/reviewer"].status, "completed")

        self.child_stream("reviewer-5", [FauxStep(text="完成")])

        async def second() -> str:
            name = await self.manager.spawn_background(task="再来一个")
            await lead.runtime.wait_for_idle()
            return name

        self.assertEqual(asyncio.run(second()), "lead/reviewer-5")
        self.assertEqual(notices(lead.runtime.messages), [])

    def test_background_spawn_ignores_management_mode(self) -> None:
        lead = self.install_lead()
        self.manager.management = True
        self.child_stream("reviewer", [FauxStep(text="完成")])

        async def scenario() -> tuple[str, tuple[AgentInfo, ...]]:
            name = await self.manager.spawn_background(task="审一遍")
            await lead.runtime.wait_for_idle()
            return name, self.manager.list_agents()

        name, rows = asyncio.run(scenario())
        self.assertEqual(name, "lead/reviewer")
        self.assertFalse(next(row for row in rows if row.name == name).active)
        self.assertEqual(notices(lead.runtime.messages), [])


if __name__ == "__main__":
    unittest.main()
