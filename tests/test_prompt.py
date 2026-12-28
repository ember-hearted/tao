"""A6 系统提示自检.

覆盖: 分段拼装与顺序、工具段、项目上下文向上查找与截断、
项目上下文提醒进 user 消息而不进系统提示、
运行中改规则立即对下一条请求生效、规则进会话、恢复后仍是新规则、
系统消息落盘与回放.
"""

from __future__ import annotations

import asyncio
import itertools
import unittest
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.prompt import (
    DEFAULT_DOCS,
    DEFAULT_PREAMBLE,
    PROJECT_CONTEXT_LIMIT,
    SECTION_ORDER,
    PromptState,
    build_default_sections,
    cwd_section,
    load_project_context,
    render_system_messages,
    rules_section,
    tools_section,
)
from agent.runtime import Runtime as Agent
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import Message, SystemMessage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import tool_declarations
from ai.tool import JsonSchemaObject, ToolDeclaration
from workspace.tools.read import ReadTool


def fixed_clock(start: int = 1_000) -> Callable[[], int]:
    counter = itertools.count(start)
    return lambda: next(counter)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def project_reminders(messages: Sequence[Message]) -> list[str]:
    """请求消息里项目上下文的 user 角色提醒正文."""
    return [
        message.content
        for message in messages
        if isinstance(message, UserMessage)
        and isinstance(message.content, str)
        and message.content.startswith('<system-reminder kind="project-context"')
    ]


def read_tool() -> ToolDeclaration:
    return ToolDeclaration(
        name="read",
        description="读文件",
        parameters=JsonSchemaObject(properties={"path": {"type": "string"}}),
    )


class StubTool:
    """只带渲染提示所需字段的工具替身: 名字、描述、可选摘要与多行指引."""

    def __init__(
        self,
        name: str,
        description: str,
        *,
        snippet: str | None = None,
        guidelines: str | None = None,
    ) -> None:
        self.name = name
        self.description = description
        if snippet is not None:
            self.prompt_snippet = snippet
        self.prompt_guidelines = guidelines


class PromptBuildTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_sections_order_and_render(self) -> None:
        sections = build_default_sections(
            cwd=str(self.root),
            tools=tool_declarations({"read": ReadTool()}),
            system="你是测试助手",
        )
        self.assertEqual(list(sections), list(SECTION_ORDER))
        self.assertEqual(sections["preamble"], "你是测试助手")
        self.assertEqual(sections["project_context"], "")
        self.assertIn("- read:", sections["tools"])
        rendered = PromptState(sections=sections).render()
        self.assertTrue(rendered.startswith("你是测试助手"))
        self.assertIn("<cwd>", rendered)
        self.assertNotIn("<project_context>", rendered)

    def test_default_preamble_speaks_for_a_generic_agent(self) -> None:
        sections = build_default_sections(cwd=str(self.root), tools=())
        self.assertEqual(sections["preamble"], DEFAULT_PREAMBLE)
        self.assertIn("tao runtime", sections["preamble"])
        self.assertNotIn("本地仓库", sections["preamble"])

    def test_default_docs_are_only_for_the_tao_repo(self) -> None:
        outside = build_default_sections(cwd=str(self.root), tools=())
        self.assertEqual(outside["docs"], "")
        repo = Path(__file__).resolve().parents[1]
        inside = build_default_sections(cwd=str(repo), tools=())
        self.assertEqual(inside["docs"], DEFAULT_DOCS)
        for path in ("docs/README.md", "docs/internals/"):
            self.assertIn(path, inside["docs"])
        self.assertIn("repository root", inside["docs"])
        subdir = build_default_sections(cwd=str(repo / "src" / "app"), tools=())
        self.assertEqual(subdir["docs"], DEFAULT_DOCS)

    def test_default_docs_ignore_a_foreign_docs_directory(self) -> None:
        (self.root / "docs").mkdir()
        (self.root / "docs" / "README.md").write_text("# 别的项目\n", encoding="utf-8")
        sections = build_default_sections(cwd=str(self.root), tools=())
        self.assertEqual(sections["docs"], "")

    def test_tools_section_uses_snippet_then_description_and_notes_more_tools(self) -> None:
        tools = [
            StubTool("read", "长描述不该出现", snippet="读文件内容"),
            StubTool("write", "写新文件"),
        ]
        lines = tools_section(tools).splitlines()
        self.assertEqual(lines[0], "<tools>")
        self.assertEqual(lines[1], "- read: 读文件内容")
        self.assertEqual(lines[2], "- write: 写新文件")
        self.assertEqual(lines[-1], "</tools>")
        self.assertEqual(lines[-3], "")
        self.assertIn("Other tools may also appear as the session continues.", lines[-2])

    def test_rules_section_follows_pi_order_and_dedupes(self) -> None:
        tools = [
            StubTool(
                "bash",
                "执行命令",
                guidelines="一次只跑一条命令\nBe concise in your responses",
            ),
            StubTool("custom", "自定义工具", guidelines="回答保持简洁\n自定义指引\n"),
        ]
        lines = rules_section(tools, extra=("额外规则", "额外规则", "   ")).splitlines()
        self.assertEqual(lines[0], "<rules>")
        self.assertEqual(lines[-1], "</rules>")
        self.assertEqual(
            lines[1:-1],
            [
                "- Use bash for file operations such as ls, rg, and find",
                "- 一次只跑一条命令",
                "- Be concise in your responses",
                "- 回答保持简洁",
                "- 自定义指引",
                "- 额外规则",
                "- Keep answers concise",
                "- State paths clearly when handling files",
                "- Before acting on a user request, restate the user's goal and the problem it "
                "solves in your own words, then proceed",
            ],
        )

    def test_rules_section_skips_bash_rule_when_a_file_tool_exists(self) -> None:
        tools = [StubTool("bash", "执行命令"), StubTool("grep", "搜索内容")]
        section = rules_section(tools)
        self.assertTrue(section.startswith("<rules>\n"))
        self.assertTrue(section.endswith("\n</rules>"))
        lines = section.splitlines()
        self.assertNotIn("- Use bash for file operations such as ls, rg, and find", lines)
        self.assertIn("- Keep answers concise", lines)
        self.assertIn("- State paths clearly when handling files", lines)

    def test_rules_section_without_tools_is_the_fixed_rules(self) -> None:
        self.assertEqual(
            rules_section(()),
            "<rules>\n- Keep answers concise\n- State paths clearly when handling files\n"
            "- Before acting on a user request, restate the user's goal and the problem it "
            "solves in your own words, then proceed\n</rules>",
        )

    def test_fixed_rules_restate_the_request_before_acting(self) -> None:
        rules = rules_section(()).splitlines()
        restate = [rule for rule in rules if "restate" in rule and "own words" in rule]
        self.assertEqual(len(restate), 1)
        self.assertIn("Before acting", restate[0])

    def test_build_default_sections_reads_guidelines_into_rules(self) -> None:
        sections = build_default_sections(
            cwd=str(self.root),
            tools=[StubTool("read", "读文件", snippet="读文件内容", guidelines="改文件前先读")],
        )
        self.assertEqual(sections["tools"].splitlines()[1], "- read: 读文件内容")
        self.assertIn("- 改文件前先读", sections["rules"])

    def test_cwd_section_uses_tag_and_forward_slashes(self) -> None:
        self.assertEqual(cwd_section(r"C:\repo\sub"), "<cwd>C:/repo/sub</cwd>")

    def test_project_context_from_parent_directory(self) -> None:
        (self.root / "AGENTS.md").write_text("仓库规则: 先读再改", encoding="utf-8")
        nested = self.root / "sub" / "deep"
        nested.mkdir(parents=True)
        context = load_project_context(str(nested))
        self.assertIn("<project_context>", context)
        self.assertIn("先读再改", context)

    def test_project_context_merges_global_and_ancestors(self) -> None:
        global_file = self.root / "global_AGENTS.md"
        global_file.write_text("全局规则", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("项目规则", encoding="utf-8")
        nested = self.root / "sub" / "deep"
        nested.mkdir(parents=True)
        context = load_project_context(str(nested), global_path=global_file)
        self.assertIn("全局规则", context)
        self.assertIn("项目规则", context)
        self.assertLess(context.index("全局规则"), context.index("项目规则"))

    def test_missing_project_context_is_empty(self) -> None:
        absent = self.root / "absent.md"
        self.assertEqual(
            load_project_context(str(self.root), global_path=absent),
            "",
        )

    def test_project_context_truncated(self) -> None:
        (self.root / "AGENTS.md").write_text("x" * (PROJECT_CONTEXT_LIMIT + 100), encoding="utf-8")
        context = load_project_context(str(self.root))
        self.assertIn("truncated", context)
        self.assertLess(len(context), PROJECT_CONTEXT_LIMIT + 300)

    def test_set_section_removes(self) -> None:
        state = PromptState(sections={"preamble": "a", "rules": "b"})
        state.set_section("rules", None)
        self.assertEqual(state.snapshot(), {"preamble": "a"})


class HotSwapTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, stream: FauxStream, session: SessionStore | None = None) -> Agent:
        return Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="你是测试助手",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            session=session,
        )

    def test_rule_change_applies_to_next_request(self) -> None:
        (self.root / "AGENTS.md").write_text("项目规则: 用中文", encoding="utf-8")
        stream = FauxStream([FauxStep(text="第一次"), FauxStep(text="第二次")])
        agent = self.build(stream)
        asyncio.run(collect(agent.run("第一问")))
        first = stream.requests[0].messages[0]
        self.assertIsInstance(first, SystemMessage)
        head = cast(SystemMessage, first)
        self.assertIn("preamble", head.sections or {})
        self.assertNotIn("<project_context>", agent.prompt_text)
        reminders = project_reminders(stream.requests[0].messages)
        self.assertEqual(len(reminders), 1)
        self.assertIn("用中文", reminders[0])
        texts = [
            cast(str, message.content)
            for message in stream.requests[0].messages
            if isinstance(message, UserMessage)
        ]
        self.assertLess(texts.index(reminders[0]), texts.index("第一问"))

        agent.update_prompt({"rules": "新规则: 只说一个字"})
        asyncio.run(collect(agent.run("第二问")))
        second = [
            message for message in stream.requests[1].messages if isinstance(message, SystemMessage)
        ]
        # 投影把系统消息折成一个头部; 改动仍然按顺序叠在段上.
        self.assertEqual(len(second), 1)
        self.assertEqual((second[0].sections or {}).get("rules"), "新规则: 只说一个字")
        # 内容没变, 第二个请求不重复注入项目上下文.
        self.assertEqual(len(project_reminders(stream.requests[1].messages)), 1)

    def test_prompt_is_persisted_and_restored(self) -> None:
        path = self.root / "s.jsonl"
        store = SessionStore(path, cwd=str(self.root))
        stream = FauxStream([FauxStep(text="第一句"), FauxStep(text="第二句")])
        agent = self.build(stream, store)
        asyncio.run(collect(agent.run("第一问")))
        agent.update_prompt({"rules": "恢复后仍生效的规则"})
        asyncio.run(collect(agent.run("第二问")))

        resumed = self.build(
            FauxStream([FauxStep(text="第三句")]),
            SessionStore(path, cwd=str(self.root)),
        )
        self.assertIn("恢复后仍生效的规则", resumed.prompt_text)
        self.assertIsInstance(resumed.messages[0], SystemMessage)

    def test_resume_refreshes_tools_section(self) -> None:
        path = self.root / "t.jsonl"
        first = SessionStore(path, cwd=str(self.root))
        asyncio.run(collect(self.build(FauxStream([FauxStep(text="你好")]), first).run("第一问")))

        resumed = Agent(
            stream=FauxStream([FauxStep(text="你好")]),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            tools={"read": ReadTool()},
            session=SessionStore(path, cwd=str(self.root)),
        )
        self.assertIn("- read:", resumed.prompt_text)

    def test_update_without_session_only_affects_memory(self) -> None:
        agent = self.build(FauxStream([FauxStep(text="你好")]))
        agent.update_prompt({"preamble": "新的身份"})
        self.assertTrue(agent.prompt_text.startswith("新的身份"))

    def test_force_then_patch_keeps_single_prompt_source(self) -> None:
        stream = FauxStream([FauxStep(text="第一次")])
        agent = self.build(stream)
        agent.force_system_prompt("强制正文")
        agent.update_prompt({"rules": "新规则: 只讲一个字"})
        self.assertIn("强制正文", agent.prompt_text)
        self.assertIn("新规则: 只讲一个字", agent.prompt_text)

        asyncio.run(collect(agent.run("第一问")))
        request_messages = stream.requests[0].messages
        system_messages = [
            message for message in request_messages if isinstance(message, SystemMessage)
        ]
        self.assertEqual(agent.prompt_text, render_system_messages(system_messages))


class PromptEntryTest(unittest.TestCase):
    def test_system_message_is_stored_and_replayed(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.jsonl"
            store = SessionStore(path, cwd=".")
            store.append_message(
                SystemMessage(
                    content="",
                    timestamp=1,
                    sections={"preamble": "第一版", "rules": "规则一"},
                )
            )
            store.append_message(
                SystemMessage(
                    content="",
                    timestamp=2,
                    sections={"preamble": "第二版"},
                    tools_added=[read_tool()],
                )
            )

            reopened = SessionStore(path, cwd=".")
            messages = reopened.messages()
            head = messages[0]
            self.assertIsInstance(head, SystemMessage)
            assert isinstance(head, SystemMessage)
            self.assertEqual(head.sections, {"preamble": "第二版", "rules": "规则一"})
            self.assertEqual([tool.name for tool in head.tools_added or []], ["read"])


if __name__ == "__main__":
    unittest.main()
