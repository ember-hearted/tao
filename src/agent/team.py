"""team 任务板: 任务快照, 协作规则, 事件持久化与冷重载.

任务板是根会话里的一份共享计划. 一条任务有 id, 标题, 详情, 状态, owner,
依赖, 写域与 revision; 状态在 pending/in_progress/completed/retired 之间走.

规则:
- 默认关闭; 只有 enabled=True 的板子接受写操作, 关闭时一律拒绝.
- 领取只允许 pending 且依赖全部 completed 的任务, 离完成最近的一步先走.
- 每条变更都带 expected_revision; 版本对不上返回 STALE_REVISION, 不覆盖别人的改动.
- 只有 owner 能完成自己的任务; 重派只有根代理 lead 能做; 写域重叠只做警告.
- 依赖必须已存在且不能成环; 依赖还没完成的任务不能领取.
- 删除是墓碑: 任务标 retired 留在板子上, revision 继续加, 不占任务数上限.
- 板子最多 max_tasks 条非墓碑任务.

持久化: 每次变更在 root 会话追加一条 log-only `team/task` 事件, 载荷是任务
全量快照加 op, 计划变更用 op=plan 的 tasks 数组原子记录一批快照.
事件占 seq, 不进条目树, 不移动叶子. 冷重载时按事件顺序重放,
同一 id 以后写为准; 依赖缺失或成环的日志拒绝恢复. 事件名字在 entry.py 的
EVENT_TYPES 里登记.

工具在 agent/multiagent/team_task.py, 只按结构协议调用本模块, 不导入本模块实现.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from typing import Literal, Self, cast

from ai.message import JsonValue

from .agents import LEAD_NAME
from .entry import Event
from .session import SessionStore
from .task_store import TaskBackend, TaskConflict, TaskSnapshot

# 一个板子容纳的非墓碑任务上限. 墓碑不占名额, 删掉旧任务才能腾位置.
MAX_TASKS = 256

# 任务状态. retired 是墓碑, 只由 delete 产生, 不能回到别的状态.
type TeamTaskStatus = Literal["pending", "in_progress", "completed", "retired"]
# 拒绝原因码. 工具与测试靠它区分规则, 不解析文案.
type TeamErrorReason = Literal[
    "DISABLED",
    "NOT_FOUND",
    "DUPLICATE_ID",
    "STALE_REVISION",
    "WRONG_STATUS",
    "OWNER_ONLY",
    "LEAD_ONLY",
    "DEP_NOT_COMPLETED",
    "DEP_CYCLE",
    "BOARD_FULL",
    "BAD_PAYLOAD",
]
# 一次变更的操作名, 只写进事件的 op 字段供审计, 不参与重放.
type TeamEventOp = Literal[
    "add",
    "claim",
    "complete",
    "release",
    "reopen",
    "reassign",
    "delete",
]


class TeamBoardError(Exception):
    """任务板规则拒绝. 一律带原因码与任务 id, 不吞."""

    def __init__(self, reason: TeamErrorReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason

    def __str__(self) -> str:
        """文案前带原因码, 日志与工具结果都能直接看到为什么被拒."""
        return f"{self.reason}: {super().__str__()}"


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskFailure:
    kind: Literal["rate_limit", "failed", "cancelled"]
    reason: str
    worker: str
    provider: str
    model: str
    retry_at: int | None = None

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "worker": self.worker,
            "provider": self.provider,
            "model": self.model,
            "retry_at": self.retry_at,
        }

    @classmethod
    def parse(cls, raw: JsonValue) -> Self | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("failure 需要对象")
        kind = raw.get("kind")
        if not isinstance(kind, str) or (
            kind != "rate_limit" and kind != "cancelled" and kind != "failed"
        ):
            raise ValueError("未知失败类型")
        return cls(
            kind=kind,
            reason=_payload_str(raw, "reason"),
            worker=_payload_str(raw, "worker"),
            provider=_payload_str(raw, "provider"),
            model=_payload_str(raw, "model"),
            retry_at=_payload_int(raw, "retry_at") if raw.get("retry_at") is not None else None,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TeamTask:
    """一条任务的完整快照. revision 每次变更加一, 用作比较交换的版本号."""

    id: str
    subject: str
    description: str
    status: TeamTaskStatus
    owner: str | None
    deps: tuple[str, ...]
    write_scopes: tuple[str, ...]
    revision: int
    parent_id: str | None = None
    weight: int = 1
    priority: int = 2
    acceptance: str = ""
    blocked_reason: str | None = None
    result: str | None = None
    attempts: int = 0
    failure: TaskFailure | None = None

    @property
    def instructions(self) -> str:
        detail = self.subject
        if self.description:
            detail = (
                self.description
                if self.description.startswith(self.subject)
                else f"{self.subject}\n{self.description}"
            )
        if self.write_scopes:
            detail += f"\nWrite scope: {', '.join(self.write_scopes)}"
        if self.acceptance:
            detail += f"\nAcceptance criteria: {self.acceptance}"
        return detail

    def to_payload(self) -> dict[str, JsonValue]:
        """转成事件载荷字段. 不含 op, 那由事件单独补."""
        return {
            "id": self.id,
            "subject": self.subject,
            "description": self.description,
            "status": self.status,
            "owner": self.owner,
            "deps": cast(JsonValue, list(self.deps)),
            "write_scopes": cast(JsonValue, list(self.write_scopes)),
            "revision": self.revision,
            "parent_id": self.parent_id,
            "weight": self.weight,
            "priority": self.priority,
            "acceptance": self.acceptance,
            "blocked_reason": self.blocked_reason,
            "result": self.result,
            "attempts": self.attempts,
            "failure": self.failure.to_payload() if self.failure else None,
        }

    @classmethod
    def from_payload(cls, data: dict[str, JsonValue]) -> Self:
        """从事件载荷解出任务快照. 载荷只信任这一处入口, 形状不对就报错."""
        weight = _payload_int(data, "weight") if "weight" in data else 1
        priority = _payload_int(data, "priority") if "priority" in data else 2
        if not 1 <= weight <= 1000000 or not 0 <= priority <= 3:
            raise ValueError("weight 需要 1 至 1000000 的整数, priority 需要 0 至 3 的整数")
        attempts = _payload_int(data, "attempts") if "attempts" in data else 0
        if attempts < 0:
            raise ValueError("attempts 不能为负数")
        return cls(
            attempts=attempts,
            failure=TaskFailure.parse(data.get("failure")),
            weight=weight,
            priority=priority,
            parent_id=_payload_optional_str(data, "parent_id"),
            acceptance=_payload_str(data, "acceptance") if "acceptance" in data else "",
            blocked_reason=_payload_optional_str(data, "blocked_reason"),
            result=_payload_optional_str(data, "result"),
            id=_payload_str(data, "id"),
            subject=_payload_str(data, "subject"),
            description=_payload_str(data, "description"),
            status=_payload_status(data.get("status")),
            owner=_payload_optional_str(data, "owner"),
            deps=_payload_str_tuple(data, "deps"),
            write_scopes=_payload_str_tuple(data, "write_scopes"),
            revision=_payload_int(data, "revision"),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TeamClaim:
    """一次领取的结果: 领到的任务与写域重叠警告的其它任务 id."""

    task: TeamTask
    overlaps: tuple[str, ...] = ()


def _project(tasks: dict[str, TeamTask]) -> tuple[dict[str, TeamTask], set[str]]:
    """父节点等待子项, 叶节点等待显式依赖。两类边合在一起也不能成环。"""
    children: dict[str, list[str]] = {}
    graph = TopologicalSorter[str]()
    for task in tasks.values():
        if task.status == "retired":
            continue
        graph.add(task.id, *task.deps)
        if task.parent_id is not None:
            parent = tasks.get(task.parent_id)
            if parent is None or parent.status == "retired":
                raise TeamBoardError("BAD_PAYLOAD", f"无效的父任务: {task.parent_id}")
            children.setdefault(parent.id, []).append(task.id)
            graph.add(parent.id, task.id)
    view = tasks.copy()
    try:
        for ident in graph.static_order():
            if ident not in children:
                continue
            group = tasks[ident]
            if group.status != "pending" or group.deps or group.blocked_reason:
                raise TeamBoardError("WRONG_STATUS", f"{ident} 是分组, 不能执行、阻塞或指定依赖")
            states = {view[key].status for key in children[ident]}
            if states == {"completed"}:
                view[ident] = replace(group, status="completed")
            elif states != {"pending"}:
                view[ident] = replace(group, status="in_progress")
    except CycleError as error:
        raise TeamBoardError("DEP_CYCLE", f"任务层级或依赖成环: {error.args[1]}") from error
    return view, set(children)


_PLAN_FIELDS = {
    "id",
    "subject",
    "description",
    "acceptance",
    "parent_id",
    "weight",
    "priority",
    "blocked_reason",
    "deps",
    "write_scopes",
    "expected_revision",
    "remove",
}


def _edit(row: dict[str, JsonValue], old: TeamTask | None) -> TeamTask:
    if unknown := row.keys() - _PLAN_FIELDS:
        raise ValueError(f"未知计划字段: {sorted(unknown)}")
    ident = _required_text(_payload_str(row, "id"), "id")
    if old is None:
        if "expected_revision" in row:
            raise TeamBoardError("NOT_FOUND", f"没有这个任务: {ident}")
        old = TeamTask(
            id=ident,
            subject="",
            description="",
            status="pending",
            owner=None,
            deps=(),
            write_scopes=(),
            revision=0,
        )
    else:
        if "expected_revision" not in row:
            raise TeamBoardError("DUPLICATE_ID", f"{ident} 已存在, 修改时请传 expected_revision")
        if _payload_int(row, "expected_revision") != old.revision:
            raise TeamBoardError("STALE_REVISION", f"{ident} 当前版本是 {old.revision}")
        if old.status != "pending":
            raise TeamBoardError("WRONG_STATUS", f"{ident} 只能调整尚未执行的任务")
    if "remove" in row:
        if not isinstance(row["remove"], bool):
            raise ValueError("remove 需要布尔值")
        if row["remove"]:
            if not old.revision or row.keys() - {"id", "expected_revision", "remove"}:
                raise ValueError("移除已有计划项只需 id、expected_revision 和 remove")
            return replace(old, status="retired", revision=old.revision + 1)
    task = TeamTask.from_payload({**old.to_payload(), **row})
    return replace(
        task,
        id=ident,
        subject=_required_text(task.subject, "subject"),
        parent_id=_required_text(task.parent_id, "parent_id")
        if task.parent_id is not None
        else None,
        blocked_reason=(task.blocked_reason or "").strip() or None,
        deps=_unique(task.deps, "deps"),
        write_scopes=_unique(task.write_scopes, "write_scopes"),
        revision=old.revision + 1,
    )


class TeamBoard:
    """任务板. 默认关闭, 显式 enabled=True 才接受写操作.

    持久会话优先读任务快照, 快照失效时从事件恢复。每次变更在版本校验通过后
    提交一条 `team/task` 事件, 再替换内存状态。
    """

    def __init__(
        self,
        *,
        session: SessionStore | None = None,
        enabled: bool = False,
        max_tasks: int = MAX_TASKS,
    ) -> None:
        if max_tasks < 1:
            raise ValueError(f"max_tasks 必须为正整数: {max_tasks}")
        self._session = session
        self._enabled = enabled
        self._max_tasks = max_tasks
        self._tasks: dict[str, TeamTask] = {}
        self._view: dict[str, TeamTask] = {}
        self._groups: set[str] = set()
        self._planned: set[str] = set()
        self._cooldowns: dict[tuple[str, str], int] = {}
        self._history: deque[dict[str, JsonValue]] = deque(maxlen=100)
        self.queued: dict[str, str] = {}
        self._revision = 0
        self._identity: str | None = None
        self.on_change: Callable[[], None] | None = None
        if session is not None:
            if isinstance(session.backend, TaskBackend):
                self.refresh(initial=True)
            else:
                self._replay(session.events())

    @property
    def revision(self) -> int:
        return self._revision

    def _snapshot(self, session_id: str) -> TaskSnapshot:
        return TaskSnapshot(
            session_id,
            self._revision,
            {
                "tasks": [task.to_payload() for task in self._tasks.values()],
                "planned": list[JsonValue](sorted(self._planned)),
                "history": list(self._history),
                "cooldowns": [[p, m, until] for (p, m), until in self._cooldowns.items()],
            },
        )

    @staticmethod
    def _rebuild(session_id: str, events: list[Event]) -> TaskSnapshot:
        return TeamBoard.recover(events)._snapshot(session_id)

    def refresh(self, *, initial: bool = False) -> bool:
        """在所属事件循环中替换持久状态, 保留本进程的派发队列和回调。"""
        session = self._session
        if session is None or not isinstance(session.backend, TaskBackend):
            return False
        snapshot = session.backend.load_tasks(session.path, self._rebuild)
        if snapshot is None:
            if not self._revision:
                return False
            restored = TeamBoard()
        else:
            if (snapshot.session_id, snapshot.revision) == (self._identity, self._revision):
                return False
            data = snapshot.data
            restored = TeamBoard()
            restored._identity = snapshot.session_id
            restored._revision = snapshot.revision
            for row in cast(list[dict[str, JsonValue]], data["tasks"]):
                task = TeamTask.from_payload(row)
                restored._tasks[task.id] = task
            restored._view, restored._groups = _project(restored._tasks)
            restored._planned.update(cast(list[str], data["planned"]))
            restored._history.extend(cast(list[dict[str, JsonValue]], data["history"]))
            for provider, model, until in cast(list[tuple[str, str, int]], data["cooldowns"]):
                restored._cooldowns[provider, model] = until
        if not initial:
            session.refresh()
        self._adopt(restored)
        return True

    def _adopt(self, board: TeamBoard) -> None:
        self._identity, self._revision = board._identity, board._revision
        self._tasks, self._view, self._groups = board._tasks, board._view, board._groups
        self._planned, self._history = board._planned, board._history
        self._cooldowns = board._cooldowns
        self.changed()

    def changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "任务已更新, 发布通知失败: %s", type(exc).__name__
                )

    @classmethod
    def recover(
        cls,
        events: Sequence[Event],
        *,
        enabled: bool = False,
        max_tasks: int = MAX_TASKS,
    ) -> Self:
        """从一条日志的事件重放板子. 依赖缺失或成环的日志拒绝恢复."""
        board = cls(enabled=enabled, max_tasks=max_tasks)
        board._replay(events)
        return board

    @property
    def enabled(self) -> bool:
        """team 模式是否打开. 关闭时写操作一律拒绝, 读照常."""
        return self._enabled

    @property
    def max_tasks(self) -> int:
        """非墓碑任务数上限."""
        return self._max_tasks

    @property
    def active_count(self) -> int:
        """非墓碑任务数. 墓碑不占上限."""
        return sum(1 for task in self._tasks.values() if task.status != "retired")

    def get(self, task_id: str) -> TeamTask | None:
        """按 id 取任务快照, 含墓碑; 没有则为 None."""
        return self._view.get(task_id)

    def list(
        self,
        *,
        status: TeamTaskStatus | None = None,
        owner: str | None = None,
        include_retired: bool = False,
    ) -> list[TeamTask]:
        """按登记顺序返回任务快照. 默认不列墓碑, 可按状态与 owner 过滤."""
        result: list[TeamTask] = []
        for task in self._view.values():
            if not include_retired and task.status == "retired":
                continue
            if status is not None and task.status != status:
                continue
            if owner is not None and task.owner != owner:
                continue
            result.append(task)
        return result

    def plan(self, rows: Sequence[dict[str, JsonValue]]) -> list[TeamTask]:
        """一次修改一批计划项, 先验证整张图再追加一条事件。"""
        self._require_enabled()
        if not rows:
            raise ValueError("计划不能为空")
        changes: dict[str, TeamTask] = {}
        for row in rows:
            ident = _payload_str(row, "id").strip()
            if ident in changes:
                raise TeamBoardError("DUPLICATE_ID", f"重复计划项: {ident}")
            if ident in self.queued:
                raise TeamBoardError("WRONG_STATUS", f"{ident} 正在排队")
            changes[ident] = _edit(row, self._tasks.get(ident))
        proposed = {**self._tasks, **changes}
        if sum(t.status != "retired" for t in proposed.values()) > self.max_tasks:
            raise TeamBoardError("BOARD_FULL", "任务板已满")
        for task in proposed.values():
            if task.status == "retired":
                continue
            for dep in task.deps:
                if dep not in proposed or (
                    proposed[dep].status == "retired" and (task.id in changes or dep in changes)
                ):
                    raise TeamBoardError("NOT_FOUND", f"{task.id} 依赖无效: {dep}")
        self._save(changes, proposed)
        return [self._view[key] for key in changes]

    def close_all(self) -> list[str]:
        self._require_enabled()
        if self.queued or any(t.status == "in_progress" for t in self._tasks.values()):
            raise TeamBoardError("WRONG_STATUS", "尚有排队或执行中的任务")
        changes = {
            t.id: replace(t, status="retired", owner=None, revision=t.revision + 1)
            for t in self._tasks.values()
            if t.status != "retired"
        }
        if changes:
            self._save(changes, {**self._tasks, **changes})
        return list(changes)

    def _save(
        self,
        changes: dict[str, TeamTask],
        proposed: dict[str, TeamTask],
        event: Event | None = None,
    ) -> None:
        """整批校验, 先写事件再改内存。排队和执行中的任务必须保持可执行。"""
        view, groups = _project(proposed)
        for task in proposed.values():
            if task.status != "in_progress" and task.id not in self.queued:
                continue
            if task.id in groups or any(view[d].status != "completed" for d in task.deps):
                raise TeamBoardError("WRONG_STATUS", f"{task.id} 已派发, 不能改变执行条件")
        if event is None:
            event = Event(
                type="team/task",
                seq=None,
                at="",
                id="",
                parent_id=None,
                payload={"op": "plan", "tasks": [t.to_payload() for t in changes.values()]},
            )
        staged = TeamBoard()
        staged._tasks = self._tasks
        staged._planned = self._planned.copy()
        staged._history = self._history.copy()
        staged._cooldowns = self._cooldowns.copy()

        def apply(stored: Event) -> None:
            for task in changes.values():
                staged._remember(task, stored)
            staged._tasks, staged._view, staged._groups = proposed, view, groups
            staged._revision = stored.seq or self._revision + 1

        session = self._session
        if session is not None and isinstance(session.backend, TaskBackend):

            def project(stored: Event) -> TaskSnapshot:
                header = session.header
                assert header is not None
                staged._identity = header.id
                apply(stored)
                return staged._snapshot(header.id)

            try:
                session.append_event(event, task=(self._revision, project))
            except TaskConflict as conflict:
                self.refresh()
                raise TeamBoardError(
                    "STALE_REVISION", "任务板已更新, 请按最新状态重试"
                ) from conflict
        else:
            apply(session.append_event(event) if session is not None else event)
        self._adopt(staged)

    def history(self) -> list[dict[str, JsonValue]]:
        return list(reversed(self._history))

    def _remember(self, task: TeamTask, event: Event) -> None:
        op = event.payload.get("op")
        if task.status == "retired":
            self._planned.discard(task.id)
        elif op == "plan" and task.id not in self._tasks:
            self._planned.add(task.id)
        failure = task.failure
        if failure and failure.kind == "rate_limit" and failure.retry_at:
            key = (failure.provider, failure.model)
            self._cooldowns[key] = max(self.cooldown_until(*key), failure.retry_at)
        if op == "plan":
            old = self._tasks.get(task.id)
            if task.status == "retired":
                op = "delete"
            elif old is None:
                op = "plan"
            elif old.blocked_reason != task.blocked_reason:
                op = "block" if task.blocked_reason else "unblock"
            else:
                op = "update"
        self._history.append(
            {
                "id": task.id,
                "subject": task.subject,
                "at": event.at,
                "op": op,
                "status": task.status,
                "owner": task.owner,
                "revision": task.revision,
                "blocked_reason": task.blocked_reason,
                "result": task.result,
                "attempts": task.attempts,
                "failure": failure.to_payload() if failure else None,
            }
        )

    @property
    def has_plan(self) -> bool:
        return bool(self._planned)

    def cooldown_until(self, provider: str, model: str) -> int:
        return self._cooldowns.get((provider, model), 0)

    def can_remove(self, task: TeamTask) -> bool:
        return (
            task.status in ("pending", "completed")
            and task.id not in self._groups
            and task.id not in self.queued
            and not any(task.id in other.deps for other in self.list())
        )

    def remove_leaf(self, task_id: str, expected_revision: int) -> TeamTask:
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        if not self.can_remove(task):
            raise TeamBoardError("WRONG_STATUS", "仅可移除未在执行且无依赖方的叶节点")
        return self.delete(task_id=task_id, expected_revision=expected_revision)

    def ready(self, task_id: str) -> TeamTask:
        task = self._require_task(task_id)
        if task.status != "pending" or task_id in self._groups or task_id in self.queued:
            raise TeamBoardError("WRONG_STATUS", f"{task_id} 不是可领取的待办叶节点")
        if task.failure and self.cooldown_until(task.failure.provider, task.failure.model) > int(
            time.time() * 1000
        ):
            raise TeamBoardError("WRONG_STATUS", f"{task.id} 模型限流中")
        if task.blocked_reason:
            raise TeamBoardError("WRONG_STATUS", f"{task_id} 已阻塞: {task.blocked_reason}")
        if unfinished := self._unfinished_deps(task):
            raise TeamBoardError(
                "DEP_NOT_COMPLETED", f"{task.id} 的依赖还没完成: {', '.join(unfinished)}"
            )
        return task

    def add(
        self,
        *,
        subject: str,
        description: str = "",
        deps: Sequence[str] = (),
        write_scopes: Sequence[str] = (),
        task_id: str | None = None,
    ) -> TeamTask:
        """新增一条 pending 任务. id 缺省自动生成; 依赖必须已存在且不成环."""
        self._require_enabled()
        clean_subject = _required_text(subject, "subject")
        if self.active_count >= self._max_tasks:
            raise TeamBoardError("BOARD_FULL", f"任务板已满 {self._max_tasks} 条")
        ident = _required_text(task_id, "task_id") if task_id is not None else self._fresh_id()
        if ident in self._tasks:
            raise TeamBoardError("DUPLICATE_ID", f"任务 id 已存在: {ident!r}")
        dep_ids = _unique(deps, "deps")
        for dep in dep_ids:
            if dep == ident:
                raise TeamBoardError("DEP_CYCLE", f"任务 {ident!r} 依赖了自己")
            if dep not in self._tasks:
                raise TeamBoardError("NOT_FOUND", f"依赖的任务不存在: {dep!r}")
        task = TeamTask(
            id=ident,
            subject=clean_subject,
            description=description,
            status="pending",
            owner=None,
            deps=dep_ids,
            write_scopes=_unique(write_scopes, "write_scopes"),
            revision=1,
        )
        self._commit(task, "add")
        return task

    def claim(
        self, *, task_id: str, owner: str | Callable[[], str], expected_revision: int
    ) -> TeamClaim:
        """领取待办叶节点。动态 owner 在任务板版本冲突后按最新状态重新解析。"""
        self._require_enabled()
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        self.ready(task_id)
        claimed = replace(
            task,
            status="in_progress",
            attempts=task.attempts + 1,
            failure=None,
            owner=_required_text(owner() if callable(owner) else owner, "owner"),
            revision=task.revision + 1,
        )
        claimed = self._commit(claimed, "claim", choose_owner=owner if callable(owner) else None)
        return TeamClaim(task=claimed, overlaps=self._scope_overlaps(claimed))

    def complete(
        self, *, task_id: str, owner: str, expected_revision: int, result: str | None = None
    ) -> TeamTask:
        """完成一条自己领的任务. 只有 owner 能完成."""
        self._require_enabled()
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        if task.status != "in_progress":
            raise TeamBoardError(
                "WRONG_STATUS", f"任务 {task.id} 是 {task.status}, 只有 in_progress 能完成"
            )
        assigned = _required_text(owner, "owner")
        if task.owner != assigned:
            raise TeamBoardError(
                "OWNER_ONLY", f"任务 {task.id} 的 owner 是 {task.owner!r}, 只有 owner 能完成"
            )
        done = replace(task, status="completed", result=result, revision=task.revision + 1)
        self._commit(done, "complete")
        return done

    def release(
        self,
        *,
        task_id: str,
        owner: str,
        expected_revision: int,
        failure: TaskFailure | None = None,
    ) -> TeamTask:
        """把自己领的任务放回 pending, 清掉 owner, 让别的代理可以领."""
        self._require_enabled()
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        if task.status != "in_progress":
            raise TeamBoardError(
                "WRONG_STATUS", f"任务 {task.id} 是 {task.status}, 只有 in_progress 能释放"
            )
        assigned = _required_text(owner, "owner")
        if task.owner != assigned:
            raise TeamBoardError(
                "OWNER_ONLY", f"任务 {task.id} 的 owner 是 {task.owner!r}, 只有 owner 能释放"
            )
        released = replace(
            task, status="pending", owner=None, failure=failure, revision=task.revision + 1
        )
        self._commit(released, "release")
        return released

    def reopen(self, *, task_id: str, expected_revision: int) -> TeamTask:
        """把已完成的任务重开成 pending, 清掉 owner. 墓碑不能重开."""
        self._require_enabled()
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        if task.status != "completed":
            raise TeamBoardError(
                "WRONG_STATUS", f"任务 {task.id} 是 {task.status}, 只有 completed 能重开"
            )
        opened = replace(
            task, status="pending", result=None, owner=None, revision=task.revision + 1
        )
        self._commit(opened, "reopen")
        return opened

    def reassign(
        self,
        *,
        task_id: str,
        owner: str,
        expected_revision: int,
        by: str = LEAD_NAME,
    ) -> TeamTask:
        """由 lead 把任务指派给另一个代理. pending 任务要先满足依赖."""
        self._require_enabled()
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        if by != LEAD_NAME:
            raise TeamBoardError("LEAD_ONLY", f"只有 {LEAD_NAME} 能重派, 收到 {by!r}")
        if task.status not in ("pending", "in_progress"):
            raise TeamBoardError(
                "WRONG_STATUS", f"任务 {task.id} 是 {task.status}, 只有待办或进行中能重派"
            )
        if task.status == "pending":
            self.ready(task_id)
        assigned = replace(
            task,
            status="in_progress",
            attempts=task.attempts + 1 if task.status == "pending" else task.attempts,
            failure=None,
            owner=_required_text(owner, "owner"),
            revision=task.revision + 1,
        )
        self._commit(assigned, "reassign")
        return assigned

    def delete(self, *, task_id: str, expected_revision: int) -> TeamTask:
        """墓碑删除. 任务留在板子上, 状态改为 retired, 不占任务数上限.

        对已删除的任务用当前 revision 再删一次是幂等的: 原样返回, 不重复写事件.
        """
        self._require_enabled()
        task = self._require_task(task_id)
        self._require_revision(task, expected_revision)
        if task.status == "retired":
            return task
        retired = replace(task, status="retired", owner=None, revision=task.revision + 1)
        self._commit(retired, "delete")
        return retired

    def _replay(self, events: Sequence[Event]) -> None:
        for event, task in _snapshots(events):
            self._revision = event.seq or self._revision
            self._remember(task, event)
            self._tasks[task.id] = task
        self._view, self._groups = _project(self._tasks)
        for task in self._tasks.values():
            for dep in task.deps:
                if dep not in self._tasks:
                    raise TeamBoardError(
                        "BAD_PAYLOAD",
                        f"任务 {task.id} 的依赖 {dep!r} 在日志里不存在",
                    )

    def _commit(
        self, task: TeamTask, op: TeamEventOp, *, choose_owner: Callable[[], str] | None = None
    ) -> TeamTask:
        """先写事件再改内存. 写盘失败时板子保持原样."""
        if task.id in self.queued:
            raise TeamBoardError("WRONG_STATUS", f"{task.id} 正在排队")
        original = self._tasks.get(task.id)
        identity = self._identity
        retries = 3
        while True:
            try:
                self._save({task.id: task}, {**self._tasks, task.id: task}, task_event(task, op))
                return task
            except TeamBoardError as error:
                # 其他任务同时完成时允许重新提交。换人、改任务、切会话后不能代旧 owner 写入。
                if (
                    error.reason != "STALE_REVISION"
                    or not retries
                    or op not in ("claim", "complete", "release")
                    or self._identity != identity
                    or self._tasks.get(task.id) != original
                ):
                    raise
                retries -= 1
                if op == "claim":
                    self.ready(task.id)
                    # 其他进程可能刚抢占了同一个子代理名。按最新任务板重新选名。
                    if choose_owner is not None:
                        task = replace(task, owner=_required_text(choose_owner(), "owner"))

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise TeamBoardError(
                "DISABLED", "team 模式未开启; 任务板写操作需要 TeamBoard(enabled=True)"
            )

    def _require_task(self, task_id: str) -> TeamTask:
        task = self._tasks.get(task_id)
        if task is None:
            raise TeamBoardError("NOT_FOUND", f"没有这个任务: {task_id!r}")
        return task

    def _require_revision(self, task: TeamTask, expected_revision: int) -> None:
        if task.revision != expected_revision:
            raise TeamBoardError(
                "STALE_REVISION",
                f"任务 {task.id} 的 revision 是 {task.revision}, 期望 {expected_revision}",
            )

    def _unfinished_deps(self, task: TeamTask) -> list[str]:
        """依赖里还没完成的 id. 不存在的依赖也算没完成, 领取时一并报出来."""
        unfinished: list[str] = []
        for dep in task.deps:
            known = self._view.get(dep)
            if known is None or known.status != "completed":
                unfinished.append(dep)
        return unfinished

    def _scope_overlaps(self, task: TeamTask) -> tuple[str, ...]:
        """和别的进行中任务比写域, 只警告, 不拒绝."""
        overlaps: list[str] = []
        for other in self._tasks.values():
            if other.id == task.id or other.status != "in_progress":
                continue
            if _scopes_overlap(task.write_scopes, other.write_scopes):
                overlaps.append(other.id)
        return tuple(overlaps)

    def _fresh_id(self) -> str:
        """按板子上的条数取下一个 task-N, 被显式 id 占了就往后顺延."""
        index = len(self._tasks) + 1
        while f"task-{index}" in self._tasks:
            index += 1
        return f"task-{index}"


def task_event(task: TeamTask, op: TeamEventOp) -> Event:
    """把任务全量快照包成一条 log-only team/task 事件. seq/id/parent/at 由会话层补."""
    payload = task.to_payload()
    payload["op"] = op
    return Event(type="team/task", seq=None, at="", payload=payload, id="", parent_id=None)


def tasks_from_events(events: Sequence[Event]) -> list[TeamTask]:
    """按事件顺序重放全部 team/task 快照, 同一 id 以后写为准."""
    return TeamBoard.recover(events).list(include_retired=True)


def _snapshots(events: Sequence[Event]) -> Iterator[tuple[Event, TeamTask]]:
    for event in events:
        if event.type != "team/task":
            continue
        try:
            if event.payload.get("op") == "plan":
                rows = event.payload.get("tasks")
                if not isinstance(rows, list) or not rows:
                    raise ValueError("缺少计划项")
                for row in rows:
                    if not isinstance(row, dict):
                        raise ValueError("计划项必须是对象")
                    yield event, TeamTask.from_payload(row)
            else:
                yield event, TeamTask.from_payload(event.payload)
        except ValueError as error:
            raise TeamBoardError(
                "BAD_PAYLOAD",
                f"team/task seq {event.seq} 任务解码失败: {error}",
            ) from error


def _scopes_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    for left_scope in left:
        for right_scope in right:
            if _scope_contains(left_scope, right_scope):
                return True
    return False


def _scope_contains(left: str, right: str) -> bool:
    """同一写域或互为父子路径都算重叠. 比较前统一斜杠并去掉尾部斜杠."""
    first = _normalize_scope(left)
    second = _normalize_scope(right)
    return first == second or first.startswith(f"{second}/") or second.startswith(f"{first}/")


def _normalize_scope(scope: str) -> str:
    return scope.replace("\\", "/").rstrip("/")


def _payload_status(value: JsonValue) -> TeamTaskStatus:
    match value:
        case "pending" | "in_progress" | "completed" | "retired":
            return value
        case _:
            raise ValueError(f"字段 status 不是已知状态: {value!r}")


def _payload_str(data: dict[str, JsonValue], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"字段 {key} 应为字符串")
    return value


def _payload_optional_str(data: dict[str, JsonValue], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"字段 {key} 应为字符串或 null")
    return value


def _payload_int(data: dict[str, JsonValue], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"字段 {key} 应为整数")
    return value


def _payload_str_tuple(data: dict[str, JsonValue], key: str) -> tuple[str, ...]:
    value = data.get(key)
    if not isinstance(value, list):
        raise ValueError(f"字段 {key} 应为字符串列表")
    items: list[str] = []
    for raw in cast(list[JsonValue], value):
        if not isinstance(raw, str):
            raise ValueError(f"字段 {key} 的元素应为字符串")
        items.append(raw)
    return tuple(items)


def _required_text(value: str, label: str) -> str:
    clean = value.strip()
    if not clean:
        raise ValueError(f"{label} 必须是非空字符串")
    return clean


def _unique(items: Sequence[str], label: str) -> tuple[str, ...]:
    result: list[str] = []
    for item in items:
        clean = _required_text(item, label)
        if clean not in result:
            result.append(clean)
    return tuple(result)


__all__ = (
    "LEAD_NAME",
    "MAX_TASKS",
    "TeamBoard",
    "TeamBoardError",
    "TeamClaim",
    "TeamErrorReason",
    "TeamEventOp",
    "TeamTask",
    "TeamTaskStatus",
    "task_event",
    "tasks_from_events",
)
