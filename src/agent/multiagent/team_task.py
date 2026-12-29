"""team 任务板工具. 工具: plan, add, claim, complete, release, reopen, reassign, list.

执行面只认一个结构协议, 真实任务板由调用方注入; 本模块只按形状调用,
不导入任务板实现.

owner 身份由参数显式传. 当前 ToolContext 里没有 agent 名, 任务板无法从上下文
推出"我是谁", 所以 claim/complete/release/reassign 的 owner 以及 reassign 的 by
都必须由模型在参数里写明; 任务板只信这个声明, 不做认证. 重派只有 lead 被接受.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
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

# 任务状态. 与 agent.team 的 TeamTaskStatus 形状相同, 靠结构对上, 不直接导入.
type TeamTaskStatus = Literal["pending", "in_progress", "completed", "retired"]

# 根代理保留名. 与 agent.agents 的 LEAD_NAME 同值, 只用于重派的自述默认值.
_LEAD_NAME = "lead"


class TeamTaskShape(Protocol):
    """工具需要的任务快照形状. 实现由 agent.team.TeamTask 提供."""

    @property
    def id(self) -> str: ...

    @property
    def subject(self) -> str: ...

    @property
    def status(self) -> TeamTaskStatus: ...

    @property
    def owner(self) -> str | None: ...

    def to_payload(self) -> dict[str, JsonValue]: ...

    @property
    def revision(self) -> int: ...


class TeamClaimShape(Protocol):
    """工具需要的领取结果形状. 实现由 agent.team.TeamClaim 提供."""

    @property
    def task(self) -> TeamTaskShape: ...

    @property
    def overlaps(self) -> tuple[str, ...]: ...


class TeamBoardPort(Protocol):
    """任务板工具需要的板子形状. 实现由调用方注入."""

    def refresh(self) -> bool: ...

    def plan(self, rows: Sequence[dict[str, JsonValue]]) -> Sequence[TeamTaskShape]: ...

    @property
    def queued(self) -> dict[str, str]: ...

    def add(
        self,
        *,
        subject: str,
        description: str = "",
        deps: Sequence[str] = (),
        write_scopes: Sequence[str] = (),
        task_id: str | None = None,
    ) -> TeamTaskShape: ...

    def claim(self, *, task_id: str, owner: str, expected_revision: int) -> TeamClaimShape: ...

    def complete(
        self, *, task_id: str, owner: str, expected_revision: int, result: str | None = None
    ) -> TeamTaskShape: ...

    def release(self, *, task_id: str, owner: str, expected_revision: int) -> TeamTaskShape: ...

    def reopen(self, *, task_id: str, expected_revision: int) -> TeamTaskShape: ...

    def reassign(
        self,
        *,
        task_id: str,
        owner: str,
        expected_revision: int,
        by: str = _LEAD_NAME,
    ) -> TeamTaskShape: ...

    def list(
        self,
        *,
        status: TeamTaskStatus | None = None,
        owner: str | None = None,
        include_retired: bool = False,
    ) -> Sequence[TeamTaskShape]: ...


class _TeamTool:
    """任务板工具的共用部分: 参数归一化与结果渲染. 子类只给声明与执行."""

    name: str
    label: str
    description: str
    parameters: JsonSchemaObject
    read_only: bool
    category: ToolCategory
    constrained_sampling: ConstrainedSampling | None = None
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None

    def __init__(self, board: TeamBoardPort) -> None:
        self.board = board

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError(f"{self.name} 参数必须是对象")
        return cast("dict[str, JsonValue]", args)


class TeamPlanTool(_TeamTool):
    def __init__(
        self,
        board: TeamBoardPort,
        guard: Callable[[list[dict[str, JsonValue]]], None] | None = None,
    ) -> None:
        super().__init__(board)
        self.guard = guard

    name = "team_plan"
    label = "编排计划"
    description = (
        "Batch create or adjust the session plan without executing it. Each item uses a "
        "stable id; new items require subject. Use parent_id to split goals and deps only "
        "for leaf execution order. Group status is aggregated from its children. To change "
        "a todo, pass only id, expected_revision, and the changed fields; everything else "
        "is preserved. The batch is validated and saved together."
    )
    prompt_guidelines: str | None = (
        "For multi-step work use team_plan before execution. Give each leaf an acceptance check. "
        "Use team_task_list to resume the plan. Claim and complete existing leaves with their "
        "current revision, and record evidence in result. Never claim a group."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "tasks": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["id"],
                    "additionalProperties": False,
                    "properties": {
                        "id": {"type": "string"},
                        "subject": {"type": "string", "description": "Goal or deliverable"},
                        "description": {
                            "type": "string",
                            "description": "Execution notes and boundaries",
                        },
                        "acceptance": {
                            "type": "string",
                            "description": "Verifiable acceptance criteria",
                        },
                        "parent_id": {
                            "type": ["string", "null"],
                            "description": "Parent goal id; null means root",
                        },
                        "deps": {"type": "array", "items": {"type": "string"}},
                        "weight": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 1000000,
                            "description": "Sibling weight, default 1",
                        },
                        "priority": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 3,
                            "description": "0 is highest, default 2",
                        },
                        "blocked_reason": {
                            "type": ["string", "null"],
                            "description": "Reason the todo is blocked; null clears it",
                        },
                        "write_scopes": {"type": "array", "items": {"type": "string"}},
                        "expected_revision": {"type": "integer", "minimum": 1},
                        "remove": {
                            "type": "boolean",
                            "description": "Remove the todo but keep its history",
                        },
                    },
                },
            }
        },
        required=("tasks",),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        raw = params.get("tasks")
        if not isinstance(raw, list) or not all(isinstance(row, dict) for row in raw):
            return make_result("tasks 需要对象数组", is_error=True)
        try:
            rows = cast("list[dict[str, JsonValue]]", raw)
            if self.guard:
                self.guard(rows)
            tasks = self.board.plan(rows)
        except Exception as error:
            return _failure(error)
        return make_result(
            "已保存计划, 未执行。\n" + "\n".join(_describe(task) for task in tasks),
            structured_content={"tasks": [task.to_payload() for task in tasks]},
        )


class TeamTaskAddTool(_TeamTool):
    """新增任务. id 可缺省; 依赖的任务必须先存在."""

    name = "team_task_add"
    label = "team_task_add"
    description = (
        "Add a pending task to the team board. The task id may be omitted to auto-generate; "
        "deps must refer to existing tasks and form no cycle; write_scopes are write-scope "
        "prefixes relative to the repository root, used only to warn about overlap when claiming."
    )
    prompt_guidelines: str | None = (
        "Create shared work items with team_task_add. Record the returned task id "
        "and revision; later calls must pass that revision."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "subject": {"type": "string", "description": "Task title, short and searchable"},
            "description": {
                "type": "string",
                "description": "Task details and acceptance criteria",
            },
            "task_id": {
                "type": "string",
                "description": (
                    "Explicit id, optional; auto-generated as task-xxxxxxxx when omitted"
                ),
            },
            "deps": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Task ids that must be completed first",
            },
            "write_scopes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Write-scope prefixes relative to the repository root, "
                "used only for overlap warnings",
            },
        },
        required=("subject",),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            task = self.board.add(
                subject=_required_text(params, "subject"),
                description=_optional_text(params, "description") or "",
                deps=_string_tuple(params, "deps"),
                write_scopes=_string_tuple(params, "write_scopes"),
                task_id=_optional_text(params, "task_id"),
            )
        except Exception as error:  # 任务板拒绝与参数形状错误都转成错误结果
            return _failure(error)
        return _task_result("added", task)


class TeamTaskClaimTool(_TeamTool):
    """领取任务. 依赖没完成或已被别人领走就拒绝."""

    name = "team_task_claim"
    label = "team_task_claim"
    description = (
        "Claim a pending task. Only claim when all dependencies are completed; after "
        "claiming, status becomes in_progress, owner is the agent name given in the "
        "parameters, and revision increments. If its write scope overlaps another "
        "in_progress task, the result includes a warning."
    )
    prompt_guidelines: str | None = (
        "Claim a ready team task with team_task_claim before working on it. "
        "Pass your own agent name as owner."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "Task id to claim"},
            "owner": {
                "type": "string",
                "description": "Claiming agent name, explicitly declared by the model",
            },
            "expected_revision": {
                "type": "integer",
                "description": "Current task revision",
            },
        },
        required=("task_id", "owner", "expected_revision"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            claim = self.board.claim(
                task_id=_required_text(params, "task_id"),
                owner=_required_text(params, "owner"),
                expected_revision=_required_revision(params),
            )
        except Exception as error:
            return _failure(error)
        text = f"claimed {_describe(claim.task)}"
        if claim.overlaps:
            text += f"\nwarning: write_scopes 与 {', '.join(claim.overlaps)} 重叠"
        structured = claim.task.to_payload()
        structured["overlaps"] = cast("JsonValue", list(claim.overlaps))
        return make_result(text, structured_content=structured)


class TeamTaskCompleteTool(_TeamTool):
    """完成自己领的任务. 只有 owner 能完成."""

    name = "team_task_complete"
    label = "team_task_complete"
    description = (
        "Mark an in_progress task as completed. Only the owner can complete it; an owner "
        "mismatch returns OWNER_ONLY and a stale revision returns STALE_REVISION."
    )
    prompt_guidelines: str | None = (
        "Complete your team task with team_task_complete when it is done."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "Task id to complete"},
            "owner": {
                "type": "string",
                "description": "Completing agent name, must be the task owner",
            },
            "result": {"type": "string", "description": "Acceptance result and evidence"},
            "expected_revision": {
                "type": "integer",
                "description": "Current task revision",
            },
        },
        required=("task_id", "owner", "expected_revision"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            task = self.board.complete(
                result=_optional_text(params, "result"),
                task_id=_required_text(params, "task_id"),
                owner=_required_text(params, "owner"),
                expected_revision=_required_revision(params),
            )
        except Exception as error:
            return _failure(error)
        return _task_result("completed", task)


class TeamTaskReleaseTool(_TeamTool):
    """放回未领任务. 只有 owner 能释放."""

    name = "team_task_release"
    label = "team_task_release"
    description = (
        "Return a task you claimed to pending and clear owner so another agent can claim "
        "it. Only the owner can release it; a stale revision returns STALE_REVISION."
    )
    prompt_guidelines: str | None = (
        "Release a team task you cannot finish with team_task_release so another "
        "agent can claim it."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "Task id to release"},
            "owner": {
                "type": "string",
                "description": "Releasing agent name, must be the task owner",
            },
            "expected_revision": {
                "type": "integer",
                "description": "Current task revision",
            },
        },
        required=("task_id", "owner", "expected_revision"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            task = self.board.release(
                task_id=_required_text(params, "task_id"),
                owner=_required_text(params, "owner"),
                expected_revision=_required_revision(params),
            )
        except Exception as error:
            return _failure(error)
        return _task_result("released", task)


class TeamTaskReopenTool(_TeamTool):
    """重开已完成的任务."""

    name = "team_task_reopen"
    label = "team_task_reopen"
    description = (
        "Reopen a completed task to pending and clear owner so it can be claimed again. "
        "A retired tombstone cannot be reopened."
    )
    prompt_guidelines: str | None = (
        "Reopen a completed team task with team_task_reopen only when more work is needed."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "Task id to reopen"},
            "expected_revision": {
                "type": "integer",
                "description": "Current task revision",
            },
        },
        required=("task_id", "expected_revision"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            task = self.board.reopen(
                task_id=_required_text(params, "task_id"),
                expected_revision=_required_revision(params),
            )
        except Exception as error:
            return _failure(error)
        return _task_result("reopened", task)


class TeamTaskReassignTool(_TeamTool):
    """由 lead 重派任务."""

    name = "team_task_reassign"
    label = "team_task_reassign"
    description = (
        "Reassign a task to another agent as the lead. by must be the caller's own agent "
        "name and only lead is accepted; a pending task's dependencies must be completed; "
        "after reassignment status becomes in_progress."
    )
    prompt_guidelines: str | None = (
        "Only the lead reassigns team tasks; pass by=lead and the new owner explicitly."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "Task id to reassign"},
            "owner": {"type": "string", "description": "New owner agent name"},
            "by": {
                "type": "string",
                "description": "Agent name initiating the reassignment; only lead is accepted",
            },
            "expected_revision": {
                "type": "integer",
                "description": "Current task revision",
            },
        },
        required=("task_id", "owner", "by", "expected_revision"),
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            task = self.board.reassign(
                task_id=_required_text(params, "task_id"),
                owner=_required_text(params, "owner"),
                expected_revision=_required_revision(params),
                by=_required_text(params, "by"),
            )
        except Exception as error:
            return _failure(error)
        return _task_result("reassigned", task)


class TeamTaskListTool(_TeamTool):
    """查看任务板. 只读, 可并行."""

    name = "team_task_list"
    label = "team_task_list"
    description = (
        "List task board snapshots in registration order, excluding tombstones by default. "
        "Filter by status and owner; include_retired lists tombstones when true."
    )
    prompt_guidelines: str | None = (
        "List the team board with team_task_list to find ready tasks and current revisions."
    )
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    category: ToolCategory = "read"
    parameters = JsonSchemaObject(
        properties={
            "status": {
                "type": "string",
                "enum": ["pending", "in_progress", "completed", "retired"],
                "description": "Only tasks in this status",
            },
            "owner": {"type": "string", "description": "Only tasks owned by this agent name"},
            "include_retired": {
                "type": "boolean",
                "description": "Whether to include removed tombstones",
            },
        }
    )

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        try:
            self.board.refresh()
            tasks = self.board.list(
                status=_optional_status(params.get("status")),
                owner=_optional_text(params, "owner"),
                include_retired=_bool_or(params, "include_retired", False),
            )
        except Exception as error:
            return _failure(error)
        lines = [
            f"- {_describe(task)}"
            + (f" queued_for={self.board.queued[task.id]}" if task.id in self.board.queued else "")
            for task in tasks
        ]
        text = "\n".join(lines) if lines else "(没有任务)"
        structured: dict[str, JsonValue] = {
            "count": len(tasks),
            "tasks": [
                {**task.to_payload(), "queued_for": self.board.queued.get(task.id)}
                for task in tasks
            ],
        }
        return make_result(text, structured_content=structured)


def _failure(error: Exception) -> ToolResult:
    return make_result(str(error), is_error=True)


def _task_result(verb: str, task: TeamTaskShape) -> ToolResult:
    return make_result(f"{verb} {_describe(task)}", structured_content=task.to_payload())


def _describe(task: TeamTaskShape) -> str:
    owner = task.owner if task.owner is not None else "-"
    fields = task.to_payload()
    text = f"{task.id} status={task.status} owner={owner} revision={task.revision}"
    for key in (
        "subject",
        "parent_id",
        "deps",
        "weight",
        "priority",
        "description",
        "acceptance",
        "blocked_reason",
        "result",
        "attempts",
        "failure",
        "write_scopes",
    ):
        if (key == "weight" and fields[key] == 1) or (key == "priority" and fields[key] == 2):
            continue
        if fields.get(key) or key == "priority":
            text += f" {key}={fields[key]}"
    return text


def _required_text(params: dict[str, JsonValue], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空字符串")
    return value.strip()


def _optional_text(params: dict[str, JsonValue], key: str) -> str | None:
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空字符串")
    return value.strip()


def _required_revision(params: dict[str, JsonValue]) -> int:
    value = params.get("expected_revision")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("expected_revision 必须是从 1 起的整数")
    return value


def _string_tuple(params: dict[str, JsonValue], key: str) -> tuple[str, ...]:
    value = params.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"{key} 必须是字符串列表")
    items: list[str] = []
    for raw in cast("list[JsonValue]", value):
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{key} 的每一项都必须是非空字符串")
        items.append(raw.strip())
    return tuple(items)


def _bool_or(params: dict[str, JsonValue], key: str, default: bool) -> bool:
    value = params.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{key} 必须是布尔值")
    return value


def _optional_status(value: JsonValue) -> TeamTaskStatus | None:
    match value:
        case None:
            return None
        case "pending" | "in_progress" | "completed" | "retired":
            return value
        case _:
            raise ValueError("status 只能是 pending, in_progress, completed 或 retired")


__all__ = (
    "TeamBoardPort",
    "TeamClaimShape",
    "TeamTaskAddTool",
    "TeamTaskClaimTool",
    "TeamTaskCompleteTool",
    "TeamTaskListTool",
    "TeamTaskReassignTool",
    "TeamTaskReleaseTool",
    "TeamTaskReopenTool",
    "TeamTaskShape",
)
