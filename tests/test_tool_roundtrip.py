"""工具调用与结果回灌的编码闭环. 用假模型与假出口, 不碰网络.

证明四件事: 助手内容块里的工具调用编码进 tool_calls, 工具结果以 role=tool 回到
请求体, 假模型看到的请求仍是 messages+tools 的新形状, 以及经过 Agent 跑完一轮
工具批后第二轮请求历史里调用块与工具结果都在.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.runtime import Runtime as Agent
from ai.event import AgentEvent, MessageEnd, ToolExecutionEnd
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
from ai.stream import StreamDone
from tests.test_provider import (
    as_dict,
    as_list,
    as_text,
    declaration,
    fake_server,
    request_for,
    stream_for,
)
from workspace.tools.read import ReadTool
from workspace.tools.registry import ToolRegistry


def fixed_clock(start: int = 1_000) -> Callable[[], int]:
    counter = itertools.count(start)
    return lambda: next(counter)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


class ToolRoundtripTest(unittest.TestCase):
    def test_agent_roundtrip_encodes_tool_history(self) -> None:
        first_call = ToolCall(id="call_1", name="read", arguments={"path": "a.txt"})
        stream = FauxStream(
            [
                FauxStep(text="我读一下", tool_calls=(first_call,), stop_reason="toolUse"),
                FauxStep(text="第一行是 alpha"),
            ]
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
            registry = ToolRegistry()
            registry.add(ReadTool())
            agent = Agent(
                stream=stream,
                provider="faux",
                model="faux-1",
                tools=registry.tools(),
                cwd=str(root),
                now_ms=fixed_clock(),
            )
            events = asyncio.run(collect(agent.run("读 a.txt 并告诉我第一行")))

        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(ends), 1)
        self.assertFalse(ends[0].result.is_error)
        result_text = "\n".join(
            block.text for block in ends[0].result.content if isinstance(block, TextContent)
        )
        self.assertIn("alpha", result_text)
        self.assertEqual(len([event for event in events if isinstance(event, MessageEnd)]), 3)

        self.assertEqual(len(stream.requests), 2)
        second = stream.requests[1]
        assistant = next(
            message for message in second.messages if isinstance(message, AssistantMessage)
        )
        calls = [block for block in assistant.content if isinstance(block, ToolCall)]
        self.assertEqual(calls, [first_call])
        last = second.messages[-1]
        assert isinstance(last, ToolResultMessage)
        self.assertEqual(last.tool_call_id, "call_1")
        result_blocks = "\n".join(
            block.text for block in last.content if isinstance(block, TextContent)
        )
        self.assertIn("alpha", result_blocks)

        with fake_server(chunks=[]) as server:
            list(stream_for(server)(second))
            body = server.bodies[0]
        raw_messages = as_list(body["messages"])
        roles = [as_dict(item)["role"] for item in raw_messages]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])
        assistant_wire = as_dict(raw_messages[2])
        wire_calls = as_list(assistant_wire["tool_calls"])
        function = as_dict(as_dict(wire_calls[0])["function"])
        self.assertEqual(function["name"], "read")
        self.assertEqual(json.loads(as_text(function["arguments"])), {"path": "a.txt"})
        tool_wire = as_dict(raw_messages[3])
        self.assertEqual(tool_wire["tool_call_id"], "call_1")
        self.assertIn("alpha", as_text(tool_wire["content"]))

    def test_faux_roundtrip_keeps_new_message_shape(self) -> None:
        first_call = ToolCall(id="call_1", name="read", arguments={"path": "a.txt"})
        stream = FauxStream(
            [
                FauxStep(text="我读一下", tool_calls=(first_call,), stop_reason="toolUse"),
                FauxStep(text="第一行是 alpha"),
            ]
        )
        tools = [declaration("read")]
        first = list(
            stream(
                request_for(
                    [
                        SystemMessage(content="你是助手", timestamp=1),
                        UserMessage(content="读 a.txt", timestamp=2),
                    ],
                    tools=tools,
                )
            )
        )
        done = first[-1]
        assert isinstance(done, StreamDone)
        self.assertEqual(done.tool_calls, [first_call])

        result = ToolResultMessage(
            tool_call_id="call_1",
            tool_name="read",
            content=[TextContent(text="alpha")],
            is_error=False,
            timestamp=3,
        )
        second_request = request_for(
            [
                SystemMessage(content="你是助手", timestamp=1),
                UserMessage(content="读 a.txt", timestamp=2),
                AssistantMessage(
                    content=[first_call],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(),
                    stop_reason="toolUse",
                    timestamp=3,
                ),
                result,
            ],
            tools=tools,
        )
        list(stream(second_request))
        self.assertIs(stream.requests[1], second_request)
        self.assertIs(stream.requests[1].messages[-1], result)

    def test_openai_tool_history_encodes_calls_and_results(self) -> None:
        messages: list[Message] = [
            SystemMessage(content="你是助手", timestamp=1),
            UserMessage(content="读 a.txt", timestamp=2),
            AssistantMessage(
                content=[ToolCall(id="call_1", name="read", arguments={"path": "a.txt"})],
                provider="test",
                model="test-1",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=3,
            ),
            ToolResultMessage(
                tool_call_id="call_1",
                tool_name="read",
                content=[TextContent(text="alpha\nbeta")],
                is_error=False,
                timestamp=4,
            ),
        ]
        with fake_server(chunks=[]) as server:
            list(stream_for(server)(request_for(messages, tools=[declaration("read")])))
            body = server.bodies[0]
        raw_messages = as_list(body["messages"])
        roles = [as_dict(item)["role"] for item in raw_messages]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])

        assistant = as_dict(raw_messages[2])
        calls = as_list(assistant["tool_calls"])
        function = as_dict(as_dict(calls[0])["function"])
        self.assertEqual(function["name"], "read")
        self.assertEqual(json.loads(as_text(function["arguments"])), {"path": "a.txt"})

        tool = as_dict(raw_messages[3])
        self.assertEqual(tool["tool_call_id"], "call_1")
        self.assertIn("alpha", as_text(tool["content"]))

        raw_tools = as_list(body["tools"])
        self.assertEqual(as_dict(as_dict(raw_tools[0])["function"])["name"], "read")


if __name__ == "__main__":
    unittest.main()
