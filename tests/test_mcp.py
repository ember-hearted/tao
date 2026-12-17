"""MCP stdio 客户端自检. 用假服务器进程跑真握手与真管道.

覆盖: initialize 握手, tools/list 字段映射, 工具组包装, 调用成功与 isError,
未知工具与未知方法报 McpError, 服务器退出带 stderr, 请求超时, close 收进程.
不联网; 每个测试的子进程都带短超时, 失败时不会挂住.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from agent.mcp import (
    LATEST_PROTOCOL_VERSION,
    ClientInfo,
    McpClient,
    McpError,
    McpServer,
    McpServers,
    McpTool,
    McpToolGroup,
    ToolSpec,
)
from agent.permissions import Permissions
from agent.runtime import Runtime as Agent
from ai.event import AgentEvent, ToolExecutionEnd
from ai.message import JsonValue, TextContent, ToolCall
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import JsonSchemaObject, Tool, ToolContext, ToolResult
from workspace.tools.registry import ToolRegistry

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "fake_mcp_server.py"
CLIENT_INFO = ClientInfo(name="tao-test", version="0.1.0")


class Abort:
    def __init__(self, aborted: bool = False) -> None:
        self.aborted = aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def run_tool(tool: Tool, arguments: dict[str, JsonValue]) -> ToolResult:
    context = ToolContext(cwd=str(Path.cwd()), signal=Abort())
    return asyncio.run(tool.execute("call-mcp", arguments, context))


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


class McpClientTest(unittest.TestCase):
    def start(self, *flags: str, request_timeout: float = 5.0) -> McpClient:
        client = McpClient(
            sys.executable,
            [str(FIXTURE), *flags],
            request_timeout=request_timeout,
            connect_timeout=5.0,
        )
        self.addCleanup(client.close)
        return client

    def handshake(self, *flags: str, request_timeout: float = 5.0) -> McpClient:
        client = self.start(*flags, request_timeout=request_timeout)
        client.initialize(
            protocol_version=LATEST_PROTOCOL_VERSION,
            client_info=CLIENT_INFO,
        )
        return client

    def test_configured_stdio(self) -> None:
        config = McpServer(command=sys.executable, args=(str(FIXTURE),))
        with McpServers({"local": config}) as servers:
            tool = servers.tools["local.normalize"]
            self.assertEqual(result_text(run_tool(tool, {"text": " Hello "})), "normalized: Hello")
            self.assertEqual(tool.category, "exec")

    def test_initialize_handshake(self) -> None:
        client = self.start()
        result = client.initialize(
            protocol_version=LATEST_PROTOCOL_VERSION,
            client_info=CLIENT_INFO,
        )
        self.assertEqual(result.protocol_version, LATEST_PROTOCOL_VERSION)
        self.assertEqual(result.server_info.name, "fake")
        self.assertEqual(result.server_info.version, "1.2.3")
        self.assertEqual(result.capabilities, {"tools": {}})
        self.assertIsNone(result.instructions)
        self.assertEqual(client.protocol_version, LATEST_PROTOCOL_VERSION)
        self.assertEqual(client.server_info, result.server_info)

    def test_list_tools_keeps_schema_fields(self) -> None:
        client = self.handshake()
        specs = client.list_tools()
        self.assertEqual([spec.name for spec in specs], ["normalize", "explode"])
        normalize = specs[0]
        self.assertEqual(normalize.title, "Normalize text")
        self.assertEqual(
            normalize.description,
            "Normalize text by trimming surrounding whitespace.",
        )
        self.assertEqual(normalize.input_schema["required"], ["text"])
        properties = normalize.input_schema["properties"]
        assert isinstance(properties, dict)
        text_schema = properties["text"]
        assert isinstance(text_schema, dict)
        self.assertEqual(text_schema["type"], "string")
        self.assertEqual(
            normalize.output_schema,
            {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        )

    def test_tool_group_maps_tools_to_protocol(self) -> None:
        client = self.handshake()
        tools = McpToolGroup.load(client)
        self.assertEqual(list(tools), ["normalize", "explode"])
        tool = tools["normalize"]
        self.assertEqual(tool.name, "normalize")
        self.assertEqual(tool.label, "Normalize text")
        self.assertEqual(
            tool.description,
            "Normalize text by trimming surrounding whitespace.",
        )
        self.assertIsInstance(tool.parameters, JsonSchemaObject)
        self.assertEqual(tool.parameters.required, ("text",))
        self.assertFalse(tool.parameters.additional_properties)
        text_schema = tool.parameters.properties["text"]
        assert isinstance(text_schema, dict)
        self.assertEqual(text_schema["description"], "Text to normalize")
        self.assertEqual(
            tool.output_schema,
            {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        )
        self.assertIsNone(tool.constrained_sampling)
        self.assertFalse(tool.read_only)
        self.assertEqual(tool.category, "exec")
        self.assertEqual(tool.execution_mode, "sequential")
        self.assertTrue(tool.prompt_guidelines)
        self.assertEqual(tool.prepare_arguments({"text": "x"}), {"text": "x"})
        registry = ToolRegistry()
        registry.add(tool)
        self.assertIn("normalize", registry)

    def test_prefix_namespaces_tools_and_keeps_remote_name(self) -> None:
        client = self.handshake()
        tools = McpToolGroup.load(client, prefix="fake")
        self.assertEqual(sorted(tools), ["fake.explode", "fake.normalize"])
        tool = tools["fake.normalize"]
        self.assertEqual(tool.name, "fake.normalize")
        result = run_tool(tool, {"text": " Hi "})
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "normalized: Hi")

    def test_schema_fallback_notes_original(self) -> None:
        client = self.start()
        tool = McpTool(
            client,
            "fake",
            ToolSpec(name="loose", description="Loose tool", input_schema={"properties": 3}),
        )
        self.assertEqual(tool.parameters.properties, {})
        self.assertTrue(tool.description.startswith("Loose tool"))
        self.assertIn("原始 inputSchema", tool.description)

    def test_call_tool_returns_text(self) -> None:
        client = self.handshake()
        result = client.call_tool("normalize", {"text": "  Hi  "})
        self.assertFalse(result.is_error)
        self.assertEqual(len(result.content), 1)
        self.assertEqual(result.content[0]["text"], "normalized: Hi")
        self.assertIsNone(result.structured_content)

    def test_is_error_maps_to_is_error(self) -> None:
        client = self.handshake()
        result = client.call_tool("explode", {"reason": "bad"})
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0]["text"], "exploded: bad")

    def test_execute_maps_content_and_error(self) -> None:
        client = self.handshake()
        tools = McpToolGroup.load(client)
        normalized = run_tool(tools["normalize"], {"text": " Hello "})
        self.assertFalse(normalized.is_error)
        self.assertIsInstance(normalized.content[0], TextContent)
        self.assertEqual(result_text(normalized), "normalized: Hello")
        exploded = run_tool(tools["explode"], {"reason": "bad"})
        self.assertTrue(exploded.is_error)
        self.assertEqual(result_text(exploded), "exploded: bad")

    def test_agent_loop_calls_mcp_tool(self) -> None:
        client = self.handshake()
        tools: dict[str, Tool] = McpToolGroup.load(client)
        stream = FauxStream(
            [
                FauxStep(
                    text="",
                    tool_calls=(
                        ToolCall(id="call-1", name="normalize", arguments={"text": " Hi "}),
                    ),
                    stop_reason="toolUse",
                ),
                FauxStep(text="done"),
            ]
        )
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            tools=tools,
            cwd=str(Path.cwd()),
            permissions=Permissions(mode="allow"),
        )
        events = asyncio.run(collect(agent.run("normalize")))
        ends = [event for event in events if isinstance(event, ToolExecutionEnd)]
        self.assertEqual(len(ends), 1)
        final = ends[0]
        self.assertFalse(final.result.is_error)
        text = "".join(
            block.text for block in final.result.content if isinstance(block, TextContent)
        )
        self.assertEqual(text, "normalized: Hi")

    def test_unknown_tool_raises_mcp_error(self) -> None:
        client = self.handshake()
        with self.assertRaises(McpError) as caught:
            client.call_tool("missing", {})
        self.assertEqual(caught.exception.code, -32601)
        self.assertIn("Unknown tool: missing", str(caught.exception))

    def test_unknown_method_raises_mcp_error(self) -> None:
        client = self.handshake()
        with self.assertRaises(McpError) as caught:
            client.request("nope", {})
        self.assertEqual(caught.exception.code, -32601)
        self.assertIn("Method not found", str(caught.exception))

    def test_server_exit_raises_with_stderr(self) -> None:
        client = self.start("--exit-after", "tools/list")
        client.initialize(
            protocol_version=LATEST_PROTOCOL_VERSION,
            client_info=CLIENT_INFO,
        )
        with self.assertRaises(McpError) as caught:
            client.list_tools()
        message = str(caught.exception)
        self.assertIn("stdout", message)
        self.assertIn("fake mcp server: exiting after tools/list", message)
        client.close()
        self.assertIsNotNone(client.returncode)

    def test_request_timeout(self) -> None:
        client = self.start("--ignore", "tools/list", request_timeout=0.5)
        client.initialize(
            protocol_version=LATEST_PROTOCOL_VERSION,
            client_info=CLIENT_INFO,
        )
        with self.assertRaises(McpError) as caught:
            client.list_tools()
        message = str(caught.exception)
        self.assertIn("tools/list", message)
        self.assertIn("超时", message)

    def test_close_ends_process(self) -> None:
        client = self.handshake()
        self.assertIsNotNone(client.pid)
        client.close()
        self.assertIsNotNone(client.returncode)
        with self.assertRaises(McpError):
            client.call_tool("normalize", {"text": "x"})
        client.close()


if __name__ == "__main__":
    unittest.main()
