"""MCP 客户端与工具适配. 契约在 `ai.tool`, 这里只做协议代理."""

from .client import (
    LATEST_PROTOCOL_VERSION,
    CallToolResult,
    ClientInfo,
    InitializeResult,
    McpClient,
    McpError,
    McpSession,
    McpTool,
    McpToolGroup,
    ServerInfo,
    ToolSpec,
)
from .servers import McpServer, McpServers, NetworkMcpClient

__all__ = (
    "LATEST_PROTOCOL_VERSION",
    "CallToolResult",
    "ClientInfo",
    "InitializeResult",
    "McpClient",
    "McpError",
    "McpServer",
    "McpServers",
    "McpSession",
    "McpTool",
    "McpToolGroup",
    "NetworkMcpClient",
    "ServerInfo",
    "ToolSpec",
)
