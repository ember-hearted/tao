"""超管模式的派单入口, 管理器按任务 ID 选择子会话。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, Protocol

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

from .subagent import _optional_text, _required_text


class Receipt(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def task_id(self) -> str: ...
    @property
    def position(self) -> int: ...
    @property
    def forked_from(self) -> str | None: ...


class DispatchTool:
    name = "dispatch_task"
    label = "分派任务"
    description = (
        "For an existing plan, dispatch only by task_id. Retrying the same task reuses "
        "its session; different tasks are independent. At most 4 run at once."
    )
    prompt_snippet: str | None = description
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "exec"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(
        properties={
            "name": {
                "type": "string",
                "description": "Stable short role name, for example audit, not a random suffix",
                "pattern": "^[a-z][a-z0-9-]*$",
            },
            "task": {
                "type": "string",
                "description": "Temporary task goal, context, and acceptance criteria; "
                "mutually exclusive with task_id",
            },
            "task_id": {
                "type": "string",
                "description": "Executable leaf node id from the plan; reuses its description "
                "and acceptance criteria",
            },
        },
        required=("name",),
        additional_properties=False,
    )

    def __init__(self, dispatch: Callable[[str, str, str | None], Receipt]) -> None:
        self._dispatch = dispatch

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("dispatch_task 参数必须是对象")
        return args

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        task_id = _optional_text(params, "task_id")
        text = _optional_text(params, "task")
        if bool(text) == bool(task_id):
            return make_result("task 和 task_id 只能提供一项", is_error=True)
        receipt = self._dispatch(_required_text(params, "name"), text or "", task_id)
        state = f"queued at position {receipt.position}" if receipt.position else "dispatched"
        return make_result(
            f"{receipt.task_id} → {receipt.name} ({state})",
            structured_content={
                "name": receipt.name,
                "task_id": receipt.task_id,
                "position": receipt.position,
                "forked_from": receipt.forked_from,
            },
        )
