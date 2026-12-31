"""通用 agent 的长期宿主: 定时任务与 IM 的后台投递.

宿主只在长驻外壳 (run / serve) 里启动; print 仍然可以创建/查看任务与操作 IM,
但不会在进程退出后继续投递. 后台投递为每个目标会话新建一次 GeneralAgent,
并通过每会话一把 asyncio 锁串行跑轮次; 助手文本只落在会话里, 不会自动发到 IM.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from agent.ask_user import Interaction
from agent.general import GeneralAgent
from agent.im import FileImAdapter, ImMessage, ImService
from agent.lead import Delivery
from agent.permissions import ApprovalMode
from agent.profile import AgentProfile
from agent.schedule import ScheduledTask, ScheduleService
from agent.schedule.service import SkipDelivery
from agent.session import (
    JsonlBackend,
    SessionBackend,
    SessionError,
    SessionStore,
    new_session_id,
)
from agent.skills import SkillCatalog
from ai.stream import StreamFn

from .agents import build_general_agent
from .lead import LeadResult, LeadService, result_text
from .schedule import run_precheck
from .settings import DEFAULT_APPROVAL, ApprovalDefaults, auto_title_config

type StreamFactory = Callable[[str, str], StreamFn]


def schedule_prompt(task: ScheduledTask) -> str:
    return f"[SCHEDULE REMINDER]\nThis is a scheduled message from the user.\n\n{task.prompt}"


class AgentHost:
    """工作区的后台服务: 持久定时任务库 + IM 消息库 + 文件适配器."""

    def __init__(
        self,
        *,
        profile: AgentProfile,
        provider: str,
        model: str,
        cwd: str,
        system: str = "",
        approval: ApprovalMode = DEFAULT_APPROVAL,
        approval_locked: bool = False,
        sandbox: bool = False,
        extensions: Sequence[str] = (),
        skills: SkillCatalog | None = None,
        thinking: str | None = None,
        stream_factory: StreamFactory | None = None,
        session_backend: SessionBackend | None = None,
        default_schedule_target: Literal["new_once", "session"] = "new_once",
    ) -> None:
        self.profile = profile
        self.session_backend = session_backend or JsonlBackend()
        self.provider = provider
        self.model = model
        self.cwd = cwd
        self.system = system
        self.approval: ApprovalMode = approval
        self.approval_locked = approval_locked
        self.sandbox = sandbox
        self.extensions = tuple(extensions)
        self.skills = skills
        self.thinking = thinking
        self._stream_factory = stream_factory
        root = Path(cwd).resolve() / ".tao"
        self.schedule = ScheduleService(
            root / "schedule.json",
            default_tool_target=default_schedule_target,
            run_precheck=self._check_schedule,
        )
        self.im_root = root / "im"
        self.im = ImService(self.im_root, session_dir=self.session_backend.directory)
        self.im.register_adapter(FileImAdapter(self.im_root), default=True)
        self.im.set_inbound_handler(self._on_im_message)
        self._locks: dict[str, asyncio.Lock] = {}
        self._schedule_task: asyncio.Task[None] | None = None
        self._started = False
        self.last_error: str | None = None
        self.lead_service = LeadService(self.session_backend, self._deliver_lead)

    async def _deliver_lead(self, item: Delivery) -> LeadResult:
        runtime = self._build_runtime(item.path)
        try:
            async for _ in runtime.run(item.prompt(), trusted_input=False):
                pass
            return result_text(runtime)
        finally:
            await runtime.close()

    @property
    def started(self) -> bool:
        return self._started

    @property
    def can_start(self) -> bool:
        """没有流工厂时只能提供工具, 不能后台驱动模型."""
        return self._stream_factory is not None

    async def start(self) -> None:
        """在当前事件循环里启动 IM 适配器与定时任务循环; 可重复调用."""
        if self._started:
            return
        if self._stream_factory is None:
            raise RuntimeError("AgentHost 没有流工厂, 不能后台投递")
        self._started = True
        if self.profile.im:
            await self.im.start()
        if self.profile.schedule:
            self._schedule_task = asyncio.create_task(
                self.schedule.run_forever(self._deliver_schedule), name="tao-schedule"
            )

    async def stop(self) -> None:
        """停止后台任务并取消调度循环; 可重复调用."""
        if not self._started:
            return
        self._started = False
        await self.lead_service.stop()
        task = self._schedule_task
        self._schedule_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self.profile.im:
            await self.im.stop()

    def _base(self, cwd: str | None) -> Path:
        raw = Path(cwd) if cwd is not None else Path(self.cwd)
        if raw.is_absolute():
            return raw
        return (Path(self.cwd).resolve() / raw).resolve()

    def _new_session_path(self, cwd: str | None, prefix: str) -> Path:
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        directory = self.session_backend.directory
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{prefix}-{stamp}-{new_session_id()}.jsonl"

    def _resolve_session_path(self, raw: str, cwd: str | None) -> Path:
        path = Path(raw)
        if path.is_absolute():
            return path
        return self._base(cwd) / path

    def _find_session_path(self, session_id: str, cwd: str | None) -> Path:
        """按会话 header id 找回已有会话文件; 会话改名后仍能命中."""
        base = self._base(cwd)
        for _, _, path, _ in sorted(self.session_backend.files(archived=None), reverse=True):
            try:
                header = SessionStore(path, cwd=str(base), backend=self.session_backend).header
            except (OSError, SessionError):
                continue
            if header is not None and header.id == session_id:
                return path
        raise RuntimeError(f"找不到会话 id={session_id}")

    async def _run_turn(self, session_path: Path, text: str) -> None:
        """在一个独立会话里跑一轮; 同一会话路径串行, 不把输出发往外部."""
        key = str(session_path.resolve())
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        async with lock:
            runtime = self._build_runtime(session_path)
            try:
                async for _event in runtime.run(text, trusted_input=False):
                    pass
            finally:
                await runtime.close()
            if runtime.error_message is not None:
                self.last_error = runtime.error_message

    def effective_approval(self, cwd: str | None = None) -> ApprovalMode:
        if self.approval_locked:
            return self.approval
        return ApprovalDefaults.load(cwd or self.cwd, self.approval).effective

    def build_runtime_with(
        self,
        session: SessionStore,
        *,
        profile: AgentProfile | None = None,
        provider: str | None = None,
        model: str | None = None,
        cwd: str | None = None,
        system: str | None = None,
        skills: SkillCatalog | None = None,
        interaction: Interaction | None = None,
        use_legacy_im: bool = True,
    ) -> GeneralAgent:
        """按指定会话与组合覆盖构造 GeneralAgent, 供新 IM 与后台任务复用."""
        if self._stream_factory is None:
            raise RuntimeError("AgentHost 没有流工厂")
        resolved_provider = self.provider if provider is None else provider
        resolved_model = self.model if model is None else model
        resolved_cwd = self.cwd if cwd is None else cwd
        resolved_profile = self.profile if profile is None else profile
        resolved_system = self.system if system is None else system
        stream = self._stream_factory(resolved_provider, resolved_model)
        enabled, rounds = auto_title_config()
        return build_general_agent(
            profile=resolved_profile,
            stream=stream,
            provider=resolved_provider,
            model=resolved_model,
            cwd=resolved_cwd,
            system=resolved_system,
            approval=self.effective_approval(resolved_cwd),
            sandbox=self.sandbox,
            extensions=self.extensions,
            skills=self.skills if skills is None else skills,
            thinking=self.thinking,
            session=session,
            interaction=interaction,
            stream_factory=self._stream_factory,
            schedule=self.schedule,
            im=self.im if use_legacy_im else None,
            auto_title_rounds=rounds if enabled else None,
        )

    def _build_runtime(self, session_path: Path) -> GeneralAgent:
        return self.build_runtime_with(
            SessionStore(session_path, cwd=self.cwd, backend=self.session_backend)
        )

    def im_schedule_path(self, task: ScheduledTask) -> Path | None:
        """IM 文件名带 im-, 工具自动绑定的 header id 只有后面的 32 位。"""
        target = task.target
        if target.kind != "session":
            return None
        if target.session_path is not None:
            path = self._resolve_session_path(target.session_path, target.cwd)
            if path.parent.resolve() == self.session_backend.directory.resolve() and re.fullmatch(
                r"im-[0-9a-f]{32}\.jsonl", path.name
            ):
                return path
        elif target.session_id and re.fullmatch(r"(?:im-)?[0-9a-f]{32}", target.session_id):
            ident = target.session_id.removeprefix("im-")
            path = self.session_backend.directory / f"im-{ident}.jsonl"
            if self.session_backend.exists(path):
                return path
        return None

    async def check_schedule_command(self, task: ScheduledTask) -> str | None:
        assert task.precheck is not None
        return await run_precheck(
            task.precheck,
            cwd=self.cwd,
            profile=self.profile,
            approval=self.effective_approval(),
            sandbox=self.sandbox,
        )

    async def _check_schedule(self, task: ScheduledTask) -> str | None:
        if self.im_schedule_path(task) is not None:
            raise SkipDelivery
        return await self.check_schedule_command(task)

    async def _deliver_schedule(self, task: ScheduledTask) -> str:
        if self.im_schedule_path(task) is not None:
            raise SkipDelivery
        target = task.target
        if target.kind == "session":
            if target.session_path is not None:
                session_path = self._resolve_session_path(target.session_path, target.cwd)
            elif target.session_id is not None:
                session_path = self._find_session_path(target.session_id, target.cwd)
            else:
                raise RuntimeError("session 目标缺少 session_path 或 session_id")
        else:
            session_path = self._new_session_path(target.cwd, f"schedule-{task.id}")
        await self._run_turn(session_path, schedule_prompt(task))
        return str(session_path)

    async def _on_im_message(self, chat: str, message: ImMessage, session_path: str) -> None:
        path = self._resolve_session_path(session_path, None)
        text = (
            "[IM MESSAGE]\n"
            f"chat={chat}\n"
            f"message_id={message.id}\n"
            f"sender={message.sender}\n\n"
            f"{message.text}\n\n"
            "Your final text is private. To answer in IM, call im_reply or im_send "
            f"and pass chat={chat}."
        )
        await self._run_turn(path, text)


__all__ = ("AgentHost", "StreamFactory", "schedule_prompt")
