"""定时任务的四个模型工具: schedule_create / schedule_list / schedule_view / schedule_edit."""

from __future__ import annotations

import json
from typing import Literal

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

from .model import ScheduledTask, ScheduleError, ScheduleTarget, ScheduleTiming
from .service import ScheduleService

_TIMING_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "description": (
        "Time rule. kind=after uses after_seconds; kind=at uses an ISO 8601 time with an "
        "offset in at; kind=every uses every_seconds (at least 60); kind=cron uses a "
        "five-field expression, @hourly, @daily, @weekdays (09:00 Mon-Fri), @weekly or @monthly. "
        "Optional IANA timezone defaults to host local time."
    ),
    "properties": {
        "kind": {"type": "string", "enum": ["after", "at", "every", "cron"]},
        "after_seconds": {"type": "integer"},
        "at": {"type": "string"},
        "every_seconds": {"type": "integer"},
        "expression": {"type": "string"},
        "timezone": {"type": "string"},
    },
    "required": ["kind"],
}

_PRECHECK_SCHEMA: dict[str, JsonValue] = {
    "type": ["object", "null"],
    "description": (
        "Optional host-approved Bash command before scheduled delivery only. "
        "Only exit code 0 delivers. Requires a matching local prechecks.json entry "
        "and noninteractive Bash permission. Pass null on update to remove."
    ),
    "properties": {
        "command": {"type": "string"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300, "default": 10},
    },
    "required": ["command"],
}

_TARGET_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "description": (
        "Delivery target. kind=session reuses an existing session "
        "(give session_path or session_id; the tool binds the current session id "
        "automatically inside a session); kind=new_once creates a session on first "
        "delivery and reuses it; kind=new creates a new session for every delivery."
    ),
    "properties": {
        "kind": {"type": "string", "enum": ["session", "new_once", "new"]},
        "session_path": {"type": "string"},
        "session_id": {"type": "string"},
        "cwd": {"type": "string"},
    },
}


def _dump(payload: dict[str, JsonValue]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(error: ScheduleError | ValueError) -> ToolResult:
    if isinstance(error, ScheduleError):
        payload: dict[str, JsonValue] = {
            "ok": False,
            "code": error.code,
            "message": error.message,
        }
    else:
        payload = {"ok": False, "code": "invalid_input", "message": str(error)}
    return make_result(_dump(payload), is_error=True)


def _task_payload(task: ScheduledTask) -> dict[str, JsonValue]:
    return {"ok": True, "task": task.to_payload()}


def _bind_session_target(target: JsonValue, context: ToolContext) -> JsonValue:
    """给当前会话投递时允许只写 kind=session, 会话 id 从工具上下文自动补上."""
    if not isinstance(target, dict) or target.get("kind") != "session":
        return target
    if target.get("session_path") or target.get("session_id"):
        return target
    if not context.session_id:
        return target
    bound = dict(target)
    bound["session_id"] = context.session_id
    return bound


class _ScheduleTool:
    name: str
    label: str = "定时任务"
    description: str
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = False
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    parameters: JsonSchemaObject

    def __init__(self, service: ScheduleService) -> None:
        self._service = service

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("参数必须是对象")
        return args

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        raise NotImplementedError


class ScheduleCreateTool(_ScheduleTool):
    name: str = "schedule_create"
    description: str = (
        "Create a scheduled task; when due, deliver prompt as a user message to the target session."
    )
    prompt_snippet: str | None = "schedule_create: create a scheduled task"
    prompt_guidelines: str | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={
            "title": {
                "type": "string",
                "description": "Task name, at most 120 characters",
            },
            "prompt": {
                "type": "string",
                "description": "Instruction delivered to the target session at each occurrence",
            },
            "timing": _TIMING_SCHEMA,
            "target": _TARGET_SCHEMA,
            "precheck": _PRECHECK_SCHEMA,
            "paused": {"type": "boolean", "description": "Create disabled until resumed"},
        },
        required=("title", "prompt", "timing"),
    )

    def __init__(self, service: ScheduleService) -> None:
        super().__init__(service)
        self.prompt_guidelines = (
            "Use schedule_create for work that should run later or on a repeating schedule; "
            "timing.kind is after/at/every/cron; to set a reminder for the current session, "
            "pass target {kind: session}; the tool binds the current session id automatically. "
            f"If target is omitted, it defaults to {service.default_tool_target}."
        )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, on_update
        title = params.get("title")
        prompt = params.get("prompt")
        timing = params.get("timing")
        target = _bind_session_target(
            params.get("target", {"kind": self._service.default_tool_target}), context
        )
        try:
            if not isinstance(title, str) or not isinstance(prompt, str):
                raise ValueError("title 与 prompt 必须是字符串")
            task = self._service.create(
                title=title,
                prompt=prompt,
                timing=timing,
                target=target,
                paused=params.get("paused", False),
                precheck=params.get("precheck"),
            )
        except (ScheduleError, ValueError) as error:
            return _error(error)
        return make_result(_dump(_task_payload(task)), details={"id": task.id})


class ScheduleListTool(_ScheduleTool):
    name: str = "schedule_list"
    description: str = (
        "List scheduled tasks on the host; optional active true/false filters active or "
        "inactive tasks."
    )
    prompt_snippet: str | None = "schedule_list: list scheduled tasks"
    prompt_guidelines: str | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    parameters: JsonSchemaObject = JsonSchemaObject(properties={"active": {"type": "boolean"}})

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        active = params.get("active")
        try:
            if active is not None and not isinstance(active, bool):
                raise ValueError("active 必须是布尔值")
            tasks = self._service.list(active=active)
        except (ScheduleError, ValueError) as error:
            return _error(error)
        payload: dict[str, JsonValue] = {
            "ok": True,
            "tasks": [task.to_payload() for task in tasks],
        }
        return make_result(_dump(payload))


class ScheduleViewTool(_ScheduleTool):
    name: str = "schedule_view"
    description: str = (
        "View a scheduled task's time rule, target, latest delivery and recent run history."
    )
    prompt_snippet: str | None = "schedule_view: view a scheduled task"
    prompt_guidelines: str | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={"id": {"type": "string"}},
        required=("id",),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        task_id = params.get("id")
        try:
            if not isinstance(task_id, str):
                raise ValueError("id 必须是字符串")
            task = self._service.get(task_id)
        except (ScheduleError, ValueError) as error:
            return _error(error)
        return make_result(_dump(_task_payload(task)))


class ScheduleEditTool(_ScheduleTool):
    name: str = "schedule_edit"
    description: str = "Modify a scheduled task (update), or pause, resume, or delete it."
    prompt_snippet: str | None = "schedule_edit: modify or manage scheduled tasks"
    prompt_guidelines: str | None = None
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={
            "id": {"type": "string"},
            "action": {"type": "string", "enum": ["update", "pause", "resume", "delete"]},
            "title": {"type": "string"},
            "prompt": {"type": "string"},
            "timing": _TIMING_SCHEMA,
            "target": _TARGET_SCHEMA,
            "precheck": _PRECHECK_SCHEMA,
        },
        required=("id", "action"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, on_update
        task_id = params.get("id")
        action = params.get("action")
        try:
            if not isinstance(task_id, str):
                raise ValueError("id 必须是字符串")
            if action == "delete":
                removed = self._service.delete(task_id)
                return make_result(_dump({"ok": True, "deleted": removed.to_payload()}))
            if action == "pause":
                return make_result(_dump(_task_payload(self._service.pause(task_id))))
            if action == "resume":
                return make_result(_dump(_task_payload(self._service.resume(task_id))))
            if action != "update":
                raise ValueError("action 只能是 update, pause, resume 或 delete")
            title = params.get("title")
            prompt = params.get("prompt")
            timing = params.get("timing")
            target = _bind_session_target(params.get("target"), context)
            if title is not None and not isinstance(title, str):
                raise ValueError("title 必须是字符串")
            if prompt is not None and not isinstance(prompt, str):
                raise ValueError("prompt 必须是字符串")
            clean_timing = (
                None
                if timing is None
                else (
                    timing
                    if isinstance(timing, ScheduleTiming)
                    else ScheduleTiming.from_payload(timing)
                )
            )
            clean_target = (
                None
                if target is None
                else (
                    target
                    if isinstance(target, ScheduleTarget)
                    else ScheduleTarget.from_payload(target)
                )
            )
            task = self._service.update(
                task_id,
                title=title,
                prompt=prompt,
                timing=clean_timing,
                target=clean_target,
                precheck=params.get("precheck", ...),
            )
        except (ScheduleError, ValueError) as error:
            return _error(error)
        return make_result(_dump(_task_payload(task)))


__all__ = (
    "ScheduleCreateTool",
    "ScheduleEditTool",
    "ScheduleListTool",
    "ScheduleViewTool",
)
