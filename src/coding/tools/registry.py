"""工具注册表. 名字唯一, 声明与执行分开取用.

循环拿 `tools()` 的映射去跑, 拿 `declarations()` 的内容去拼请求.
"""

from __future__ import annotations

from ai.stream import tool_declarations
from ai.tool import Tool, ToolDeclaration


class ToolRegistry:
    """一个会话的工具集合. 同名工具只能注册一次."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def add(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具名重复: {tool.name}")
        if tool.read_only != (tool.category == "read"):
            raise ValueError(f"工具 {tool.name} 的 read_only 与 category 不一致")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def tools(self) -> dict[str, Tool]:
        """交给循环的执行面映射."""
        return dict(self._tools)

    def declarations(self) -> list[ToolDeclaration]:
        """交给请求的声明面清单."""
        return tool_declarations(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools
