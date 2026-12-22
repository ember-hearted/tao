"""子代理注册表与子会话工厂自检.

覆盖: 名字校验与 lead 保留、兄弟唯一、深度上限、活跃上限、scoped context
透传、两子会话消息隔离、父日志的 subagent/descriptor 事件、冷重载恢复描述符、
fork 前缀复制与脱离。
"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from agent.agents import (
    AgentDescriptor,
    AgentHandle,
    AgentPreset,
    AgentRegistry,
    AgentRegistryError,
    AgentScope,
    SpawnMode,
    descriptor_event,
    descriptors_from_events,
)
from agent.entry import Event
from agent.permissions import Permissions
from agent.runtime import Runtime
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import JsonValue, Message, TextContent, UserMessage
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


def store_of(handle: AgentHandle) -> SessionStore:
    assert handle.session is not None
    return handle.session


def lead_handle(tmp: str, *, tools: Mapping[str, Tool] | None = None) -> AgentHandle:
    path = Path(tmp) / "lead.jsonl"
    store = SessionStore(path, cwd=tmp)
    runtime = Runtime(
        stream=FauxStream([]),
        provider="faux",
        model="faux-1",
        cwd=tmp,
        session=store,
        tools=tools,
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


class AgentTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp = self._tmp.name
        self.registry = AgentRegistry()
        self.lead = lead_handle(self.tmp)
        self.registry.register(self.lead)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def spawn(
        self,
        name: str = "scout",
        *,
        mode: SpawnMode = "spawn",
        stream: StreamFn | None = None,
        provider: str | None = None,
        model: str | None = None,
        preset: AgentPreset | None = None,
        tools: Mapping[str, Tool] | None = None,
        permissions: Permissions | None = None,
    ) -> AgentHandle:
        return self.registry.spawn(
            name=name,
            stream=stream if stream is not None else FauxStream([]),
            mode=mode,
            provider=provider,
            model=model,
            preset=preset,
            tools=tools,
            permissions=permissions,
        )


class AgentNameTest(AgentTestCase):
    def test_spawn_records_full_parent_child_name(self) -> None:
        child = self.spawn("scout-2")

        self.assertEqual(child.descriptor.name, "lead/scout-2")
        self.assertEqual(child.descriptor.parent, "lead")
        self.assertEqual(child.descriptor.provider, "faux")
        self.assertEqual(child.descriptor.model, "faux-1")
        self.assertEqual(child.descriptor.cwd, self.tmp)
        self.assertIsNone(child.descriptor.preset)
        self.assertIs(self.registry.get("lead/scout-2"), child)

    def test_invalid_child_names_are_rejected(self) -> None:
        for name in ("Scout", "1scout", "sc out", "scout_x", "scout/2", ""):
            with self.subTest(name=name), self.assertRaises(AgentRegistryError):
                self.spawn(name)

    def test_lead_name_is_reserved(self) -> None:
        with self.assertRaises(AgentRegistryError):
            self.spawn("lead")

    def test_root_must_be_lead_and_full_name_must_match_parent(self) -> None:
        fake_root = replace(self.lead.descriptor, name="other", parent=None)
        with self.assertRaises(AgentRegistryError):
            self.registry.register(AgentHandle(descriptor=fake_root, runtime=self.lead.runtime))

        mismatched = replace(self.lead.descriptor, name="other/scout", parent="lead")
        with self.assertRaises(AgentRegistryError):
            self.registry.register(AgentHandle(descriptor=mismatched, runtime=self.lead.runtime))

        unknown_parent = replace(self.lead.descriptor, name="ghost/scout", parent="ghost")
        with self.assertRaises(AgentRegistryError):
            self.registry.register(
                AgentHandle(descriptor=unknown_parent, runtime=self.lead.runtime)
            )

    def test_sibling_names_are_unique(self) -> None:
        self.spawn("scout")
        with self.assertRaises(AgentRegistryError):
            self.spawn("scout")
        with self.assertRaises(AgentRegistryError):
            self.registry.register(self.lead)

    def test_unknown_parent_is_rejected(self) -> None:
        with self.assertRaises(AgentRegistryError):
            self.registry.spawn(name="scout", parent="ghost", stream=FauxStream([]))


class AgentDepthAndLimitTest(AgentTestCase):
    def test_grandchild_exceeds_depth(self) -> None:
        self.spawn("scout")
        with self.assertRaises(AgentRegistryError):
            self.registry.spawn(
                name="deep",
                parent="lead/scout",
                stream=FauxStream([]),
            )

    def test_active_limit_and_end_release_slot(self) -> None:
        for name in ("a", "b", "c", "d"):
            self.spawn(name)
        self.assertEqual(self.registry.active_count, 4)
        with self.assertRaises(AgentRegistryError):
            self.spawn("e")

        ended = self.registry.end("lead/a")
        self.assertEqual(ended.status, "ended")
        self.assertEqual(self.registry.active_count, 3)
        self.spawn("e")
        self.assertEqual(self.registry.active_count, 4)

    def test_ended_handle_does_not_take_a_slot(self) -> None:
        for name in ("a", "b", "c", "d"):
            self.spawn(name)
        retired = AgentHandle(
            descriptor=replace(self.lead.descriptor, name="lead/retired", parent="lead"),
            runtime=self.lead.runtime,
            status="ended",
        )
        self.registry.register(retired)
        self.assertEqual(self.registry.active_count, 4)

    def test_end_guards_lead_and_unknown_name(self) -> None:
        with self.assertRaises(AgentRegistryError):
            self.registry.end("lead")
        with self.assertRaises(AgentRegistryError):
            self.registry.end("lead/missing")

    def test_get_and_list_keep_registration_order(self) -> None:
        first = self.spawn("first")
        second = self.spawn("second")
        self.assertIsNone(self.registry.get("lead/missing"))
        self.assertEqual(
            self.registry.list(),
            [self.lead, first, second],
        )

    def test_spawn_requires_parent_session(self) -> None:
        registry = AgentRegistry()
        sessionless = AgentHandle(
            descriptor=self.lead.descriptor, runtime=self.lead.runtime, session=None
        )
        registry.register(sessionless)
        with self.assertRaises(AgentRegistryError):
            registry.spawn(name="scout", stream=FauxStream([]))


class AgentSessionIsolationTest(AgentTestCase):
    def test_two_children_have_independent_messages(self) -> None:
        alpha = self.spawn("alpha", stream=FauxStream([FauxStep(text="答A")]))
        beta = self.spawn("beta", stream=FauxStream([FauxStep(text="答B")]))

        asyncio.run(collect(alpha.runtime.run("问A")))
        asyncio.run(collect(beta.runtime.run("问B")))

        self.assertEqual(user_texts(alpha.runtime.messages), ["问A"])
        self.assertEqual(user_texts(beta.runtime.messages), ["问B"])
        self.assertEqual(self.lead.runtime.messages, [])
        self.assertEqual(store_of(alpha).path.parent, store_of(self.lead).path.parent / "children")
        self.assertEqual(store_of(alpha).path.parent, store_of(beta).path.parent)
        self.assertNotEqual(store_of(alpha).path, store_of(beta).path)
        alpha_header = store_of(alpha).header
        beta_header = store_of(beta).header
        assert alpha_header is not None
        assert beta_header is not None
        self.assertNotEqual(alpha_header.id, beta_header.id)
        self.assertTrue(store_of(alpha).path.exists())
        self.assertTrue(store_of(beta).path.exists())

    def test_fork_copies_prefix_then_detaches(self) -> None:
        parent = store_of(self.lead)
        parent.append_message(UserMessage(content="一", timestamp=1))
        parent.append_message(UserMessage(content="二", timestamp=2))
        prefix = parent.messages()

        child = self.spawn("branch", mode="fork")
        child_store = store_of(child)
        self.assertEqual(child_store.path.parent, parent.path.parent / "children")
        self.assertEqual(child_store.messages(), prefix)
        self.assertEqual(child.runtime.messages, prefix)
        self.assertEqual(child_store.leaf, parent.leaf)
        self.assertFalse(any(event.type == "subagent/descriptor" for event in child_store.events()))

        parent.append_message(UserMessage(content="三", timestamp=3))
        self.assertEqual(child_store.messages(), prefix)
        child_store.append_message(UserMessage(content="子", timestamp=4))
        self.assertEqual(len(parent.entries()), 3)
        self.assertEqual(len(child_store.entries()), 3)
        self.assertNotEqual(child_store.leaf, parent.leaf)

    def test_fork_needs_a_leaf(self) -> None:
        with self.assertRaises(AgentRegistryError):
            self.spawn("empty", mode="fork")


class AgentParentLogTest(AgentTestCase):
    def test_spawn_writes_log_only_descriptor_event_to_parent(self) -> None:
        child = self.spawn("scout")
        parent = store_of(self.lead)
        events = [event for event in parent.events() if event.type == "subagent/descriptor"]

        self.assertEqual(len(events), 1)
        descriptor_event_data = events[0]
        self.assertEqual(descriptor_event_data.payload["name"], "lead/scout")
        self.assertEqual(descriptor_event_data.payload["parent"], "lead")
        self.assertEqual(descriptor_event_data.payload["mode"], "spawn")
        self.assertEqual(
            descriptor_event_data.payload["session_path"], child.descriptor.session_path
        )
        self.assertIsNone(parent.get_entry(descriptor_event_data.id))
        self.assertIsNone(parent.leaf)
        self.assertEqual(self.lead.runtime.messages, [])

        self.spawn("second")
        descriptor_seq = descriptor_event_data.seq
        assert descriptor_seq is not None
        self.assertEqual(
            [event.seq for event in parent.events() if event.type == "subagent/descriptor"],
            [descriptor_seq, descriptor_seq + 1],
        )

    def test_cold_reload_recovers_descriptors(self) -> None:
        first = self.spawn("first")
        second = self.spawn("second")

        reopened = SessionStore(store_of(self.lead).path, cwd=self.tmp)
        recovered = AgentRegistry().recover(reopened.events())

        self.assertEqual(recovered, [first.descriptor, second.descriptor])
        self.assertEqual(recovered[0].name, "lead/first")

    def test_descriptors_from_events_skip_other_types_and_empty(self) -> None:
        self.assertEqual(descriptors_from_events([]), [])
        other = Event(type="label", seq=1, at="", payload={}, id="other", parent_id=None)
        self.assertEqual(descriptors_from_events([other]), [])
        child = self.spawn("scout")
        self.assertEqual(
            descriptors_from_events(store_of(self.lead).events()),
            [child.descriptor],
        )

    def test_recover_rejects_duplicate_and_bad_payloads(self) -> None:
        child = self.spawn("scout")
        event = descriptor_event(child.descriptor, "spawn")
        with self.assertRaises(AgentRegistryError):
            AgentRegistry().recover([event, event])

        base = child.descriptor.to_payload()
        bad_name: dict[str, JsonValue] = {**base, "name": 3}
        with self.subTest(field="name"), self.assertRaises(AgentRegistryError):
            descriptors_from_events(
                [
                    Event(
                        type="subagent/descriptor",
                        seq=1,
                        at="",
                        payload=bad_name,
                        id="x",
                        parent_id=None,
                    )
                ]
            )

        bad_parent: dict[str, JsonValue] = {**base, "parent": 3}
        with self.subTest(field="parent"), self.assertRaises(AgentRegistryError):
            descriptors_from_events(
                [
                    Event(
                        type="subagent/descriptor",
                        seq=2,
                        at="",
                        payload=bad_parent,
                        id="y",
                        parent_id=None,
                    )
                ]
            )


class AgentScopeTest(AgentTestCase):
    def test_children_get_scoped_context_and_preset_defaults(self) -> None:
        registry = AgentRegistry()
        lead = lead_handle(self.tmp, tools={"lead_probe": ProbeTool("lead_probe")})
        registry.register(lead)
        permissions = Permissions(mode="allow")
        preset = AgentPreset(
            name="auditor",
            provider="faux-2",
            model="faux-2",
            tools={"probe": ProbeTool("probe")},
            permissions=permissions,
        )

        child = registry.spawn(
            name="auditor",
            stream=FauxStream([]),
            parent="lead",
            preset=preset,
        )

        self.assertEqual(child.descriptor.preset, "auditor")
        self.assertEqual(child.descriptor.provider, "faux-2")
        self.assertEqual(child.descriptor.model, "faux-2")
        self.assertEqual(child.descriptor.cwd, self.tmp)
        self.assertIn("- probe:", child.runtime.prompt_text)
        self.assertNotIn("- lead_probe:", child.runtime.prompt_text)
        self.assertIn("- lead_probe:", lead.runtime.prompt_text)
        self.assertIsNotNone(child.scope)
        assert child.scope is not None
        self.assertIs(child.scope.permissions, permissions)
        self.assertEqual(set(child.scope.tools or {}), {"probe"})
        self.assertEqual(store_of(child).cwd, self.tmp)

    def test_explicit_scope_overrides_preset(self) -> None:
        preset = AgentPreset(
            name="auditor",
            provider="faux-2",
            model="faux-2",
            tools={"probe": ProbeTool("probe")},
        )
        explicit_tools = {"explicit": ProbeTool("explicit")}
        permissions = Permissions(mode="allow")

        child = self.spawn(
            "plain",
            preset=preset,
            provider="faux-3",
            model="faux-3",
            tools=explicit_tools,
            permissions=permissions,
        )

        self.assertEqual(child.descriptor.preset, "auditor")
        self.assertEqual(child.descriptor.provider, "faux-3")
        self.assertEqual(child.descriptor.model, "faux-3")
        self.assertIn("- explicit:", child.runtime.prompt_text)
        self.assertNotIn("- probe:", child.runtime.prompt_text)
        assert child.scope is not None
        self.assertEqual(dict(child.scope.tools or {}), explicit_tools)
        self.assertIs(child.scope.permissions, permissions)


if __name__ == "__main__":
    unittest.main()
