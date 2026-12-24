"""工具顺序: 显式列表优先, 剩余按名字, 未知名忽略; 段与声明同一顺序.

覆盖: tool_order 的排序规则、未知名、tools 段与请求声明顺序一致、
prompt_guidelines 只随可见工具出现、update_tools 沿用同一顺序.
"""

from __future__ import annotations

import asyncio
import itertools
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.entry import MessageEntry
from agent.permissions import Permissions
from agent.runtime import Runtime
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import Message, SystemMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import Tool
from app.profiles.default import build_profile
from workspace.tools.bash import BashTool
from workspace.tools.edit import EditTool
from workspace.tools.read import ReadTool
from workspace.tools.write import WriteTool


def fixed_clock(start: int = 1_000) -> Callable[[], int]:
    counter = itertools.count(start)
    return lambda: next(counter)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def all_tools() -> dict[str, Tool]:
    """四个真实工具, 插入顺序故意不是字母序."""
    return {
        "write": WriteTool(),
        "read": ReadTool(),
        "bash": BashTool(),
        "edit": EditTool(),
    }


def tool_names(messages: list[Message]) -> list[str]:
    """首个系统消息声明的工具名, 即请求里的顺序."""
    head = messages[0]
    assert isinstance(head, SystemMessage)
    return [declaration.name for declaration in head.tools_added or []]


def tools_section(messages: list[Message]) -> str:
    head = messages[0]
    assert isinstance(head, SystemMessage)
    return cast(str, (head.sections or {}).get("tools", ""))


def rules_section(messages: list[Message]) -> str:
    head = messages[0]
    assert isinstance(head, SystemMessage)
    return cast(str, (head.sections or {}).get("rules", ""))


def assert_section_order(test: unittest.TestCase, section: str, names: list[str]) -> None:
    positions = [section.index(f"- {name}:") for name in names]
    test.assertEqual(positions, sorted(positions))


class ToolOrderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(
        self,
        stream: FauxStream,
        tools: dict[str, Tool],
        tool_order: tuple[str, ...] = (),
        session: SessionStore | None = None,
    ) -> Runtime:
        return Runtime(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd=self.root,
            now_ms=fixed_clock(),
            tools=tools,
            permissions=Permissions(mode="ask"),
            tool_order=tool_order,
            session=session,
        )

    def test_default_request_prioritizes_dedicated_tools_and_batches_reads(self) -> None:
        stream = FauxStream([FauxStep(text="答")])
        agent = Runtime(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd=self.root,
            tools={t.name: t for t in build_profile().tools},
            permissions=Permissions(mode="ask"),
        )
        asyncio.run(collect(agent.run("看看项目")))

        request = stream.requests[0]
        expected = ["read", "find", "grep", "ls"]
        self.assertEqual([tool.name for tool in request.tools[:4]], expected)
        self.assertTrue(all("Prefer" in tool.description for tool in request.tools[:4]))
        section = tools_section(request.messages)
        assert_section_order(self, section, [*expected, "bash"])
        self.assertIn("in parallel", section)
        self.assertIn("./temp/", section)
        self.assertNotIn("执行 bash 命令 (ls、grep、find 等)", section)

    def test_read_only_keeps_only_read_declarations_after_tool_update(self) -> None:
        stream = FauxStream([FauxStep(text="答")])
        agent = Runtime(stream=stream, provider="faux", model="faux-1", cwd=self.root)
        agent.update_tools(all_tools())
        asyncio.run(collect(agent.run("看看项目")))
        request = stream.requests[0]
        self.assertEqual([tool.name for tool in request.tools], ["read"])
        self.assertNotIn("- bash:", tools_section(request.messages))

    def test_explicit_order_then_remaining_by_name(self) -> None:
        stream = FauxStream([FauxStep(text="答")])
        agent = self.build(stream, all_tools(), ("edit", "missing", "read"))
        asyncio.run(collect(agent.run("问")))

        expected = ["edit", "read", "bash", "write"]
        self.assertEqual(tool_names(stream.requests[0].messages), expected)
        self.assertEqual([tool.name for tool in stream.requests[0].tools], expected)
        assert_section_order(self, tools_section(stream.requests[0].messages), expected)

    def test_unknown_names_are_ignored(self) -> None:
        stream = FauxStream([FauxStep(text="答")])
        agent = self.build(stream, all_tools(), ("nope",))
        asyncio.run(collect(agent.run("问")))

        self.assertEqual(
            [tool.name for tool in stream.requests[0].tools],
            ["bash", "edit", "read", "write"],
        )

    def test_guidelines_only_follow_visible_tools(self) -> None:
        stream = FauxStream([FauxStep(text="答")])
        agent = self.build(stream, {"read": ReadTool()}, ("read", "bash"))
        asyncio.run(collect(agent.run("问")))

        messages = stream.requests[0].messages
        # 摘要进 tools 段, 多行指引进 rules 段; 两者都只来自可见工具.
        self.assertIn("- read: Read file contents", tools_section(messages))
        rules = rules_section(messages)
        self.assertIn("Use read to inspect files instead of cat or sed.", rules)
        self.assertNotIn("一次只跑一条命令", rules)
        self.assertNotIn("write 只用于新文件", rules)

    def test_update_tools_uses_the_same_order(self) -> None:
        path = Path(self.root) / "s.jsonl"
        store = SessionStore(path, cwd=self.root)
        stream = FauxStream([FauxStep(text="一"), FauxStep(text="二")])
        agent = self.build(stream, {"read": ReadTool()}, ("bash", "read"), store)
        asyncio.run(collect(agent.run("第一问")))

        agent.update_tools(all_tools())
        asyncio.run(collect(agent.run("第二问")))

        self.assertEqual(
            [tool.name for tool in stream.requests[1].tools],
            ["bash", "read", "edit", "write"],
        )
        deltas = [
            entry.message
            for entry in SessionStore(path, cwd=self.root).entries()
            if isinstance(entry, MessageEntry)
            and isinstance(entry.message, SystemMessage)
            and entry.message.tools_added
        ]
        last = deltas[-1]
        self.assertEqual(
            [declaration.name for declaration in last.tools_added or []],
            ["bash", "edit", "write"],
        )


if __name__ == "__main__":
    unittest.main()
