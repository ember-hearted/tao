"""IM 聊天命令 /stop、/new、/status、/compact."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..repl import compact_text
from .activity import ImActivityTracker
from .dispatcher import dispatcher_session_key
from .intake import ImMessageEvent, ImNext
from .model import ImHandled, ImOutcome, ImSessionRecord
from .sessions import ImSessionHost

type CommandReply = Callable[[ImMessageEvent, str], Awaitable[None]]
type CancelInteraction = Callable[[str], None]

_COMMANDS = frozenset({"stop", "new", "status", "compact"})


class ImCommands:
    def __init__(
        self,
        sessions: ImSessionHost,
        reply: CommandReply,
        *,
        activity: ImActivityTracker | None = None,
        cancel_interaction: CancelInteraction | None = None,
    ) -> None:
        self._sessions = sessions
        self._reply = reply
        self._activity = activity
        self._cancel_interaction = cancel_interaction

    async def handle(self, event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
        command = event.message.command
        if command is None or command.name not in _COMMANDS or not event.message.addressed:
            return await proceed()
        record = self._find_session(event)
        if command.name == "stop":
            text = await self._stop(event, record)
        elif command.name == "new":
            text = await self._new(event, record)
        elif command.name == "compact":
            text = await self._compact(record)
        else:
            text = self._status(event, record)
        await self._reply(event, text)
        return ImHandled(by="commands")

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
