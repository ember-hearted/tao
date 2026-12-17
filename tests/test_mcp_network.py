"""用可选 server 依赖中的官方 MCP 服务器做本机回环测试."""

from __future__ import annotations

import socket
import threading
import time
from typing import Literal

import pytest

from agent.mcp import McpServer, McpServers


@pytest.mark.parametrize("kind", ["sse", "streamable-http"])
def test_network_mcp(kind: Literal["sse", "streamable-http"]) -> None:
    sdk = pytest.importorskip("mcp.server.fastmcp")
    uvicorn = pytest.importorskip("uvicorn")
    server = sdk.FastMCP("test")

    def echo(text: str) -> str:
        return text

    server.add_tool(echo)
    server.prompt()(echo)

    def note() -> str:
        return "note"

    server.resource("test://note")(note)
    app = server.sse_app() if kind == "sse" else server.streamable_http_app()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        service = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = threading.Thread(target=service.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not service.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert service.started
            path = "sse" if kind == "sse" else "mcp"
            config = McpServer(transport=kind, url=f"http://127.0.0.1:{port}/{path}", timeout=5)
            with McpServers({"remote": config}) as servers:
                client = servers.clients["remote"]
                assert "remote.echo" in servers.tools
                assert client.call_tool("echo", {"text": "hello"}).content[0]["text"] == "hello"
                assert client.list_resources()
                assert "note" in str(client.read_resource("test://note"))
                assert client.list_prompts()
                assert "hello" in str(client.get_prompt("echo", {"text": "hello"}))
        finally:
            service.should_exit = True
            thread.join(5)
