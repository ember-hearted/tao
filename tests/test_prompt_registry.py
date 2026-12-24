"""A6 提示段注册表与 complete 自检.

覆盖:
1. 默认稀疏 order 与 SECTION_ORDER 一致.
2. SectionRegistry 按 order + 名字排序, 同名覆盖, 最多一个 complete.
3. PromptState 的未知段排在已知段之后按名字.
4. render_system_messages 遇 complete 先清空正文与段.
5. 扩展 API register_section: draft 收集、同名报错、提交后进 Runtime 提示.
6. 扩展 complete 段整份替换默认提示, 恢复会话时仍以它为准.
7. force_system_prompt 之后 prompt_text 只剩新正文, 落盘重开也一样.
8. openai 适配器遇到 complete 只发新提示.
"""

from __future__ import annotations

import asyncio
import itertools
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.extensions import (
    ExtensionDraft,
    ExtensionRegistry,
    RegisteredSection,
)
from agent.prompt import (
    DEFAULT_SECTION_ORDERS,
    SECTION_ORDER,
    PromptSection,
    PromptState,
    SectionRegistry,
    default_section_registry,
    render_system_messages,
)
from agent.runtime import Runtime as Agent
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import Message, SystemMessage
from ai.providers.config import ModelInfo
from ai.providers.faux import FauxStep, FauxStream
from ai.providers.openai import _payload
from ai.stream import StreamRequest
from workspace.tools.read import ReadTool


def fixed_clock(start: int = 1_000) -> Callable[[], int]:
    counter = itertools.count(start)
    return lambda: next(counter)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def registry_with(*sections: RegisteredSection) -> ExtensionRegistry:
    """把给定段登记进一份已提交的扩展注册表."""
    draft = ExtensionDraft()
    for section in sections:
        draft.register_section(section)
    registry = ExtensionRegistry()
    registry.commit(draft)
    return registry


class SectionRegistryTest(unittest.TestCase):
    def test_default_orders_are_sparse_and_match_section_order(self) -> None:
        self.assertEqual(
            SECTION_ORDER,
            (
                "preamble",
                "tools",
                "rules",
                "docs",
                "addendum",
                "project_context",
                "skills",
                "cwd",
                "output_language",
            ),
        )
        self.assertEqual(DEFAULT_SECTION_ORDERS["preamble"], -1000)
        values = [DEFAULT_SECTION_ORDERS[name] for name in SECTION_ORDER]
        self.assertEqual(values, [-1000, 1000, 1100, 1200, 1300, 1400, 1500, 1600, 1700])
        self.assertEqual(
            [section.name for section in default_section_registry().ordered()],
            list(SECTION_ORDER),
        )

    def test_orders_by_order_then_name(self) -> None:
        registry = SectionRegistry(
            [
                PromptSection(name="zeta", order=10, text="Z"),
                PromptSection(name="alpha", order=10, text="A"),
                PromptSection(name="middle", order=5, text="M"),
            ]
        )
        self.assertEqual(
            [section.name for section in registry.ordered()], ["middle", "alpha", "zeta"]
        )
        self.assertEqual(registry.render(), "M\n\nA\n\nZ")
        self.assertEqual(registry.orders(), {"zeta": 10, "alpha": 10, "middle": 5})

    def test_same_name_later_registration_wins(self) -> None:
        registry = SectionRegistry()
        registry.register(PromptSection(name="rules", order=1100, text="旧规则"))
        registry.replace(PromptSection(name="rules", order=1100, text="新规则"))
        self.assertEqual(registry.render(), "新规则")
        self.assertEqual(len(registry.sections()), 1)
        self.assertEqual(registry.sections()["rules"].text, "新规则")

    def test_at_most_one_complete_section(self) -> None:
        registry = SectionRegistry()
        registry.register(PromptSection(name="whole", order=0, text="独占", complete=True))
        with self.assertRaises(ValueError):
            registry.register(PromptSection(name="other", order=1, text="另一个", complete=True))
        # 同名覆盖 complete 段不算第二个 complete.
        registry.register(PromptSection(name="whole", order=0, text="新独占", complete=True))
        self.assertEqual(registry.render(), "新独占")
        self.assertEqual(registry.sections()["whole"].complete, True)

    def test_complete_section_renders_alone(self) -> None:
        registry = SectionRegistry(
            [
                PromptSection(name="preamble", order=-1000, text="旧身份"),
                PromptSection(name="whole", order=0, text="整份提示", complete=True),
            ]
        )
        self.assertEqual(registry.render(), "整份提示")
        self.assertIsNotNone(registry.complete())

    def test_prompt_state_unknown_sections_sort_after_known_by_name(self) -> None:
        state = PromptState(sections={"zeta": "Z", "rules": "R", "preamble": "P", "alpha": "A"})
        self.assertEqual(state.render(), "P\n\nR\n\nA\n\nZ")

    def test_prompt_state_uses_supplied_orders(self) -> None:
        state = PromptState(
            sections={"preamble": "P", "extension": "E"},
            orders={"preamble": 0, "extension": -1},
        )
        self.assertEqual(state.render(), "E\n\nP")

    def test_render_system_messages_complete_resets_body_and_sections(self) -> None:
        messages = [
            SystemMessage(
                content="旧正文",
                timestamp=1,
                sections={"rules": "旧规则", "docs": "旧文档"},
            ),
            SystemMessage(
                content="新正文",
                timestamp=2,
                sections={"rules": "新规则"},
                complete=True,
            ),
            SystemMessage(content="补充", timestamp=3, sections={"docs": "新文档"}),
        ]
        self.assertEqual(
            render_system_messages(messages),
            "新正文\n\n补充\n\n新规则\n\n新文档",
        )
        self.assertNotIn("旧正文", render_system_messages(messages))
        self.assertNotIn("旧文档", render_system_messages(messages))


class ExtensionSectionTest(unittest.TestCase):
    def test_draft_collects_sections_and_rejects_duplicates(self) -> None:
        draft = ExtensionDraft()
        section = RegisteredSection(name="plugin", order=900, text="插件段")
        draft.register_section(section)
        self.assertEqual(draft._sections, {"plugin": section})
        with self.assertRaises(ValueError):
            draft.register_section(RegisteredSection(name="plugin", order=950, text="重复"))

        other = ExtensionDraft()
        other.register_section(RegisteredSection(name="one", order=1, text="一", complete=True))
        with self.assertRaises(ValueError):
            other.register_section(RegisteredSection(name="two", order=2, text="二", complete=True))

    def test_commit_exposes_sections_and_rejects_second_complete(self) -> None:
        registry = registry_with(RegisteredSection(name="plugin", order=900, text="插件段"))
        self.assertEqual(sorted(registry.sections()), ["plugin"])

        second = ExtensionDraft()
        second.register_section(
            RegisteredSection(name="whole", order=0, text="独占", complete=True)
        )
        registry.commit(second)
        third = ExtensionDraft()
        third.register_section(
            RegisteredSection(name="other", order=1, text="另一个", complete=True)
        )
        with self.assertRaises(ValueError):
            registry.commit(third)
        self.assertEqual(sorted(registry.sections()), ["plugin", "whole"])

    def test_extension_section_enters_prompt_in_registered_order(self) -> None:
        with TemporaryDirectory() as tmp:
            registry = registry_with(RegisteredSection(name="plugin", order=900, text="扩展正文"))
            agent = Agent(
                stream=FauxStream([]),
                provider="faux",
                model="faux-1",
                system="基础身份",
                cwd=tmp,
                now_ms=fixed_clock(),
                extensions=registry,
            )
            prompt = agent.prompt_text
            self.assertIn("扩展正文", prompt)
            fixed_rule = "- Keep answers concise"
            self.assertIn(fixed_rule, prompt)
            self.assertLess(prompt.index("基础身份"), prompt.index("扩展正文"))
            self.assertLess(prompt.index("扩展正文"), prompt.index(fixed_rule))

    def test_extension_complete_section_replaces_default_prompt(self) -> None:
        with TemporaryDirectory() as tmp:
            registry = registry_with(
                RegisteredSection(name="whole", order=0, text="整份提示", complete=True)
            )
            agent = Agent(
                stream=FauxStream([FauxStep(text="好")]),
                provider="faux",
                model="faux-1",
                system="旧身份",
                tools={"read": ReadTool()},
                cwd=tmp,
                now_ms=fixed_clock(),
                extensions=registry,
            )
            self.assertEqual(agent.prompt_text, "整份提示")
            asyncio.run(collect(agent.run("问一句")))
            self.assertEqual(agent.prompt_text, "整份提示")

    def test_extension_complete_survives_session_reopen(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            first = Agent(
                stream=FauxStream([FauxStep(text="一")]),
                provider="faux",
                model="faux-1",
                system="旧身份",
                cwd=tmp,
                now_ms=fixed_clock(),
                session=SessionStore(path, cwd=tmp),
            )
            asyncio.run(collect(first.run("第一问")))

            registry = registry_with(
                RegisteredSection(name="whole", order=0, text="整份提示", complete=True)
            )
            resumed = Agent(
                stream=FauxStream([]),
                provider="faux",
                model="faux-1",
                cwd=tmp,
                now_ms=fixed_clock(),
                extensions=registry,
                session=SessionStore(path, cwd=tmp),
            )
            self.assertEqual(resumed.prompt_text, "整份提示")

            reopened = Agent(
                stream=FauxStream([]),
                provider="faux",
                model="faux-1",
                cwd=tmp,
                now_ms=fixed_clock(),
                extensions=registry,
                session=SessionStore(path, cwd=tmp),
            )
            self.assertEqual(reopened.prompt_text, "整份提示")


class ForceCompleteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def build(
        self,
        stream: FauxStream | None = None,
        session: SessionStore | None = None,
    ) -> Agent:
        return Agent(
            stream=stream or FauxStream([]),
            provider="faux",
            model="faux-1",
            system="旧身份",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            session=session,
        )

    def test_force_replaces_previous_prompt_text(self) -> None:
        agent = self.build()
        self.assertIn("旧身份", agent.prompt_text)
        agent.force_system_prompt("新提示")
        self.assertEqual(agent.prompt_text, "新提示")

    def test_force_suppresses_synthesized_tools_section(self) -> None:
        agent = Agent(
            stream=FauxStream([]),
            provider="faux",
            model="faux-1",
            system="旧身份",
            tools={"read": ReadTool()},
            cwd=str(self.root),
            now_ms=fixed_clock(),
        )
        self.assertIn("- read:", agent.prompt_text)
        agent.force_system_prompt("新提示")
        self.assertEqual(agent.prompt_text, "新提示")

    def test_force_before_first_run_drops_pending_default_prompt(self) -> None:
        path = self.root / "force.jsonl"
        agent = self.build(
            FauxStream([FauxStep(text="好")]),
            SessionStore(path, cwd=str(self.root)),
        )
        agent.force_system_prompt("新提示")
        asyncio.run(collect(agent.run("问一句")))

        self.assertEqual(agent.prompt_text, "新提示")
        resumed = self.build(session=SessionStore(path, cwd=str(self.root)))
        self.assertEqual(resumed.prompt_text, "新提示")

    def test_forced_prompt_survives_reopen(self) -> None:
        path = self.root / "reopen.jsonl"
        agent = self.build(
            FauxStream([FauxStep(text="一"), FauxStep(text="二")]),
            SessionStore(path, cwd=str(self.root)),
        )
        asyncio.run(collect(agent.run("第一问")))
        self.assertIn("旧身份", agent.prompt_text)
        agent.force_system_prompt("新提示")
        asyncio.run(collect(agent.run("第二问")))
        self.assertEqual(agent.prompt_text, "新提示")

        resumed = self.build(session=SessionStore(path, cwd=str(self.root)))
        self.assertEqual(resumed.prompt_text, "新提示")


class OpenAIPayloadTest(unittest.TestCase):
    def test_complete_message_is_the_only_system_text(self) -> None:
        messages: list[Message] = [
            SystemMessage(content="旧正文", timestamp=1, sections={"rules": "旧规则"}),
            SystemMessage(content="新正文", timestamp=2, sections={"rules": "新规则"}),
            SystemMessage(content="整份提示", timestamp=3, complete=True),
        ]
        payload = _payload(
            StreamRequest(messages=messages, tools=[]),
            ModelInfo(id="test-1", context_window=1_000, max_output=100),
        )
        encoded = cast(list[dict[str, object]], payload["messages"])
        self.assertEqual(encoded, [{"role": "system", "content": "整份提示"}])


if __name__ == "__main__":
    unittest.main()
