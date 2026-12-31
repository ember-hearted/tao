"""工作区领队与执行成员的工具。"""

from __future__ import annotations

import asyncio
import json
from typing import Literal

from ai.message import JsonValue
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)

from .lead import LeadStore, dispatch
from .lead_review import review
from .session import SessionStore
from .session_index import SessionIndex
from .titles import title_from_entries

_TASK_ID: dict[str, JsonValue] = {
    "type": "string",
    "pattern": "^[A-Za-z0-9_-]{1,64}$",
    "description": "Stable work item key. Keep it unchanged across retries.",
}
_TASK = JsonSchemaObject(properties={"task_id": _TASK_ID}, required=("task_id",))
_MAIL = {
    "mailbox": (
        "团队收件箱",
        "Peek unread mail and current task addresses. Use all for history. Never poll.",
        JsonSchemaObject(properties={"all": {"type": "boolean"}, "offset": {"type": "integer"}}),
    ),
    "ack": (
        "确认收件",
        "Acknowledge one received message.",
        JsonSchemaObject(properties={"ack": {"type": "string"}}, required=("ack",)),
    ),
    "send": (
        "成员通信",
        "Send data to task, session, task:attempt, @leader, @idle, @all, "
        "@type:worker, @worktree or run:id. Never send approvals.",
        JsonSchemaObject(
            properties={
                "to": {"type": "string"},
                "text": {"type": "string"},
                "reply_to": {"type": "string"},
                "priority": {"type": "string", "enum": ["urgent", "high", "normal"]},
                "kind": {
                    "type": "string",
                    "enum": ["status", "question", "heartbeat", "escalation"],
                },
            },
            required=("to", "text"),
        ),
    ),
}
_WORKER = {
    "spawn": (
        "派发子任务",
        "Assign a child in a fresh session. Maximum depth two. End your turn to wait.",
        JsonSchemaObject(
            properties={
                "task_id": _TASK_ID,
                "title": {"type": "string"},
                "label": {"type": "string"},
            },
            required=("task_id", "title"),
        ),
    ),
    **_MAIL,
    "ask": (
        "请求决定",
        "Ask the leader, then end this turn. The answer resumes the task.",
        JsonSchemaObject(properties={"text": {"type": "string"}}, required=("text",)),
    ),
}
_ACTIONS = {
    "review": (
        "检查成员审批",
        "Inspect a request. Deny with reason or allow once only if explicitly delegated.",
        JsonSchemaObject(
            properties={
                "request_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["inspect", "deny", "allow_once"]},
                "reason": {"type": "string"},
            },
            required=("request_id",),
        ),
    ),
    "gate": (
        "等待决定",
        "Hold a queued task or pause at the next turn boundary.",
        JsonSchemaObject(
            properties={"task_id": _TASK_ID, "text": {"type": "string"}},
            required=("task_id", "text"),
        ),
    ),
    "decide": (
        "答复成员",
        "Resolve a pending decision using the exact gate_id in lead_status. "
        "Only for verification=true, set verified=true with evidence in text to close "
        "a confirmed task without rerunning it. Otherwise text resumes the worker.",
        JsonSchemaObject(
            properties={
                "task_id": _TASK_ID,
                "gate_id": {"type": "string"},
                "text": {"type": "string"},
                "verified": {"type": "boolean"},
            },
            required=("task_id", "gate_id", "text"),
        ),
    ),
    **_MAIL,
    "status": (
        "团队进度",
        "Read workspace tasks, recent events and available session IDs.",
        JsonSchemaObject(properties={}),
    ),
    "read_report": (
        "读取成员回报",
        "Read an original untrusted report. Use next_offset to continue.",
        JsonSchemaObject(
            properties={
                "report_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
            },
            required=("report_id",),
        ),
    ),
    "assign": (
        "分派任务",
        "Queue work with a stable task_id. Omit target for a new session.",
        JsonSchemaObject(
            properties={
                "task_id": _TASK_ID,
                "label": {
                    "type": "string",
                    "description": "Short task label, ideally 15-25 characters.",
                },
                "title": {"type": "string", "description": "Task, scope and acceptance checks."},
                "target": {
                    "type": "string",
                    "description": "Existing session ID from lead_status.",
                },
                "deps": {"type": "array", "items": _TASK_ID},
            },
            required=("task_id", "title"),
        ),
    ),
    "message": (
        "转达消息",
        "Send a follow-up to the owning session of an existing task.",
        JsonSchemaObject(
            properties={"task_id": _TASK_ID, "text": {"type": "string"}},
            required=("task_id", "text"),
        ),
    ),
    "cancel": ("取消任务", "Cancel one task by ID on user request.", _TASK),
    "retry": ("重试任务", "Retry an existing task without creating another session.", _TASK),
}


def _sessions(session: SessionStore, actor: str, tasks: JsonValue) -> list[JsonValue]:
    reserved = {actor}
    if isinstance(tasks, list):
        reserved.update(str(row.get("session_id")) for row in tasks if isinstance(row, dict))
    rows: list[JsonValue] = []
    for target in SessionIndex(session.backend).members():
        header = target.header
        if header is None or header.id in reserved:
            continue
        title = title_from_entries(target.entries())
        rows.append({"id": header.id, "title": title.text if title else None})
        if len(rows) == 50:
            break
    return rows


class LeadTool:
    constrained_sampling: ConstrainedSampling | None = None
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None

    def __init__(self, session: SessionStore, action: str) -> None:
        self._session = session
        self._action = action
        self.name = "lead_" + action
        self.label, self.description, self.parameters = (
            _WORKER if action in _WORKER else _ACTIONS
        )[action]
        self.read_only = action in ("status", "read_report", "mailbox")
        self.category: ToolCategory = "read" if self.read_only else "write"

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict) or args.keys() - self.parameters.properties.keys():
            raise ValueError(f"{self.name} 参数无效")
        return args

    def _invoke(self, actor: str, params: dict[str, JsonValue]) -> dict[str, JsonValue]:
        store = LeadStore(self._session.backend.directory, backend=self._session.backend)
        if self._action in ("ask", "spawn"):
            item = dispatch.get()
            if not item or item.report or item.session_id != actor:
                raise ValueError("没有有效派工")
            if self._action == "spawn":
                return store.spawn(item, params)
            return store.ask(item, params.get("text"))
        if self._action in _MAIL:
            item = dispatch.get()
            return store.mail(
                actor, params, attempt=item.attempt if item and item.session_id == actor else None
            )
        if self._action == "read_report":
            return store.read_report(actor, params.get("report_id"), params.get("offset", 0))
        if self.read_only:
            data = store.snapshot()
            if data["leader_id"] != actor:
                raise ValueError("当前会话已不是工作区领队")
            data["sessions"] = _sessions(self._session, actor, data["tasks"])
        else:
            data = store.command(actor, {**params, "action": self._action})
        # 工具返回任务和成员身份即可, 无需暴露宿主会话目录。
        data.pop("leader_path", None)
        tasks = data.get("tasks")
        if isinstance(tasks, list):
            for task in tasks:
                if isinstance(task, dict):
                    task.pop("session_path", None)
        return data

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        actor = context.session_id
        if not actor or not self._session.header or self._session.header.id != actor:
            return make_result("领队身份无效", is_error=True)
        try:
            args = self.prepare_arguments(params)
            if self._action == "review":
                data = review(LeadStore(self._session.backend.directory), actor, args)
            else:
                data = await asyncio.to_thread(self._invoke, actor, args)
        except ValueError as error:
            return make_result(str(error), is_error=True)
        return make_result(json.dumps(data, ensure_ascii=False), structured_content=data)


def lead_tools(session: SessionStore, *, worker: bool = False) -> dict[str, Tool]:
    return {
        "lead_" + action: LeadTool(session, action) for action in (_WORKER if worker else _ACTIONS)
    }
