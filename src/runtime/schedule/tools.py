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
        "时间规则. kind=after 用 after_seconds; kind=at 用带偏移的 ISO 8601 时刻 at; "
        "kind=every 用 every_seconds (至少 60); kind=cron 用五字段 expression (宿主本机时区)."
    ),
    "properties": {
        "kind": {"type": "string", "enum": ["after", "at", "every", "cron"]},
        "after_seconds": {"type": "integer"},
        "at": {"type": "string"},
        "every_seconds": {"type": "integer"},
        "expression": {"type": "string"},
    },
    "required": ["kind"],
}

_TARGET_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "description": (
        "投递目标, 缺省 new_once. kind=session 复用已有会话 (给 session_path, 或给 session_id; "
        "工具在当前会话里会自动绑定会话 id); "
        "kind=new_once 首次投递时新建一个会话并复用; kind=new 每次投递都新建会话."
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
    description: str = "创建一个定时任务; 到期后把 prompt 作为用户消息投递到目标会话."
    prompt_snippet: str | None = "schedule_create: 创建定时任务"
    prompt_guidelines: str | None = (
        "需要以后某个时间或按重复计划执行任务时用 schedule_create; "
        "timing.kind 取 after/at/every/cron; 给当前会话设提醒时 target 传 "
        "{kind: session}, 不用查会话路径, 工具会自动绑定当前会话 id; "
        "target.kind 缺省 new_once."
    )
    read_only: bool = False
    category: ToolCategory = "write"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={
            "title": {"type": "string", "description": "任务名, 至多 120 字符"},
            "prompt": {"type": "string", "description": "每次发生时点投递给目标会话的指令"},
            "timing": _TIMING_SCHEMA,
            "target": _TARGET_SCHEMA,
        },
        required=("title", "prompt", "timing"),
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
        target = _bind_session_target(params.get("target"), context)
        try:
            if not isinstance(title, str) or not isinstance(prompt, str):
                raise ValueError("title 与 prompt 必须是字符串")
            task = self._service.create(
                title=title,
                prompt=prompt,
                timing=timing,
                target=target,
            )
        except (ScheduleError, ValueError) as error:
            return _error(error)
        return make_result(_dump(_task_payload(task)))


class ScheduleListTool(_ScheduleTool):
    name: str = "schedule_list"
    description: str = "列出宿主上的定时任务; active 可选 true/false 过滤活动或非活动任务."
    prompt_snippet: str | None = "schedule_list: 列出定时任务"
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
    description: str = "查看一个定时任务的时间规则, 目标与最近投递回执."
    prompt_snippet: str | None = "schedule_view: 查看定时任务"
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
    description: str = "修改一个定时任务 (update), 或暂停 (pause), 恢复 (resume), 删除 (delete)."
    prompt_snippet: str | None = "schedule_edit: 修改或管理定时任务"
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
