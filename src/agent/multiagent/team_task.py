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
        "批量建立或调整会话计划, 不执行。每项用稳定 id, 新项必填 subject。"
        "用 parent_id 拆分目标, deps 仅用于叶节点执行顺序。分组状态由子项汇总。"
        "修改待办只传 id、expected_revision 和变更字段, 其余保留。整批校验通过后一起保存。"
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
                        "subject": {"type": "string", "description": "目标或可交付成果"},
                        "description": {"type": "string", "description": "执行说明与边界"},
                        "acceptance": {"type": "string", "description": "可验证的验收标准"},
                        "parent_id": {
                            "type": ["string", "null"],
                            "description": "上级目标 id, null 为根",
                        },
                        "deps": {"type": "array", "items": {"type": "string"}},
                        "weight": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 1000000,
                            "description": "同级权重, 默认 1",
                        },
                        "priority": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 3,
                            "description": "0 最高, 默认 2",
                        },
                        "blocked_reason": {
                            "type": ["string", "null"],
                            "description": "待办阻塞原因, null 解除",
                        },
                        "write_scopes": {"type": "array", "items": {"type": "string"}},
                        "expected_revision": {"type": "integer", "minimum": 1},
                        "remove": {"type": "boolean", "description": "移除待办, 保留历史"},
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
        "在 team 任务板上新增一条 pending 任务. 任务 id 可缺省自动生成; "
        "deps 里的任务必须已存在且不构成环; write_scopes 是相对仓库根的写域前缀, "
        "只在领取时用来警告重叠."
    )
    prompt_guidelines: str | None = (
        "Create shared work items with team_task_add. Record the returned task id "
        "and revision; later calls must pass that revision."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "subject": {"type": "string", "description": "任务标题, 简短可检索"},
            "description": {"type": "string", "description": "任务详情与验收标准"},
            "task_id": {
                "type": "string",
                "description": "显式 id, 可缺省; 缺省自动生成 task-xxxxxxxx",
            },
            "deps": {
                "type": "array",
                "items": {"type": "string"},
                "description": "必须先完成的任务 id 列表",
            },
            "write_scopes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "相对仓库根的写域前缀, 只用于重叠警告",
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
        "领取一条 pending 任务. 只有依赖全部 completed 才能领; 领取后 status 变 "
        "in_progress, owner 是参数里写明的 agent 名, revision 加一. "
        "若与别的进行中任务写域重叠, 结果里带 warning."
    )
    prompt_guidelines: str | None = (
        "Claim a ready team task with team_task_claim before working on it. "
        "Pass your own agent name as owner."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "要领取的任务 id"},
            "owner": {"type": "string", "description": "领取者 agent 名, 由模型显式声明"},
            "expected_revision": {"type": "integer", "description": "任务当前 revision"},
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
        "把一条 in_progress 任务标成 completed. 只有 owner 本人能完成; "
        "owner 不匹配返回 OWNER_ONLY, revision 过期返回 STALE_REVISION."
    )
    prompt_guidelines: str | None = (
        "Complete your team task with team_task_complete when it is done."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "已完成的任务 id"},
            "owner": {"type": "string", "description": "完成者 agent 名, 必须是任务 owner"},
            "result": {"type": "string", "description": "验收结果与证据"},
            "expected_revision": {"type": "integer", "description": "任务当前 revision"},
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
        "把自己领的任务放回 pending 并清掉 owner, 让别人可以领. "
        "只有 owner 能释放; revision 过期返回 STALE_REVISION."
    )
    prompt_guidelines: str | None = (
        "Release a team task you cannot finish with team_task_release so another "
        "agent can claim it."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "要放回的任务 id"},
            "owner": {"type": "string", "description": "释放者 agent 名, 必须是任务 owner"},
            "expected_revision": {"type": "integer", "description": "任务当前 revision"},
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
        "把一条 completed 任务重开成 pending 并清掉 owner, 方便重新领取. 墓碑 retired 不能重开."
    )
    prompt_guidelines: str | None = (
        "Reopen a completed team task with team_task_reopen only when more work is needed."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "要重开的任务 id"},
            "expected_revision": {"type": "integer", "description": "任务当前 revision"},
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
        "由 lead 把任务指派给另一个 agent. by 必须是调用者自己的 agent 名, "
        "只有 lead 会被接受; pending 任务的依赖必须已完成; 指派后 status 变 in_progress."
    )
    prompt_guidelines: str | None = (
        "Only the lead reassigns team tasks; pass by=lead and the new owner explicitly."
    )
    read_only = False
    category: ToolCategory = "write"
    parameters = JsonSchemaObject(
        properties={
            "task_id": {"type": "string", "description": "要重派的任务 id"},
            "owner": {"type": "string", "description": "新的 owner agent 名"},
            "by": {
                "type": "string",
                "description": "发起重派的 agent 名, 只有 lead 被接受",
            },
            "expected_revision": {"type": "integer", "description": "任务当前 revision"},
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
        "列出任务板上的任务快照, 按登记顺序; 默认不含墓碑. "
        "可按 status 与 owner 过滤, include_retired 为真时列墓碑."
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
                "description": "只看这个状态的任务",
            },
            "owner": {"type": "string", "description": "只看这个 agent 名下的任务"},
            "include_retired": {"type": "boolean", "description": "是否列出已删除的墓碑"},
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
