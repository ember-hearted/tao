"""wait_agent 工具. 等指定或全部子代理收尾.

收尾的行返回状态与输出摘要; 超时的行返回 pending, 工具本身不挂死. 执行面只认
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


class AgentWaitRow(Protocol):
    """一行等待结果. 只读属性, 由管理器给的等待行结构对上."""

    @property
    def name(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def summary(self) -> str: ...

    @property
    def pending(self) -> bool: ...


class AgentWaiter(Protocol):
    """wait_agent 工具需要的管理器形状. 实现由调用方注入."""

    async def wait_agent(
        self,
        *,
        names: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> Sequence[AgentWaitRow]: ...


class WaitAgentTool:
    """等子代理收尾, 返回状态与输出摘要. 超时以 pending 返回."""

    name = "wait_agent"
    label = "wait_agent"
    description = (
        "Wait for the named or all subagents to settle. Settled rows return "
        "completed/failed/aborted status and an output summary; rows still running past "
        "timeout return pending without blocking the current turn."
    )
    prompt_snippet: str | None = "Wait for subagents to settle and read results"
    prompt_guidelines: str | None = (
        "Wait for subagents to settle before reading their results. Omit targets to "
        "wait for every child; give a timeout to poll instead of blocking."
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
                "status": {"type": "string"},
                "summary": {"type": "string"},
                "pending": {"type": "boolean"},
            },
            "required": ["name", "status", "summary", "pending"],
        },
    }
    parameters = JsonSchemaObject(
        properties={
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": ("List of full subagent names, optional; defaults to all subagents"),
            },
            "timeout": {
                "type": "number",
                "description": (
                    "Maximum seconds to wait, optional; rows that time out return pending"
                ),
            },
        },
        required=(),
        additional_properties=False,
    )

    def __init__(self, waiter: AgentWaiter) -> None:
        self._waiter = waiter

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("wait_agent 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        targets = _optional_targets(params)
        timeout = _optional_timeout(params)
        try:
            rows = list(await self._waiter.wait_agent(names=targets, timeout=timeout))
        except Exception as error:  # 等待器是进程内协作者; 拒绝与失败都转成错误结果
            return make_result(str(error), is_error=True)
        return make_result(
            _report(rows),
            structured_content=[
                {
                    "name": row.name,
                    "status": row.status,
                    "summary": row.summary,
                    "pending": row.pending,
                }
                for row in rows
            ],
        )


def _report(rows: Sequence[AgentWaitRow]) -> str:
    """每个子代理一段: 首行名字与状态, 有摘要再接一行缩进正文."""
    if not rows:
        return "没有子代理"
    lines: list[str] = []
    for row in rows:
        lines.append(f"{row.name} {row.status}")
        if row.summary:
            lines.append(f"  {row.summary}")
    return "\n".join(lines)


def _optional_targets(params: dict[str, JsonValue]) -> tuple[str, ...] | None:
    value = params.get("targets")
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("targets 必须是字符串列表")
    targets: list[str] = []
    for item in cast("list[JsonValue]", value):
        if not isinstance(item, str) or not item:
            raise ValueError("targets 的元素必须是非空字符串")
        targets.append(item)
    return tuple(targets)


def _optional_timeout(params: dict[str, JsonValue]) -> float | None:
    value = params.get("timeout")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("timeout 必须是数字")
    if value < 0:
        raise ValueError("timeout 不能为负")
    return float(value)


__all__ = ("AgentWaitRow", "AgentWaiter", "WaitAgentTool")
