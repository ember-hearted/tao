"""IM 聊天命令 /stop、/new、/status、/compact."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from agent.lead import LeadStore
from agent.session import SessionBackend, SessionError, SessionStore

from ..commands_lead import change_lead, lead_action, lead_text
from ..repl import compact_text
from .activity import ImActivityTracker
from .dispatcher import dispatcher_session_key
from .intake import ImMessageEvent, ImNext
from .model import ImHandled, ImOutcome, ImSessionRecord
from .sessions import ImSessionHost

type CommandReply = Callable[[ImMessageEvent, str], Awaitable[None]]
type CancelInteraction = Callable[[str], None]

_COMMANDS = frozenset({"stop", "new", "status", "compact", "lead"})
_NOTIFY_MODES = {"quiet": "安静", "standard": "标准", "verbose": "详细"}
_NOTIFY_ALIASES = {label: name for name, label in _NOTIFY_MODES.items()}


class ImCommands:
    def __init__(
        self,
        sessions: ImSessionHost,
        reply: CommandReply,
        *,
        backend: SessionBackend | None = None,
        read_only: bool = False,
        activity: ImActivityTracker | None = None,
        cancel_interaction: CancelInteraction | None = None,
    ) -> None:
        self._backend = backend
        self._read_only = read_only
        self._sessions = sessions
        self._reply = reply
        self._activity = activity
        self._cancel_interaction = cancel_interaction

    async def handle(self, event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
        command = event.message.command
        if not event.message.addressed:
            return await proceed()
        record = self._find_session(event)
        is_leader = bool(
            self._backend
            and record
            and LeadStore(self._backend.directory).leader_id
            == record.session_id.removeprefix("im-")
        )
        if is_leader and not self.lead_authorized(event):
            text = "当前私聊没有领队权限。"
        elif command is None or command.name not in _COMMANDS:
            return await proceed()
        elif command.name == "lead":
            text = self._lead(event, record, command.raw_input)
        elif command.name == "new" and is_leader:
            text = "请先用 /lead demote 将当前领队降格。"
        elif command.name == "stop":
            text = await self._stop(event, record)
        elif command.name == "new":
            text = await self._new(event, record)
        elif command.name == "compact":
            text = await self._compact(record)
        else:
            text = self._status(event, record)
        await self._reply(event, text)
        return ImHandled(by="commands")

    @staticmethod
    def lead_authorized(event: ImMessageEvent) -> bool:
        message = event.message
        return (
            message.chat.ref.type == "direct"
            and message.via == "platform"
            and not message.sender.self_
            and not message.sender.is_bot
            and message.sender.id in event.source.lead_users
            and message.sender.id in event.source.users
        )

    def _lead(self, event: ImMessageEvent, record: ImSessionRecord | None, raw: str) -> str:
        if not self.lead_authorized(event) or not self._backend:
            return "领队命令仅限获授权用户私聊。"
        store = LeadStore(self._backend.directory, backend=self._backend)
        try:
            raw = raw.strip()
            if raw in ("", "status"):
                return lead_text("status", store.snapshot())
            action, _, argument = raw.partition(" ")
            if self._read_only and raw != "notify":
                return "只读模式不允许修改领队或派工。"
            if action == "notify":
                if not record or record.owner != "dispatcher":
                    return "请在已绑定领队的私聊中设置通知。"
                mode = argument.strip().lower()
                mode = _NOTIFY_ALIASES.get(mode, mode)
                if mode and mode not in _NOTIFY_MODES:
                    return "用法 /lead notify quiet|standard|verbose (安静、标准、详细)"
                current = store.im_mode(
                    record.session_id.removeprefix("im-"), event.message.chat.key, mode or None
                )
                return f"领队通知为{_NOTIFY_MODES[current]}。用 /lead notify 安静、标准或详细切换。"
            if raw.startswith("send "):
                leader = store.leader_id
                if not leader:
                    return "工作区暂无领队。"
                store.command(
                    leader, {"action": "inbox", "text": raw[5:], "message_id": event.message.key}
                )
                return "已加入领队收件箱。"
            action = lead_action(raw)
            if not record or record.owner != "dispatcher":
                return "请先在私聊中建立普通会话。"
            session = SessionStore(
                self._backend.directory / f"{record.session_id}.jsonl",
                cwd=record.composition.cwd,
                backend=self._backend,
            )
            origin = None
            if action == "promote" and record.output == "lark" and event.source.writable:
                origin = json.dumps(event.message.origin())
            return change_lead(session, action, im_origin=origin)
        except (ValueError, OSError, SessionError) as error:
            return str(error)

    def _find_session(self, event: ImMessageEvent) -> ImSessionRecord | None:
        if event.source.dispatch is not None:
            return self._sessions.get(
                dispatcher_session_key(event.source.id, event.message.chat.key)
            )
        sessions = self._sessions.for_chat(event.message.chat.key)
        return next((record for record in sessions if record.owner != "dispatcher"), None)

    async def _stop(
        self,
        event: ImMessageEvent,
        record: ImSessionRecord | None,
    ) -> str:
        if self._cancel_interaction is not None:
            self._cancel_interaction(event.message.chat.key)
        if record is None:
            return "当前聊天还没有会话。"
        stopped = await self._sessions.stop(record.session_id)
        return "已停止当前轮次。" if stopped else "当前没有运行中的轮次。"

    async def _new(
        self,
        event: ImMessageEvent,
        record: ImSessionRecord | None,
    ) -> str:
        if self._cancel_interaction is not None:
            self._cancel_interaction(event.message.chat.key)
        if record is None:
            return "当前聊天还没有会话。"
        replaced = await self._sessions.reset(record.key, "command:new")
        if replaced is None:
            return "当前聊天还没有会话。"
        return "已开始新会话。"

    async def _compact(self, record: ImSessionRecord | None) -> str:
        if record is None:
            return "当前聊天还没有会话。"
        try:
            result = await self._sessions.compact(record.session_id)
        except Exception as error:
            return f"压缩失败: {error}"
        return compact_text(result)

    def _status(self, event: ImMessageEvent, record: ImSessionRecord | None) -> str:
        if record is None:
            return "当前聊天还没有会话。"
        running = self._activity.running(record.session_id) if self._activity is not None else False
        state = "运行中" if running else "空闲"
        return (
            f"会话: {record.session_id}\n"
            f"代际: {record.generation}\n"
            f"状态: {state}\n"
            f"待投递: {self._sessions.pending_deliveries(record.session_id)}"
        )


__all__ = ("CancelInteraction", "CommandReply", "ImCommands")
