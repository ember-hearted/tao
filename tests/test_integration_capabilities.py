"""第五轮集成: 扩展宿主与技能目录真的接进了 Agent.

一条用例串起三者: 扩展注册的工具可被循环调用, 扩展注册的 to_llm 钩子真的改了
请求, skill 工具按技能名返回正文, 提示的 skills 段列出可用技能.
"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory

from ai.event import AgentEvent, ToolExecutionEnd
from ai.message import TextContent, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import Tool, ToolResult
from runtime.extensions import load_extensions
from runtime.runtime import Runtime as Agent
from runtime.skills import SkillCatalog, load_skills

SKILL_MD = """---
name: deploy
description: 部署与回滚步骤
---

STEP-ONE 先备份, 再发布, 再验证.
"""

EXTENSION_PY = """
from ai.message import TextContent, UserMessage
from ai.tool import JsonSchemaObject, ToolResult


class ShoutTool:
    name = "shout"
    label = "Shout"
    description = "把文本变成大写"
    parameters = JsonSchemaObject(
        properties={"text": {"type": "string"}},
        required=("text",),
        additional_properties=False,
    )
    constrained_sampling = None
    read_only = True
    category = "read"
    execution_mode = "parallel"
    output_schema = None
    prompt_guidelines = None

    def prepare_arguments(self, args):
        return dict(args)

    async def execute(self, tool_call_id, params, context, on_update=None):
        return ToolResult(content=[TextContent(text=str(params.get("text", "")).upper())])


def activate(api):
    api.register_tool(ShoutTool())

    def mark(messages):
        return [*messages, UserMessage(content="EXT-MARK", timestamp=0)]

    api.on("to_llm", mark)
"""


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


class CapabilityIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        skill_dir = root / "skills" / "deploy"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        self.extensions = root / "extensions"
        self.extensions.mkdir()
        (self.extensions / "shout.py").write_text(EXTENSION_PY, encoding="utf-8")
        self.catalog: SkillCatalog = load_skills([root / "skills"])
        self.registry = load_extensions([self.extensions])
        self.root = root

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, stream: FauxStream, tools: dict[str, Tool] | None = None) -> Agent:
        return Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            tools=tools,
            extensions=self.registry,
            skills=self.catalog,
            cwd=str(self.root),
        )

    def test_extension_tools_and_hooks_reach_the_loop(self) -> None:
        stream = FauxStream(
            [
                FauxStep(
                    text="",
                    tool_calls=(
                        ToolCall(id="c1", name="shout", arguments={"text": "hi"}),
                        ToolCall(id="c2", name="skill", arguments={"name": "deploy"}),
                    ),
                    stop_reason="toolUse",
                ),
                FauxStep(text="done"),
            ]
        )
        agent = self.build(stream)
        events = asyncio.run(collect(agent.run("跑两步")))
        ends = {
            event.tool_call_id: event for event in events if isinstance(event, ToolExecutionEnd)
        }
        self.assertEqual(set(ends), {"c1", "c2"})
        self.assertEqual(result_text(ends["c1"].result), "HI")
        self.assertFalse(ends["c1"].result.is_error)
        deploy_text = result_text(ends["c2"].result)
        self.assertIn("STEP-ONE", deploy_text)
        request = stream.requests[0]
        marks = [
            message
            for message in request.messages
            if isinstance(message, UserMessage) and message.content == "EXT-MARK"
        ]
        self.assertEqual(len(marks), 1, "扩展的 to_llm 钩子应该改到真实请求")
        self.assertIn("deploy", agent.prompt_text)
        self.assertIn("部署与回滚步骤", agent.prompt_text)

    def test_runtime_accepts_extension_and_skill_directories(self) -> None:
        agent = Agent(
            stream=FauxStream([FauxStep(text="ok")]),
            provider="faux",
            model="faux-1",
            extensions=[self.extensions],
            skills=[self.root / "skills"],
            cwd=str(self.root),
        )
        self.assertIn("shout", agent._tools)
        self.assertIn("skill", agent._tools)

    def test_skill_tool_is_auto_mounted_and_duplicate_names_rejected(self) -> None:
        stream = FauxStream([FauxStep(text="ok")])
        agent = self.build(stream)
        self.assertEqual(len(agent._tools), 2, "扩展工具与 skill 工具都应挂上")

        from runtime.skills.tool import SkillTool

        with self.assertRaises(ValueError):
            Agent(
                stream=FauxStream([FauxStep(text="ok")]),
                provider="faux",
                model="faux-1",
                tools={"skill": SkillTool(self.catalog)},
                skills=self.catalog,
                cwd=str(self.root),
            )


class EmptyCatalogTest(unittest.TestCase):
    def test_empty_skills_still_mounts_tool(self) -> None:
        with TemporaryDirectory() as tmp:
            empty = Path(tmp) / "none"
            catalog = load_skills([empty])
            stream = FauxStream([FauxStep(text="ok")])
            agent = Agent(
                stream=stream,
                provider="faux",
                model="faux-1",
                skills=catalog,
                cwd=tmp,
            )
            self.assertIn("skill", agent._tools)
            self.assertNotIn("<skills>", agent.prompt_text)


if __name__ == "__main__":
    unittest.main()
