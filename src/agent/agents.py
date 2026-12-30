"""子代理: 描述符, 句柄, 注册表, 子会话工厂与后台运行臂.

根代理叫 lead, 深度 0. 它派生的子代理全名 lead/<名字>, 深度 1; 默认
max_depth=1, 不再往下派生. 同一父下名字唯一, 同时活跃的子代理上限 4.

每个子代理有自己的描述符、Runtime、会话与状态:
- spawn 建一个新会话文件, 没有历史;
- fork 从父会话当前叶子复制分支前缀到新文件, 之后两边各自追加.

Runtime 各自绑定独立 SessionStore 与投影, 消息互不影响. 父会话事件日志里
追加一条 subagent/descriptor (log-only, 不进条目树, 不移动叶子); 冷重载时
从这些事件恢复描述符.

SubagentManager 把注册表接上后台执行: 用 asyncio task 跑子 Runtime, 成功,
失败与中止都收尾, 向父会话追加一条 user 角色通知并唤醒父的 wait_for_idle.
管理器另外提供三件事: send_message 按忙闲投递消息, list_agents 给出表格行,
wait_agent 等收尾; 已收尾或离线登记的子代理按描述符冷恢复 Runtime 再投递.
超管模式按任务 ID 绑定会话。派单立即返回, 收尾释放运行名额, 同批结果一起回传。
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from agent.permissions import Permissions
from ai.message import AssistantMessage, JsonValue, Message, TextContent, UserMessage
from ai.providers.registry import create_stream
from ai.sandbox import SandboxAdapter
from ai.stream import StreamFn
from ai.tool import Tool

from .entry import Event
from .extensions import ExtensionRegistry
from .loop import ThreadedStream
from .runtime import Runtime
from .session import SessionStore
from .skills import SkillCatalog

if TYPE_CHECKING:
    from .team import TeamBoard, TeamTask


@dataclass(frozen=True, slots=True)
class Dispatch:
    name: str
    task_id: str
    position: int
    forked_from: str | None


# 根代理的保留名.
LEAD_NAME = "lead"
# 子代理的深度上限. lead 是 0, 直接子代理是 1, 再往下就拒绝.
MAX_DEPTH = 1
# 同时活跃的子代理上限. lead 不计入.
MAX_ACTIVE = 4

# 名字段: 小写字母开头, 之后小写字母、数字或连字符.
_NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]*")

# 输出摘要的字符上限. 完成通知要短, 摘要超出就截掉.
SUBAGENT_SUMMARY_LIMIT = 500
# list_agents 行的描述上限. 派生任务文本可能很长, 表格只看开头.
SUBAGENT_DESCRIPTION_LIMIT = 120

# 派生子代理的两种方式. spawn 是空会话, fork 复制父会话前缀.
type SpawnMode = Literal["spawn", "fork"]
# 句柄状态. active 占活跃名额, ended 释放.
type AgentStatus = Literal["active", "ended"]
# 子代理收尾状态. 成功, 失败, 中止都要通知父会话.
type SubagentStatus = Literal["completed", "failed", "aborted"]
# 子代理运行状态. idle 是句柄在但没在跑, 收尾后停在三个终态之一.
type SubagentLifecycle = Literal["idle", "running", "completed", "failed", "aborted"]
# wait_agent 行状态. pending 表示超时仍未收尾.
type WaitStatus = Literal["idle", "running", "completed", "failed", "aborted", "pending"]
# 超管模式只允许向执行中的任务插话。
type DeliveryMode = Literal["steered", "followed-up", "recovered", "queued", "forked"]
# 子代理流工厂: 全名与解析后的 provider/model 造一条流.
type SubagentStreamFactory = Callable[[str, str, str], StreamFn]


def _available_name(base: str, reserved: set[str]) -> str:
    name = base
    index = 2
    while name in reserved:
        name = f"{base}-{index}"
        index += 1
    return name


class AgentRegistryError(Exception):
    """子代理名字、深度、数量或日志恢复不合规. 一律带违规名与规则, 不吞."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentScope:
    """一个子代理的 scoped context: 独立工具、扩展、技能与权限."""

    tools: Mapping[str, Tool] | None = None
    extensions: ExtensionRegistry | Sequence[str | Path] | None = None
    skills: SkillCatalog | Sequence[str | Path] | None = None
    permissions: Permissions | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentPreset:
    """具名的 scoped context 组合.

    spawn 的显式参数逐项覆盖 preset 的同名项; preset 只给组合, 不复制
    父代理的上下文.
    """

    name: str
    provider: str | None = None
    model: str | None = None
    cwd: str | None = None
    tools: Mapping[str, Tool] | None = None
    extensions: ExtensionRegistry | Sequence[str | Path] | None = None
    skills: SkillCatalog | Sequence[str | Path] | None = None
    permissions: Permissions | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentDescriptor:
    """一个子代理的静态身份. session_path 是它自己的会话文件."""

    name: str
    parent: str | None
    provider: str
    model: str
    cwd: str
    preset: str | None
    session_path: str
    forked_from: str | None = None
    task_id: str | None = None

    def to_payload(self) -> dict[str, JsonValue]:
        """描述符转成事件载荷字段. 不含派生方式, 那由事件单独补."""
        return {
            "name": self.name,
            "parent": self.parent,
            "provider": self.provider,
            "model": self.model,
            "cwd": self.cwd,
            "preset": self.preset,
            "session_path": self.session_path,
            **({"task_id": self.task_id} if self.task_id else {}),
            **({"forked_from": self.forked_from} if self.forked_from else {}),
        }

    @classmethod
    def from_payload(cls, data: dict[str, JsonValue]) -> Self:
        """从事件载荷解出描述符. 载荷只信任这一处入口, 形状不对就报错."""
        return cls(
            name=_payload_str(data, "name"),
            parent=_payload_optional_str(data, "parent"),
            provider=_payload_str(data, "provider"),
            model=_payload_str(data, "model"),
            cwd=_payload_str(data, "cwd"),
            preset=_payload_optional_str(data, "preset"),
            session_path=_payload_str(data, "session_path"),
            task_id=_payload_optional_str(data, "task_id"),
            forked_from=_payload_optional_str(data, "forked_from"),
        )


@dataclass(slots=True)
class AgentHandle:
    """一个活着的子代理: 描述符、Runtime、会话、scoped context 与状态."""

    descriptor: AgentDescriptor
    runtime: Runtime
    session: SessionStore | None = None
    scope: AgentScope | None = None
    status: AgentStatus = "active"
    description: str = ""
    task: asyncio.Task[None] | None = None
    run_status: SubagentLifecycle = "idle"
    notified: bool = False
    silent: bool = False
    assignment: TeamTask | None = None

    def end(self) -> None:
        """把句柄标为结束, 释放一个活跃名额. 运行中的 Runtime 不因此停下."""
        self.status = "ended"

    def start(self, task: asyncio.Task[None]) -> None:
        """记下这次后台运行的 asyncio 任务, 运行状态转 running."""
        self.task = task
        self.run_status = "running"

    def settle(self, status: SubagentStatus) -> bool:
        """记终态并认领一次通知. 已认领过返回 False, 通知因此只发一次."""
        if self.notified:
            return False
        self.notified = True
        self.run_status = status
        return True

    def reopen(self) -> None:
        """把已收尾的句柄重新接一次投递: 清通知标记, 运行状态回到 idle."""
        self.notified = False
        self.run_status = "idle"


@dataclass(frozen=True, slots=True, kw_only=True)
class SubagentNotice:
    """一条子代理收尾通知. 以 user 角色追加进父会话."""

    name: str
    status: SubagentStatus
    summary: str

    def text(self) -> str:
        """通知正文: 首行是来源, 名字与状态, 空行后是输出摘要."""
        return f"source=subagent name={self.name} status={self.status}\n\n{self.summary}"

    def to_message(self, *, timestamp: int) -> UserMessage:
        return UserMessage(content=self.text(), timestamp=timestamp)


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentInfo:
    """list_agents 的一行. status 是运行状态, active 表示占活跃名额."""

    name: str
    parent: str | None
    status: SubagentLifecycle
    description: str
    preset: str | None
    session_path: str
    active: bool
    queued: int = 0
    forked_from: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentWaitInfo:
    """wait_agent 的一行. pending 表示超时仍未收尾."""

    name: str
    status: WaitStatus
    summary: str
    pending: bool


class AgentRegistry:
    """子代理表. 注册与派生两个入口共用同一份名字、深度与数量规则."""

    def __init__(self) -> None:
        self._handles: dict[str, AgentHandle] = {}

    def register(self, handle: AgentHandle) -> AgentHandle:
        """登记一个现成的句柄. 违规的名字、深度、重名或数量上限都拒绝."""
        descriptor = handle.descriptor
        self._validate_new(descriptor.name, descriptor.parent, handle.status)
        self._handles[descriptor.name] = handle
        return handle

    def get(self, name: str) -> AgentHandle | None:
        """按全名取句柄; 没有则为 None."""
        return self._handles.get(name)

    def list(self) -> list[AgentHandle]:
        """按登记顺序返回全部句柄, 含 lead."""
        return list(self._handles.values())

    @property
    def active_count(self) -> int:
        """当前活跃的子代理数量. lead 与已结束的不计."""
        return sum(
            1
            for handle in self._handles.values()
            if handle.descriptor.parent is not None and handle.status == "active"
        )

    def archive(self, name: str) -> None:
        if self._require_handle(name).status != "ended":
            raise AgentRegistryError("仅可归档已结束的子代理")
        del self._handles[name]

    def end(self, name: str) -> AgentHandle:
        """结束一个子代理句柄并返回它. lead 不能结束."""
        handle = self._require_handle(name)
        if handle.descriptor.parent is None:
            raise AgentRegistryError(f"{LEAD_NAME} 不能结束")
        handle.end()
        return handle

    def spawn(
        self,
        *,
        name: str,
        stream: StreamFn,
        parent: str = LEAD_NAME,
        mode: SpawnMode = "spawn",
        provider: str | None = None,
        model: str | None = None,
        cwd: str | None = None,
        preset: AgentPreset | None = None,
        tools: Mapping[str, Tool] | None = None,
        extensions: ExtensionRegistry | Sequence[str | Path] | None = None,
        skills: SkillCatalog | Sequence[str | Path] | None = None,
        permissions: Permissions | None = None,
        sandbox: SandboxAdapter | None = None,
    ) -> AgentHandle:
        """派生一个子代理. name 是短名, 描述符里存全名 父/子.

        显式参数覆盖 preset, preset 覆盖父描述符的 provider/model/cwd;
        工具、扩展、技能与权限不继承父代理, 只来自 preset 或显式参数.
        """
        parent_handle = self._require_handle(parent)
        full_name = f"{parent}/{name}"
        self._validate_new(full_name, parent, "active")
        parent_session = parent_handle.session
        if parent_session is None:
            raise AgentRegistryError(f"父代理 {parent} 没有会话, 不能派生")
        resolved_provider, resolved_model, resolved_cwd = _resolved_defaults(
            parent=parent_handle,
            provider=provider,
            model=model,
            cwd=cwd,
            preset=preset,
        )
        scope = _merged_scope(
            preset=preset,
            tools=tools,
            extensions=extensions,
            skills=skills,
            permissions=permissions,
        )
        child_session = self._child_session(parent_session, mode, resolved_cwd)
        descriptor = AgentDescriptor(
            name=full_name,
            parent=parent,
            provider=resolved_provider,
            model=resolved_model,
            cwd=resolved_cwd,
            preset=preset.name if preset is not None else None,
            session_path=str(child_session.path),
        )
        runtime = Runtime(
            stream=stream,
            provider=resolved_provider,
            model=resolved_model,
            cwd=resolved_cwd,
            session=child_session,
            tools=scope.tools,
            extensions=scope.extensions,
            skills=scope.skills,
            permissions=scope.permissions,
            sandbox=sandbox,
            output_language=parent_handle.runtime.output_language,
        )
        handle = AgentHandle(
            descriptor=descriptor, runtime=runtime, session=child_session, scope=scope
        )
        parent_session.append_event(descriptor_event(descriptor, mode))
        return self.register(handle)

    def recover(self, events: Sequence[Event]) -> list[AgentDescriptor]:
        """冷重载: 从父日志恢复派生的描述符, 不重建 Runtime.

        旧版本的多进程派发可能给不同任务分配同一个名字。按日志顺序给后来的
        独立会话取别名, 预留全部原名, 不改写历史。
        """
        descriptors = descriptors_from_events(events)
        reserved = {d.name for d in descriptors}
        seen: set[str] = set()
        paths: set[str] = set()
        for index, descriptor in enumerate(descriptors):
            if descriptor.name in seen:
                if not descriptor.task_id or descriptor.session_path in paths:
                    raise AgentRegistryError(f"父日志里子代理重名: {descriptor.name!r}")
                name = _available_name(descriptor.name, reserved)
                descriptors[index] = replace(descriptor, name=name)
                reserved.add(name)
            seen.add(descriptor.name)
            paths.add(descriptor.session_path)
        return descriptors

    def _child_session(
        self,
        parent_session: SessionStore,
        mode: SpawnMode,
        cwd: str,
    ) -> SessionStore:
        if mode == "spawn":
            return SessionStore(
                parent_session.child_path(), cwd=cwd, backend=parent_session.backend
            )
        if parent_session.leaf is None:
            raise AgentRegistryError(f"父会话 {parent_session.path} 没有可复制的叶子")
        return parent_session.fork(parent_session.leaf, parent_session=parent_session)

    def _require_handle(self, name: str) -> AgentHandle:
        handle = self.get(name)
        if handle is None:
            raise AgentRegistryError(f"没有这个子代理: {name!r}")
        return handle

    def _validate_new(self, name: str, parent: str | None, status: AgentStatus) -> None:
        """校验一条待登记的 descriptor. 只读表, 不产生副作."""
        if parent is None:
            if name != LEAD_NAME:
                raise AgentRegistryError(f"根代理只能叫 {LEAD_NAME!r}: {name!r}")
        else:
            if parent not in self._handles:
                raise AgentRegistryError(f"父代理未注册: {parent!r}")
            segment = name.rsplit("/", 1)[-1]
            if name != f"{parent}/{segment}":
                raise AgentRegistryError(f"全名必须是 父/子: {name!r}")
            if not _NAME_PATTERN.fullmatch(segment):
                raise AgentRegistryError(
                    f"子代理名只能小写字母开头、小写字母数字连字符: {segment!r}"
                )
            if segment == LEAD_NAME:
                raise AgentRegistryError(f"名字 {LEAD_NAME!r} 保留给根代理")
            if name.count("/") > MAX_DEPTH:
                raise AgentRegistryError(f"深度超过上限 {MAX_DEPTH}: {name!r}")
        if name in self._handles:
            raise AgentRegistryError(f"子代理已注册: {name!r}")
        if parent is not None and status == "active" and self.active_count >= MAX_ACTIVE:
            raise AgentRegistryError(f"活跃子代理已达上限 {MAX_ACTIVE}")


class SubagentManager:
    """把注册表接上后台运行与收尾通知. 一个父代理一份.

    子代理的工具, 扩展, 技能与权限只来自这里显式给的配置或具名 preset,
    从不继承父代理. 每次派生在 asyncio 任务里跑子 Runtime, 立即返回全名.
    """

    def __init__(
        self,
        *,
        registry: AgentRegistry,
        parent: str = LEAD_NAME,
        presets: Mapping[str, AgentPreset] | None = None,
        tools: Mapping[str, Tool] | None = None,
        extensions: ExtensionRegistry | Sequence[str | Path] | None = None,
        skills: SkillCatalog | Sequence[str | Path] | None = None,
        permissions: Permissions | None = None,
        sandbox: SandboxAdapter | None = None,
        stream_for: SubagentStreamFactory | None = None,
        board: TeamBoard | None = None,
        on_idle_results: Callable[[], None] | None = None,
    ) -> None:
        self._registry = registry
        self._parent = parent
        self._presets = dict(presets) if presets is not None else {}
        self._tools = tools
        self._extensions = extensions
        self._skills = skills
        self._permissions = permissions
        self._sandbox = sandbox
        self._stream_for = stream_for if stream_for is not None else _default_stream_for
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._board = board
        self.management = False
        self._results: deque[UserMessage] = deque()
        self._offline: dict[str, AgentDescriptor] = {}
        self._on_idle_results = on_idle_results
        self._finished: dict[str, AgentWaitInfo] = {}
        self._wake_pending = False

    @property
    def running(self) -> tuple[str, ...]:
        """还没收尾的子代理全名, 按派生顺序."""
        return tuple(name for name, task in self._tasks.items() if not task.done())

    def set_model(self, provider: str, model: str) -> None:
        parent = self._require_parent()
        parent.descriptor = replace(parent.descriptor, provider=provider, model=model)

    def restore_descriptors(self) -> None:
        """只恢复索引; 查看历史不建流, 不占运行名额。"""
        parent = self._require_parent()
        if parent.session is not None:
            for descriptor in self._registry.recover(parent.session.events()):
                self._offline[descriptor.name] = descriptor

    def history(self, name: str) -> list[Message]:
        if name == self._parent or self._require_parent().session is None:
            raise AgentRegistryError("请选择当前会话的子代理")
        handle = self._registry.get(name)
        if handle is not None:
            return handle.runtime.messages
        descriptor = self._descriptor_for(name)
        return self._open_session(descriptor).messages()

    def _open_session(self, descriptor: AgentDescriptor) -> SessionStore:
        parent = self._parent_session()
        path = Path(descriptor.session_path).resolve()
        base = parent.path.resolve().parent
        if (
            path.parent not in (base, base / "children")
            or path == parent.path.resolve()
            or path.suffix != ".jsonl"
        ):
            raise AgentRegistryError("子会话路径无效")
        if not parent.backend.exists(path):
            raise AgentRegistryError(f"子会话不存在: {descriptor.name}")
        return SessionStore(path, cwd=descriptor.cwd, backend=parent.backend)

    @property
    def cooldown_until(self) -> int:
        parent = self._require_parent()
        descriptor = parent.descriptor
        return max(
            parent.runtime.rate_limit_until or 0,
            self._board.cooldown_until(descriptor.provider, descriptor.model) if self._board else 0,
        )

    def dispatch(self, name: str, task: str = "", task_id: str | None = None) -> Dispatch:
        """以任务 ID 绑定独立会话。检查通过后同步预留任务和执行名额。"""
        board = self._board
        if not self.management or board is None or not board.enabled:
            raise AgentRegistryError("未开启超管模式")
        board.refresh()
        self.restore_descriptors()
        planned = board.ready(task_id) if task_id is not None else None
        if planned is not None:
            if task:
                raise AgentRegistryError("派发已有计划项不能同时指定临时任务")
            task = planned.instructions
        elif board.has_plan:
            raise AgentRegistryError("已有计划, 请按 task_id 派发。新增工作请在已有分组下登记子项")
        elif any(
            t.status != "completed" and t.description.strip() == task.strip() for t in board.list()
        ):
            raise AgentRegistryError("任务已存在, 请查看 team_task_list 并沿用 task_id")
        if not task.strip() or not _NAME_PATTERN.fullmatch(name) or name == LEAD_NAME:
            raise AgentRegistryError("需要子代理短名和非空任务")
        if max(self._registry.active_count, len(self.running)) >= MAX_ACTIVE:
            raise AgentRegistryError(f"并发已达上限 {MAX_ACTIVE}, 请等待结果后重试")
        parent = self._require_parent()
        descriptor = next(
            (d for d in self._offline.values() if task_id and d.task_id == task_id), None
        )
        origin = descriptor or parent.descriptor
        until = board.cooldown_until(origin.provider, origin.model)
        if (origin.provider, origin.model) == (parent.descriptor.provider, parent.descriptor.model):
            until = self.cooldown_until
        remaining = until - int(time.time() * 1000)
        if remaining > 0:
            raise AgentRegistryError(f"模型限流, 请在 {(remaining + 999) // 1000} 秒后重试原任务")
        if not planned and board.active_count >= board.max_tasks:
            raise AgentRegistryError("任务板已满, 请先整理已完成任务")

        item = planned or board.add(subject=_limit_description(task), description=task)
        revision = board.revision

        def choose_owner() -> str:
            # claim 写入之后到 descriptor 追加之前, owner 已经占名。
            if board.revision != revision:
                self.restore_descriptors()
            reserved = set(self._offline)
            reserved.update(h.descriptor.name for h in self._registry.list())
            reserved.update(t.owner for t in board.list() if t.owner)
            return _available_name(f"{self._parent}/{name}", reserved)

        item = board.claim(
            task_id=item.id,
            owner=descriptor.name if descriptor else choose_owner,
            expected_revision=item.revision,
        ).task
        target = item.owner
        assert target is not None
        try:
            if descriptor:
                handle = self._restored_handle(descriptor)
            else:
                handle = self._new_worker(parent, target)
                handle.descriptor = replace(handle.descriptor, task_id=item.id)
                self._parent_session().append_event(descriptor_event(handle.descriptor, "spawn"))
            self._registry.register(handle)
        except Exception:
            board.release(task_id=item.id, owner=target, expected_revision=item.revision)
            raise
        board.queued[item.id] = target
        board.changed()
        handle.assignment = item
        handle.description = item.subject
        self._start(parent, handle, task)
        return Dispatch(target, item.id, 0, None)

    def _new_worker(self, parent: AgentHandle, full_name: str) -> AgentHandle:
        origin = parent.descriptor
        stream = self._stream_for(full_name, origin.provider, origin.model)
        root = self._parent_session()
        session = SessionStore(root.child_path(), cwd=origin.cwd, backend=root.backend)
        descriptor = replace(
            origin,
            name=full_name,
            parent=self._parent,
            session_path=str(session.path),
        )
        return self._build_handle(descriptor, session, stream)

    async def cancel(self, task_id: str) -> None:
        for handle in self._registry.list():
            if handle.assignment and handle.assignment.id == task_id and handle.task:
                await handle.runtime.abort()
                if handle.runtime.is_streaming:
                    handle.task.cancel()
                await asyncio.gather(handle.task, return_exceptions=True)
                return
        raise AgentRegistryError("任务不在运行")

    async def collect_results(self) -> list[Message]:
        if self.management:
            if (
                self.running
                or not self._wake_pending
                or self.cooldown_until > int(time.time() * 1000)
            ):
                return []
            self._wake_pending = False
        elif not self._results:
            return []
        return self.flush_results()

    def flush_idle_results(self) -> None:
        if self.running or self._require_parent().runtime.is_streaming:
            return
        wake = self._wake_pending
        self._wake_pending = False
        if (
            self.flush_results()
            and wake
            and self._on_idle_results
            and self.cooldown_until <= int(time.time() * 1000)
        ):
            self._on_idle_results()

    def flush_results(self) -> list[Message]:
        results: list[Message] = []
        while self._results:
            self._parent_session().append_message(self._results[0])
            results.append(self._results.popleft())
        return results

    async def abort_all(self) -> None:
        managed: list[asyncio.Task[None]] = []
        for name in self.running:
            handle = self._registry._require_handle(name)
            await handle.runtime.abort()
            if handle.assignment and handle.task:
                managed.append(handle.task)
                if handle.runtime.is_streaming:
                    handle.task.cancel()
        if managed:
            await asyncio.gather(*managed, return_exceptions=True)

    async def spawn(
        self,
        *,
        task: str,
        name: str | None = None,
        mode: SpawnMode = "spawn",
        preset: str | None = None,
    ) -> str:
        """派生一个子代理并在后台开跑, 立即返回它的全名.

        名字, 深度与活跃上限在注册表里校验; 流按解析后的 provider/model
        现造, 造流失败不会留下会话或描述符. 收尾时向父会话追加通知.
        """
        parent = self._require_parent()
        if self.management:
            if mode != "spawn" or preset is not None:
                raise AgentRegistryError("超管模式按职责派单, 不支持手动 fork 或指定 preset")
            return self.dispatch(name or "worker", task).name
        return self._spawn_unmanaged(
            parent, task=task, name=name, mode=mode, preset=preset, silent=False
        )

    async def spawn_background(self, task: str, *, name: str | None = None) -> str:
        """派生一个后台专用子代理并在后台开跑, 立即返回全名.

        复用 spawn 的名字、深度、活跃上限校验与 scoped context, 但不受
        超管模式影响、不写任务板; 收尾时不向父会话追加通知.
        """
        parent = self._require_parent()
        return self._spawn_unmanaged(
            parent, task=task, name=name, mode="spawn", preset=None, silent=True
        )

    def _spawn_unmanaged(
        self,
        parent: AgentHandle,
        *,
        task: str,
        name: str | None,
        mode: SpawnMode,
        preset: str | None,
        silent: bool,
    ) -> str:
        chosen = name if name is not None else self._auto_name("reviewer" if silent else "scout")
        full_name = f"{self._parent}/{chosen}"
        if full_name in self._offline:
            raise AgentRegistryError(f"子代理已注册: {full_name!r}")
        # 先校验名字, 深度与数量, 免得为非法派生造流或留下会话与描述符.
        self._registry._validate_new(full_name, self._parent, "active")
        preset_value = self._resolve_preset(preset)
        provider, model, _cwd = _resolved_defaults(
            parent=parent,
            provider=None,
            model=None,
            cwd=None,
            preset=preset_value,
        )
        handle = self._registry.spawn(
            name=chosen,
            stream=self._stream_for(full_name, provider, model),
            parent=self._parent,
            mode=mode,
            preset=preset_value,
            tools=self._tools,
            extensions=self._extensions,
            skills=self._skills,
            permissions=self._permissions,
            sandbox=self._sandbox,
        )
        handle.description = _limit_description(task)
        handle.silent = silent
        self._start(parent, handle, task)
        return handle.descriptor.name

    async def end(self, name: str) -> None:
        """结束一个子代理: 释放活跃名额并中止它的运行; lead 与未知名报错."""
        handle = self._registry.end(name)
        await handle.runtime.abort()

    async def send_message(self, *, name: str, text: str) -> DeliveryMode:
        """给一个子代理投递一句话, 返回投递方式.

        正在跑的子代理走 steer, 在当前工具批之后插进来; 空闲的走 follow_up
        并唤醒一次 run(None); 已收尾或离线登记的子代理先按描述符冷恢复
        Runtime 再投递. lead 与未知名报错.
        """
        if name == LEAD_NAME:
            raise AgentRegistryError(f"{LEAD_NAME} 不能接收 send_message")
        if self.management:
            handle = self._registry.get(name)
            if handle is None or handle.assignment is None:
                raise AgentRegistryError("只可向执行中的任务补充指令, 重试请按 task_id 派发")
            await handle.runtime.steer(text)
            return "steered"
        handle = self._registry.get(name)
        if name in self._offline and self._offline[name].task_id:
            raise AgentRegistryError("超管子会话只能按任务 ID 重新派发")
        if handle is None:
            # 离线子代理: 先按父日志里的描述符恢复并登记, 再走冷恢复投递.
            handle = self._register_restored(self._descriptor_for(name))
        else:
            lifecycle = self._lifecycle(handle)
            if lifecycle == "running":
                await handle.runtime.steer(text)
                return "steered"
            if lifecycle == "idle":
                await handle.runtime.follow_up(text)
                self._start(self._require_parent(), handle, None)
                return "followed-up"
            # 已收尾的句柄: 从描述符重新建 Runtime, 投递内容落进它的会话.
            self._restore_runtime(handle)
        session = handle.session
        assert session is not None
        session.append_message(UserMessage(content=text, timestamp=int(time.time() * 1000)))
        self._start(self._require_parent(), handle, None)
        return "recovered"

    def _archived_info(self, descriptor: AgentDescriptor) -> AgentInfo:
        result = self._finished.get(descriptor.name)
        task = self._board.get(descriptor.task_id) if self._board and descriptor.task_id else None
        status: SubagentLifecycle = "idle"
        if result and result.status != "pending":
            status = result.status
        elif task and task.status == "completed":
            status = "completed"
        elif task and task.failure:
            status = "aborted" if task.failure.kind == "cancelled" else "failed"
        return AgentInfo(
            name=descriptor.name,
            parent=descriptor.parent,
            status=status,
            description=task.subject if task else "",
            preset=descriptor.preset,
            session_path=descriptor.session_path,
            active=False,
            forked_from=descriptor.forked_from,
        )

    def list_agents(self) -> tuple[AgentInfo, ...]:
        """按登记顺序列出根代理与全部子代理, 含运行状态与活跃标记."""
        return tuple(
            AgentInfo(
                name=handle.descriptor.name,
                parent=handle.descriptor.parent,
                status=self._lifecycle(handle),
                description=handle.description,
                preset=handle.descriptor.preset,
                session_path=handle.descriptor.session_path,
                active=handle.descriptor.parent is not None and handle.status == "active",
                forked_from=handle.descriptor.forked_from,
            )
            for handle in self._registry.list()
        ) + tuple(
            self._archived_info(d)
            for d in self._offline.values()
            if self._registry.get(d.name) is None
        )

    async def wait_agent(
        self,
        *,
        names: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> tuple[AgentWaitInfo, ...]:
        """等指定的子代理或全部子代理收尾, 最多等 timeout 秒.

        收尾的返回状态与输出摘要; 超时的行以 pending 返回, 调用方不会挂住.
        names 缺省表示全部子代理; lead 与未知名报错.
        """
        archived = {k: v for k, v in self._finished.items() if not self._registry.get(k)}
        handles = self._wait_targets(
            [name for name in names if name not in archived] if names is not None else None
        )
        jobs: list[asyncio.Task[None]] = []
        owned: set[asyncio.Task[None]] = set()
        for handle in handles:
            job = _wait_job(handle)
            if job is None:
                continue
            jobs.append(job)
            if job is not handle.task:
                owned.add(job)
        if jobs:
            _done, still = await asyncio.wait(jobs, timeout=timeout)
            for job in still:
                if job in owned:
                    job.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await job
        results = {**archived, **{h.descriptor.name: self._wait_info(h) for h in handles}}
        return (
            tuple(results[name] for name in names) if names is not None else tuple(results.values())
        )

    def _require_parent(self) -> AgentHandle:
        parent = self._registry.get(self._parent)
        if parent is None:
            raise AgentRegistryError(f"父代理未注册: {self._parent!r}")
        return parent

    def _parent_session(self) -> SessionStore:
        session = self._require_parent().session
        if session is None:
            raise AgentRegistryError(f"父代理 {self._parent} 没有会话")
        return session

    def _start(self, parent: AgentHandle, handle: AgentHandle, task_text: str | None) -> None:
        """在后台开一次子运行并记账: 父等待计数加一, 句柄记下任务与 running."""
        job = asyncio.create_task(
            self._run_child(parent.runtime, self._parent_session(), handle, task_text)
        )
        self._tasks[handle.descriptor.name] = job
        handle.start(job)
        parent.runtime._subagent_started()

    def _lifecycle(self, handle: AgentHandle) -> SubagentLifecycle:
        """句柄的运行状态. 终态优先, 其次看任务与 Runtime 是否还在跑."""
        if handle.run_status in ("completed", "failed", "aborted"):
            return handle.run_status
        if handle.runtime.is_streaming or (handle.task is not None and not handle.task.done()):
            return "running"
        return "idle"

    def _wait_info(self, handle: AgentHandle) -> AgentWaitInfo:
        """把句柄折成 wait_agent 的一行: 终态带摘要, 还在跑就是 pending."""
        status = self._lifecycle(handle)
        name = handle.descriptor.name
        if status == "running":
            return AgentWaitInfo(name=name, status="pending", summary="", pending=True)
        if status == "idle":
            return AgentWaitInfo(name=name, status="idle", summary="", pending=False)
        return AgentWaitInfo(
            name=name,
            status=status,
            summary=_summary(handle.runtime, status, None),
            pending=False,
        )

    def _wait_targets(self, names: Sequence[str] | None) -> tuple[AgentHandle, ...]:
        """把 wait_agent 的目标解析成句柄. 缺省是全部子代理, 不含 lead."""
        if names is None:
            return tuple(
                handle for handle in self._registry.list() if handle.descriptor.parent is not None
            )
        handles: list[AgentHandle] = []
        for name in names:
            if name == LEAD_NAME:
                raise AgentRegistryError(f"{LEAD_NAME} 不能等待")
            handle = self._registry.get(name)
            if handle is None or handle.descriptor.parent is None:
                raise AgentRegistryError(f"没有这个子代理: {name!r}")
            handles.append(handle)
        return tuple(handles)

    def _descriptor_for(self, name: str) -> AgentDescriptor:
        """从父日志找回一个离线子代理的描述符; 没有就报未知名."""
        if name in self._offline:
            return self._offline[name]
        for descriptor in descriptors_from_events(self._parent_session().events()):
            if descriptor.name == name:
                return descriptor
        raise AgentRegistryError(f"没有这个子代理: {name!r}")

    def _register_restored(self, descriptor: AgentDescriptor) -> AgentHandle:
        """冷恢复一个离线子代理并登记. 不占活跃名额, 名额只给 spawn."""
        handle = self._restored_handle(descriptor)
        handle.status = "ended"
        return self._registry.register(handle)

    def _restore_runtime(self, handle: AgentHandle) -> None:
        """把已收尾句柄的 Runtime 换成本进程内新造的一份, 并清终态与通知标记.

        中止信号随旧 Runtime 一起丢掉; 新 Runtime 绑同一个会话文件, 历史还在.
        """
        restored = self._restored_handle(handle.descriptor)
        handle.runtime = restored.runtime
        handle.session = restored.session
        handle.scope = restored.scope
        handle.reopen()

    def _restored_handle(self, descriptor: AgentDescriptor) -> AgentHandle:
        """按描述符造一份 Runtime 与会话. provider/model/cwd 取描述符, 不重解析."""
        return self._build_handle(
            descriptor,
            self._open_session(descriptor),
            self._stream_for(descriptor.name, descriptor.provider, descriptor.model),
        )

    def _build_handle(
        self, descriptor: AgentDescriptor, session: SessionStore, stream: StreamFn
    ) -> AgentHandle:
        preset = self._presets.get(descriptor.preset) if descriptor.preset is not None else None
        scope = _merged_scope(
            preset=preset,
            tools=self._tools,
            extensions=self._extensions,
            skills=self._skills,
            permissions=self._permissions,
        )
        runtime = Runtime(
            stream=ThreadedStream(stream) if self.management else stream,
            provider=descriptor.provider,
            model=descriptor.model,
            cwd=descriptor.cwd,
            session=session,
            thinking_level=self._require_parent().runtime.thinking_level,
            context_window=self._require_parent().runtime.context_window,
            tools=scope.tools,
            extensions=scope.extensions,
            skills=scope.skills,
            permissions=scope.permissions,
            sandbox=self._sandbox,
            output_language=self._require_parent().runtime.output_language,
        )
        return AgentHandle(descriptor=descriptor, runtime=runtime, session=session, scope=scope)

    def _auto_name(self, prefix: str = "scout") -> str:
        """从指定前缀起依次挑一个没被占用的短名."""
        index = 1
        while True:
            candidate = prefix if index == 1 else f"{prefix}-{index}"
            if (
                self._registry.get(f"{self._parent}/{candidate}") is None
                and f"{self._parent}/{candidate}" not in self._offline
            ):
                return candidate
            index += 1

    def _resolve_preset(self, name: str | None) -> AgentPreset | None:
        if name is None:
            return None
        preset = self._presets.get(name)
        if preset is None:
            raise AgentRegistryError(f"没有这个 preset: {name!r}")
        return preset

    async def _run_child(
        self,
        parent_runtime: Runtime,
        parent_session: SessionStore,
        handle: AgentHandle,
        task: str | None,
    ) -> None:
        """后台跑一个子代理. 循环内的失败已由 Agent 收成消息, 这里兜底收尾.

        task 为 None 是空闲投递: 只跑 run(None), 由排队的 follow-up 带出内容.
        """
        from .team import TaskFailure, TeamBoardError

        board = self._board
        item = handle.assignment
        descriptor = handle.descriptor
        name = descriptor.name
        status: SubagentStatus = "failed"
        try:
            if item and board:
                board.queued.pop(item.id, None)
                board.changed()
            error_text = None
            try:
                async for _ in handle.runtime.run(task, trusted_input=False):
                    await asyncio.sleep(0)
                status = _settle_status(handle.runtime)
            except asyncio.CancelledError:
                if not item or not handle.runtime.aborted:
                    raise
                status = "aborted"
            except Exception as error:
                status, error_text = "failed", str(error)
            if item is None or board is None:
                self._settle(parent_runtime, parent_session, handle, status, error_text)
                return
            summary = _summary(handle.runtime, status, error_text)
            if status == "completed":
                board.complete(
                    task_id=item.id, owner=name, expected_revision=item.revision, result=summary
                )
                self._wake_pending = True
            else:
                until = handle.runtime.rate_limit_until if status == "failed" else None
                failure = TaskFailure(
                    kind="rate_limit"
                    if until
                    else "cancelled"
                    if status == "aborted"
                    else "failed",
                    reason=summary,
                    worker=name,
                    provider=descriptor.provider,
                    model=descriptor.model,
                    retry_at=until,
                )
                board.release(
                    task_id=item.id, owner=name, expected_revision=item.revision, failure=failure
                )
            notice = SubagentNotice(
                name=name, status=status, summary=f"[{item.id}] {item.subject}\n{summary}"
            )
            self._results.append(notice.to_message(timestamp=int(time.time() * 1000)))
        except TeamBoardError as error:
            status = "failed"
            notice = SubagentNotice(
                name=name, status=status, summary=f"任务状态已变化, 未提交结果: {error}"
            )
            self._results.append(notice.to_message(timestamp=int(time.time() * 1000)))
            self._wake_pending = True
        finally:
            if handle.assignment is not None:
                handle.assignment = None
                handle.settle(status)
                handle.end()
                self._tasks.pop(name, None)
                self._offline[name] = descriptor
                self._finished[name] = self._wait_info(handle)
                self._registry.archive(name)
                parent_runtime._subagent_settled()
                self.flush_idle_results()

    def _settle(
        self,
        parent_runtime: Runtime,
        parent_session: SessionStore,
        handle: AgentHandle,
        status: SubagentStatus,
        error_text: str | None,
    ) -> None:
        """记一句收尾, 向父会话追加通知, 最后唤醒父的等待者.

        通知按句柄去重: 同一个句柄收尾两次只发一条, 计数也只减一次.
        silent 句柄不通知父会话, 但同样释放计数并回收句柄与活跃名额.
        """
        if not handle.settle(status):
            return
        name = handle.descriptor.name
        self._tasks.pop(name, None)
        if handle.silent:
            handle.end()
            self._offline[name] = handle.descriptor
            self._finished[name] = self._wait_info(handle)
            self._registry.archive(name)
            parent_runtime._subagent_settled()
            self.flush_idle_results()
            return
        notice = SubagentNotice(
            name=name,
            status=status,
            summary=_summary(handle.runtime, status, error_text),
        )
        message = notice.to_message(timestamp=int(time.time() * 1000))
        try:
            # 运行中且有通知拉取钩子时先入队, 工具批落盘后在 drain 点由 collect_results 交付.
            if parent_runtime.is_streaming and parent_runtime._get_steering_messages is not None:
                self._results.append(message)
            else:
                parent_session.append_message(message)
        finally:
            parent_runtime._subagent_settled()


def descriptor_event(descriptor: AgentDescriptor, mode: SpawnMode) -> Event:
    """把描述符包成一条 log-only 事件. seq/id/parent/at 由会话层补."""
    payload = descriptor.to_payload()
    payload["mode"] = mode
    return Event(
        type="subagent/descriptor",
        seq=None,
        at="",
        payload=payload,
        id="",
        parent_id=None,
    )


def descriptors_from_events(events: Sequence[Event]) -> list[AgentDescriptor]:
    """从日志里按顺序取出全部 subagent/descriptor 描述符."""
    descriptors: list[AgentDescriptor] = []
    for event in events:
        if event.type != "subagent/descriptor":
            continue
        try:
            descriptors.append(AgentDescriptor.from_payload(event.payload))
        except ValueError as error:
            raise AgentRegistryError(
                f"subagent/descriptor seq {event.seq} 描述符解码失败: {error}"
            ) from error
    return descriptors


def _first_str(primary: str | None, secondary: str | None, fallback: str) -> str:
    """显式参数优先, 其次 preset, 最后父描述符; fallback 保证有值."""
    if primary is not None:
        return primary
    if secondary is not None:
        return secondary
    return fallback


def _resolved_defaults(
    *,
    parent: AgentHandle,
    provider: str | None,
    model: str | None,
    cwd: str | None,
    preset: AgentPreset | None,
) -> tuple[str, str, str]:
    """解析一个子代理的 provider, model 与 cwd. 注册表与管理器共用一处优先级."""
    preset_provider = preset.provider if preset is not None else None
    preset_model = preset.model if preset is not None else None
    preset_cwd = preset.cwd if preset is not None else None
    return (
        _first_str(provider, preset_provider, parent.descriptor.provider),
        _first_str(model, preset_model, parent.descriptor.model),
        _first_str(cwd, preset_cwd, parent.descriptor.cwd),
    )


def _merged_scope(
    *,
    preset: AgentPreset | None,
    tools: Mapping[str, Tool] | None,
    extensions: ExtensionRegistry | Sequence[str | Path] | None,
    skills: SkillCatalog | Sequence[str | Path] | None,
    permissions: Permissions | None,
) -> AgentScope:
    """显式参数逐项覆盖 preset; 两者都没有就是空 scope. 派生与冷恢复共用."""
    return AgentScope(
        tools=tools if tools is not None else (preset.tools if preset is not None else None),
        extensions=(
            extensions
            if extensions is not None
            else (preset.extensions if preset is not None else None)
        ),
        skills=skills if skills is not None else (preset.skills if preset is not None else None),
        permissions=(
            permissions
            if permissions is not None
            else (preset.permissions if preset is not None else None)
        ),
    )


def _wait_job(handle: AgentHandle) -> asyncio.Task[None] | None:
    """等一个句柄收尾的任务: 优先它自己的后台 task, 否则等 Runtime 自己空闲."""
    if handle.task is not None and not handle.task.done():
        return handle.task
    if handle.runtime.is_streaming:
        return asyncio.create_task(handle.runtime.wait_for_idle())
    return None


def _limit_description(text: str) -> str:
    """列表行里的描述: 取任务文本首行, 超出上限截断并加 ..."""
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    if len(first_line) <= SUBAGENT_DESCRIPTION_LIMIT:
        return first_line
    return first_line[:SUBAGENT_DESCRIPTION_LIMIT] + "..."


def _default_stream_for(full_name: str, provider: str, model: str) -> StreamFn:
    """默认流工厂: 按供应商注册表现造一条真流. 全名只用于调用方定位, 造流不用."""
    del full_name
    return create_stream(provider=provider, model=model)


def _settle_status(runtime: Runtime) -> SubagentStatus:
    """收尾状态: 先看中止, 再看错误文本, 都没有才算正常完成."""
    if runtime.aborted:
        return "aborted"
    if runtime.error_message is not None:
        return "failed"
    return "completed"


def _summary(runtime: Runtime, status: SubagentStatus, error_text: str | None) -> str:
    """通知里的输出摘要: 失败的给错误文本, 完成的给最后一条助手文本."""
    if status == "aborted":
        text = runtime.error_message or "Aborted"
    elif status == "failed":
        text = runtime.error_message or error_text or "Subagent failed"
    else:
        text = _last_assistant_text(runtime.messages) or "(no output)"
    return _limit_summary(text)


def _last_assistant_text(messages: Sequence[Message]) -> str:
    """从尾部找第一条有文本的助手消息. 工具结果与空助手消息都跳过."""
    for message in reversed(messages):
        if not isinstance(message, AssistantMessage):
            continue
        text = "".join(block.text for block in message.content if isinstance(block, TextContent))
        if text:
            return text
    return ""


def _limit_summary(text: str) -> str:
    if len(text) <= SUBAGENT_SUMMARY_LIMIT:
        return text
    return text[:SUBAGENT_SUMMARY_LIMIT] + "..."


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


__all__ = (
    "LEAD_NAME",
    "MAX_ACTIVE",
    "MAX_DEPTH",
    "SUBAGENT_DESCRIPTION_LIMIT",
    "SUBAGENT_SUMMARY_LIMIT",
    "AgentDescriptor",
    "AgentHandle",
    "AgentInfo",
    "AgentPreset",
    "AgentRegistry",
    "AgentRegistryError",
    "AgentScope",
    "AgentStatus",
    "AgentWaitInfo",
    "DeliveryMode",
    "SpawnMode",
    "SubagentLifecycle",
    "SubagentManager",
    "SubagentNotice",
    "SubagentStatus",
    "SubagentStreamFactory",
    "WaitStatus",
    "descriptor_event",
    "descriptors_from_events",
)
