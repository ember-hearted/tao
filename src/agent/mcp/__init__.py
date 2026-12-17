"""MCP stdio 客户端与工具适配. 契约在 `ai.tool`, 这里只做协议代理."""

from .client import (
    LATEST_PROTOCOL_VERSION,
    CallToolResult,
    ClientInfo,
    InitializeResult,
    McpClient,
    McpError,
    McpTool,
    McpToolGroup,
    ServerInfo,
    ToolSpec,
)

__all__ = (
    "LATEST_PROTOCOL_VERSION",
    "CallToolResult",
    "ClientInfo",
    "InitializeResult",
    "McpClient",
    "McpError",
    "McpTool",
    "McpToolGroup",
    "ServerInfo",
    "ToolSpec",
)
