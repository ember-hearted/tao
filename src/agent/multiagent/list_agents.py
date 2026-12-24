"""list_agents 工具. 列出根代理与全部子代理的一行状态.

每行是 name/parent/status/active/preset/session_path/description. 执行面只认
一个结构协议, 真实管理器由调用方注入; 本模块只按形状调用.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol, cast

from ai.message import JsonValue
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)


class AgentRow(Protocol):
    """一行子代理状态. 只读属性, 由管理器给的表格行结构对上."""

    @property
    def name(self) -> str: ...

    @property
    def parent(self) -> str | None: ...

    @property
    def status(self) -> str: ...

    @property
    def description(self) -> str: ...

    @property
    def preset(self) -> str | None: ...

    @property
    def session_path(self) -> str: ...

    @property
    def active(self) -> bool: ...


class AgentLister(Protocol):
    """list_agents 工具需要的管理器形状. 实现由调用方注入."""

    def list_agents(self) -> Sequence[AgentRow]: ...


class ListAgentsTool:
    """列出根代理与全部子代理, 表格形式. 只读, 不改任何状态."""

    name = "list_agents"
    label = "list_agents"
    description = (
        "List the root agent and all subagents. Each row gives full name, parent, run "
        "status, whether it occupies an active slot, preset, session path, and task "
        "description. Status is idle/running/completed/failed/aborted."
    )
    prompt_snippet: str | None = "List the subagent tree and status"
    prompt_guidelines: str | None = (
        "List subagents by full name before messaging or waiting on one."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    category: ToolCategory = "read"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "parent": {"type": ["string", "null"]},
                "status": {"type": "string"},
                "description": {"type": "string"},
                "preset": {"type": ["string", "null"]},
                "session_path": {"type": "string"},
                "active": {"type": "boolean"},
            },
            "required": [
                "name",
                "parent",
                "status",
                "description",
                "preset",
                "session_path",
                "active",
            ],
        },
    }
    parameters = JsonSchemaObject(properties={}, required=(), additional_properties=False)

    def __init__(self, lister: AgentLister) -> None:
        self._lister = lister

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("list_agents 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, context, on_update
        try:
            rows = list(self._lister.list_agents())
        except Exception as error:  # 列表器是进程内协作者; 失败转成错误结果
            return make_result(str(error), is_error=True)
        return make_result(
            _table(rows),
            structured_content=[
                {
                    "name": row.name,
                    "parent": row.parent,
                    "status": row.status,
                    "description": row.description,
                    "preset": row.preset,
                    "session_path": row.session_path,
                    "active": row.active,
                }
                for row in rows
            ],
        )


_HEADER = ("name", "parent", "status", "active", "preset", "session_path", "description")


def _table(rows: Sequence[AgentRow]) -> str:
    """把行排成固定列的文本表格. 空表只给表头."""
    cells: list[tuple[str, ...]] = [_HEADER]
    for row in rows:
        cells.append(
            (
                row.name,
                row.parent or "-",
                row.status,
                "yes" if row.active else "no",
                row.preset or "-",
                row.session_path,
                row.description or "-",
            )
        )
    widths = [max(len(line[column]) for line in cells) for column in range(len(_HEADER))]
    return "\n".join(
        "  ".join(value.ljust(widths[column]) for column, value in enumerate(line)).rstrip()
        for line in cells
    )


__all__ = ("AgentLister", "AgentRow", "ListAgentsTool")
