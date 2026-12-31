"""工作区领队与执行成员的工具。"""

from __future__ import annotations

import asyncio
import json
import re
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

from .lead import LeadStore, dispatch, followup_action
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
_NOTICE_KINDS = ("silent", "progress", "decision", "blocked", "final")
_ACTIONS = {
    "notify": (
        "标记领队汇报",
        "Choose how to deliver this background turn's final answer. No immediate send. "
        "Use the same goal ID across all tasks for one user request and the same key "
        "for the same unresolved question, blocker or milestone, even when reworded.",
        JsonSchemaObject(
            properties={
                "kind": {"type": "string", "enum": list(_NOTICE_KINDS)},
                "goal": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{1,64}$",
                    "description": "Stable user goal ID. Use the first task ID for this goal.",
                },
                "key": {
                    "type": "string",
                    "pattern": "^[A-Za-z0-9_-]{1,64}$",
                    "description": "Stable issue or milestone ID, distinct for new facts.",
                },
            },
            required=("kind", "goal"),
        ),
    ),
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
        "List tasks, follow-up actions, recent events and unbound sessions. "
        "Pass task_id for the original assignment.",
        JsonSchemaObject(properties={"task_id": _TASK_ID}),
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
        "Start independent work or a context handoff. Otherwise use lead_message, "
        "even for completed tasks. Omit target to create a session.",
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
                    "description": "Unbound ID from lead_status.sessions only.",
                },
                "new_reason": {
                    "type": "string",
                    "description": "Why independent? Required after first task unless handing off.",
                },
                "continue_from": {
                    **_TASK_ID,
                    "description": "If can_handoff, wait for this task and inherit its report.",
                },
                "deps": {"type": "array", "items": _TASK_ID},
            },
            required=("task_id", "title"),
        ),
    ),
    "message": (
        "转达消息",
        "Continue a queued, running or completed task in the same session. "
        "Send only what changed. Running members receive it after the current turn.",
        JsonSchemaObject(
            properties={"task_id": _TASK_ID, "text": {"type": "string"}},
            required=("task_id", "text"),
        ),
    ),
    "cancel": ("取消任务", "Cancel one task by ID on user request.", _TASK),
    "retry": ("重试任务", "Retry an existing task without creating another session.", _TASK),
}


def _sessions(
    session: SessionStore, actor: str, tasks: JsonValue, store: LeadStore
) -> list[JsonValue]:
    assert isinstance(tasks, list)
    reserved = {str(row["session_id"]): row for row in tasks if isinstance(row, dict)}
    remaining = {sid: row for sid, row in reserved.items() if not row["continued_by"]}
    rows: list[JsonValue] = []
    for target in SessionIndex(session.backend).members():
        header = target.header
        if header is None or header.id == actor:
            continue
        if task := reserved.get(header.id):
            if header.id in remaining and task["session_path"] == str(target.path):
                del remaining[header.id]
                task.update(store.worker_context(task, target))
            continue
        title = title_from_entries(target.entries())
        rows.append({"id": header.id, "title": title.text if title else None})
        if len(rows) == 50:
            break
    for task in remaining.values():
        task.update(store.worker_context(task))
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
        if self._action == "notify":
            item = dispatch.get()
            if (
                not item
                or not item.report
                or not item.mail
                or item.session_id != actor
                or store.leader_id != actor
            ):
                raise ValueError("仅能在处理成员回报时标记汇报")
            kind, goal, key = params.get("kind"), params.get("goal"), params.get("key", "")
            if not isinstance(kind, str) or kind not in _NOTICE_KINDS:
                raise ValueError("无效的汇报类型")
            if not isinstance(goal, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", goal):
                raise ValueError("无效的目标编号")
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{0,64}", key):
                raise ValueError("无效的汇报编号")
            item.notice.kind, item.notice.goal, item.notice.key = kind, goal, key
            return {"kind": kind, "goal": goal, "key": key}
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
        key = params.get("task_id")
        if self.read_only:
            data = store.snapshot(event_limit=5)
            if data["leader_id"] != actor:
                raise ValueError("当前会话已不是工作区领队")
            if key is None:
                data["sessions"] = _sessions(self._session, actor, data["tasks"], store)
        else:
            data = store.command(
                actor,
                {**params, "action": self._action},
                require_new_reason=self._action == "assign",
            )
        # 普通派工只回传本次任务。完整说明按需读取, 避免每次把历史任务重新送入上下文。
        data.pop("leader_path", None)
        if key is not None:
            data.pop("events", None)
        data.pop("next_before", None)
        tasks = data["tasks"]
        assert isinstance(tasks, list)
        selected: list[JsonValue] = []
        for task in tasks:
            if not isinstance(task, dict) or (key is not None and task["id"] != key):
                continue
            if self.read_only and key is not None and not task["continued_by"]:
                task.update(store.worker_context(task))
            if not self.read_only or key is None:
                task.pop("title", None)
            task.pop("session_path", None)
            if not task.get("continued_by") or task["status"] != "completed":
                task["followup"] = followup_action(str(task["status"]), task.get("gate_id"))
            selected.append(
                {k: v for k, v in task.items() if v or k in ("attempts", "can_handoff")}
            )
        if self.read_only and key is not None and not selected:
            raise ValueError("找不到团队任务")
        data["tasks"] = selected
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
