"""MCP 配置和连接生命周期. 一个宿主可在多次会话切换间复用连接."""

from __future__ import annotations

import math
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from importlib import import_module
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from ai.message import JsonValue
from ai.tool import Tool

from .client import ClientInfo, McpClient, McpError, McpSession, McpToolGroup, ServerInfo


@dataclass(frozen=True, kw_only=True)
class McpServer:
    transport: Literal["stdio", "http", "streamable-http", "sse", "ws"] = "stdio"
    command: str = ""
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict[str, str])
    cwd: str | None = None
    url: str = ""
    headers: Mapping[str, str] = field(default_factory=dict[str, str])
    timeout: float = 30

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("MCP timeout 必须为正数")
        if self.transport == "stdio":
            if not self.command or self.url or self.headers:
                raise ValueError("stdio 需要 command, 不接受 url 或 headers")
        else:
            schemes = ("ws", "wss") if self.transport == "ws" else ("http", "https")
            url = urlsplit(self.url)
            if (
                self.transport not in ("http", "streamable-http", "sse", "ws")
                or url.scheme not in schemes
                or not url.hostname
                or self.command
            ):
                raise ValueError("MCP 网络传输类型或 URL 不合法")
            if self.transport == "ws" and self.headers:
                raise ValueError("WebSocket 适配器不支持 headers")


@asynccontextmanager
async def _connect(config: McpServer) -> AsyncGenerator[tuple[Any, Any]]:
    async with AsyncExitStack() as stack:
        if config.transport == "sse":
            transport = import_module("mcp.client.sse").sse_client(
                config.url, headers=dict(config.headers), timeout=config.timeout
            )
        elif config.transport == "ws":
            transport = import_module("mcp.client.websocket").websocket_client(config.url)
        else:
            http = await stack.enter_async_context(
                import_module("httpx").AsyncClient(
                    headers=dict(config.headers), timeout=config.timeout
                )
            )
            transport = import_module("mcp.client.streamable_http").streamable_http_client(
                config.url, http_client=http
            )
        streams = await stack.enter_async_context(transport)
        client = await stack.enter_async_context(
            import_module("mcp").ClientSession(
                streams[0], streams[1], read_timeout_seconds=timedelta(seconds=config.timeout)
            )
        )
        yield client, await client.initialize()


class NetworkMcpClient(McpSession):
    def __init__(self, config: McpServer) -> None:
        with ExitStack() as stack:
            self._portal: Any = stack.enter_context(
                import_module("anyio.from_thread").start_blocking_portal()
            )
            self._client: Any
            self._client, info = stack.enter_context(
                self._portal.wrap_async_context_manager(_connect(config))
            )
            self._server = ServerInfo(name=info.serverInfo.name, version=info.serverInfo.version)
            self.has_tools = info.capabilities.tools is not None
            self._stack = stack.pop_all()

    @property
    def server_info(self) -> ServerInfo:
        return self._server

    def close(self) -> None:
        self._stack.close()

    def request(self, method: str, params: dict[str, JsonValue] | None = None) -> JsonValue:
        types = import_module("mcp.types")
        try:
            request = types.ClientRequest.model_validate({"method": method, "params": params or {}})
            response = self._portal.call(self._client.send_request, request, types.ServerResult)
            return cast(
                JsonValue, response.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        except Exception as error:
            raise McpError(f"MCP {method}: {error}") from error


class McpServers(ExitStack):
    def __init__(self, servers: Mapping[str, McpServer], *, cwd: str = ".") -> None:
        super().__init__()
        self.clients: dict[str, McpSession] = {}
        self.tools: dict[str, Tool] = {}
        try:
            for name, config in servers.items():
                if not name.strip():
                    raise ValueError("MCP 服务器名不能为空")
                client: McpSession
                if config.transport == "stdio":
                    client = McpClient(
                        config.command,
                        config.args,
                        cwd=config.cwd or cwd,
                        env=config.env,
                        request_timeout=config.timeout,
                    )
                    self.callback(client.close)
                    info = client.initialize(client_info=ClientInfo(name="tao", version="0.1.0"))
                    has_tools = "tools" in info.capabilities
                else:
                    client = NetworkMcpClient(config)
                    self.callback(client.close)
                    has_tools = client.has_tools
                self.clients[name] = client
                if has_tools:
                    for key, tool in McpToolGroup.load(client, prefix=name).items():
                        if key in self.tools:
                            raise McpError(f"MCP 工具重名: {key}")
                        self.tools[key] = tool
        except BaseException:
            self.close()
            raise
