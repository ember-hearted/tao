"""Durable message store with per-chat seq, dedupe, retention and history."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from agent.im import ImError
from ai.message import JsonValue

from .model import (
    ImChat,
    ImDispatchState,
    ImMessage,
    ImMessageDraft,
    ImOutcome,
    StoredEvent,
    im_message_key,
    message_from_draft,
    outcome_from_payload,
    outcome_to_payload,
)
from .serial import WriteQueue

RECENT_OUTCOMES = 100


def input_bytes(value: JsonValue) -> int:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(raw.encode("utf-8"))


def _obj(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ImError("persistence", f"{what} 必须是对象")
    return cast(dict[str, JsonValue], value)


def _int(data: Mapping[str, JsonValue], key: str, what: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ImError("persistence", f"{what}.{key} 必须是整数")
    return value


def _str(data: Mapping[str, JsonValue], key: str, what: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ImError("persistence", f"{what}.{key} 必须是字符串")
    return value


def _optional_str(data: Mapping[str, JsonValue], key: str, what: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ImError("persistence", f"{what}.{key} 必须是字符串")
    return value


@dataclass(frozen=True, slots=True)
class StoredMessage:
    message: ImMessage
    dispatch: ImDispatchState
    stored_at: int
    outcome: ImOutcome | None = None

    def to_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "message": self.message.to_payload(),
            "dispatch": self.dispatch,
            "stored_at": self.stored_at,
        }
        if self.outcome is not None:
            payload["outcome"] = outcome_to_payload(self.outcome)
        return payload

    @classmethod
    def from_payload(cls, value: JsonValue) -> StoredMessage:
        data = _obj(value, "stored_message")
        dispatch = _str(data, "dispatch", "stored_message")
        if dispatch not in ("pending", "done", "none"):
            raise ImError("persistence", f"未知 stored_message.dispatch: {dispatch}")
        outcome_raw = data.get("outcome")
        return cls(
            message=ImMessage.from_payload(data.get("message", None)),
            dispatch=dispatch,
            stored_at=_int(data, "stored_at", "stored_message"),
            outcome=None if outcome_raw is None else outcome_from_payload(outcome_raw),
        )


def _now_ms() -> int:
    return int(time.time() * 1000)


class ImStore:
    def __init__(
        self,
        root: str | Path,
        *,
        max_records: int = 10_000,
        retention_ms: int = 30 * 86_400_000,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self.root = Path(root)
        self.path = self.root / "messages.json"
        self.max_records = max_records
        self.retention_ms = retention_ms
        self._clock = clock
        self._chats: dict[str, tuple[ImChat, int]] = {}
        self._events: dict[str, StoredEvent] = {}
        self._records: dict[str, StoredMessage] = {}
        self._aliases: dict[str, str] = {}
        self._chat_messages: dict[str, list[ImMessage]] = {}
        self._recent_outcomes: list[tuple[str, ImOutcome, int]] = []
        self._writes = WriteQueue()
        self._open = False

    def now(self) -> int:
        return self._clock()

    async def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._chats.clear()
        self._events.clear()
        self._records.clear()
        self._aliases.clear()
        self._chat_messages.clear()
        self._recent_outcomes.clear()
        if self.path.exists():
            self._load()
        self._open = True

    async def dispose(self) -> None:
        self._open = False
        await self._writes.drain()

    def _load(self) -> None:
        try:
            raw: JsonValue = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ImError("persistence", f"读不了 IM 消息库 {self.path}: {error}") from error
        if not isinstance(raw, dict):
            raise ImError("persistence", "IM 消息库顶层必须是对象")
        data = cast(dict[str, JsonValue], raw)
        chats_raw = data.get("chats")
        if isinstance(chats_raw, dict):
            for key, value in cast(dict[str, JsonValue], chats_raw).items():
                entry = _obj(value, "chat_entry")
                chat = ImChat.from_payload(entry.get("chat", None))
                seq_raw = entry.get("seq", None)
                if not isinstance(seq_raw, int) or isinstance(seq_raw, bool):
                    raise ImError("persistence", "chat_entry.seq 必须是整数")
                self._chats[key] = (chat, seq_raw)
        messages_raw = data.get("messages")
        if isinstance(messages_raw, dict):
            for key, value in cast(dict[str, JsonValue], messages_raw).items():
                record = StoredMessage.from_payload(value)
                self._records[key] = record
                self._index_aliases(record.message)
                self._chat_messages.setdefault(record.message.chat.key, []).append(record.message)
        events_raw = data.get("events")
        if isinstance(events_raw, dict):
            for key, value in cast(dict[str, JsonValue], events_raw).items():
                self._events[key] = StoredEvent.from_payload(value)
        for messages in self._chat_messages.values():
            messages.sort(key=lambda message: message.seq)

    def _snapshot(self) -> dict[str, JsonValue]:
        return {
            "version": 1,
            "chats": {
                key: {
                    "chat": chat.to_payload(seq, 0),
                    "seq": seq,
                }
                for key, (chat, seq) in sorted(self._chats.items())
            },
            "messages": {key: record.to_payload() for key, record in sorted(self._records.items())},
            "events": {key: event.to_payload() for key, event in sorted(self._events.items())},
        }

    def _persist(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(
            json.dumps(self._snapshot(), ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temp, self.path)

    def _require_open(self) -> None:
        if not self._open:
            raise ImError("unavailable", "IM 消息库未打开")

    def _is_current(self, chat: ImChat) -> bool:
        known = self._chats.get(chat.key)
        if known is None:
            return False
        current = known[0]
        return (
            current.bot == chat.bot
            and current.source == chat.source
            and current.parent == chat.parent
            and current.root_message == chat.root_message
            and current.ref == chat.ref
        )

    async def touch_chat(self, chat: ImChat) -> None:
        self._require_open()
        if self._is_current(chat):
            return

        async def operation() -> None:
            if self._is_current(chat):
                return
            previous = self._chats.get(chat.key)
            self._chats[chat.key] = (chat, 0 if previous is None else previous[1])
            self._persist()

        await self._writes.run(operation)

    def chat(self, key: str) -> ImChat | None:
        entry = self._chats.get(key)
        return None if entry is None else entry[0]

    def all_chats(self) -> list[ImChat]:
        return [chat for chat, _ in self._chats.values()]

    def chat_seq(self, key: str) -> int:
        entry = self._chats.get(key)
        return 0 if entry is None else entry[1]

    async def put(self, draft: ImMessageDraft, dispatch: ImDispatchState) -> ImMessage:
        self._require_open()

        async def operation() -> ImMessage:
            known = self._records.get(draft.key)
            if known is not None:
                if (
                    dispatch == "pending"
                    and known.dispatch == "none"
                    and known.message.via != "self"
                ):
                    promoted = StoredMessage(
                        message=known.message,
                        dispatch="pending",
                        stored_at=known.stored_at,
                        outcome=known.outcome,
                    )
                    self._records[draft.key] = promoted
                    self._persist()
                return known.message
            self._evict(draft.chat.key)
            stored_at = self._clock()
            seq = self.chat_seq(draft.chat.key) + 1
            message = message_from_draft(draft, seq)
            chat = draft.chat
            self._chats[chat.key] = (chat, seq)
            self._records[draft.key] = StoredMessage(
                message=message,
                dispatch=dispatch,
                stored_at=stored_at,
            )
            self._index_aliases(message)
            self._chat_messages.setdefault(chat.key, []).append(message)
            self._persist()
            return message

        return await self._writes.run(operation)

    def _evict(self, chat_key: str) -> None:
        messages = self._chat_messages.get(chat_key)
        if messages is None:
            return
        while len(messages) >= self.max_records:
            victim = next(
                (
                    message
                    for message in messages
                    if self._records.get(message.key) is not None
                    and self._records[message.key].dispatch != "pending"
                ),
                None,
            )
            if victim is None:
                raise ImError(
                    "capacity",
                    f"IM chat {chat_key} holds {len(messages)} messages awaiting dispatch",
                )
            self._records.pop(victim.key, None)
            self._drop_aliases(victim)
            messages.remove(victim)

    async def settle(self, key: str, outcome: ImOutcome) -> None:
        self._require_open()

        async def operation() -> None:
            record = self._records.get(key)
            if record is None:
                raise ImError("persistence", f"IM message {key} is no longer stored")
            self._records[key] = StoredMessage(
                message=record.message,
                dispatch="done",
                stored_at=record.stored_at,
                outcome=outcome,
            )
            self._recent_outcomes.append((key, outcome, self._clock()))
            if len(self._recent_outcomes) > RECENT_OUTCOMES:
                del self._recent_outcomes[: len(self._recent_outcomes) - RECENT_OUTCOMES]
            self._persist()

        await self._writes.run(operation)

    def pending(self) -> list[StoredMessage]:
        states = [record for record in self._records.values() if record.dispatch == "pending"]
        states.sort(key=lambda state: (state.message.chat.key, state.message.seq))
        return states

    def state(self, key: str) -> StoredMessage | None:
        return self._records.get(key)

    def recent(self, limit: int) -> list[tuple[str, ImOutcome, int]]:
        if limit <= 0:
            return []
        return list(self._recent_outcomes[-limit:])

    def event(self, key: str) -> StoredEvent | None:
        return self._events.get(key)

    async def remember(self, key: str, event: StoredEvent) -> None:
        self._require_open()

        async def operation() -> None:
            self._events[key] = event
            self._persist()

        await self._writes.run(operation)

    async def sweep(self, now: int) -> None:
        self._require_open()

        async def operation() -> None:
            cutoff = now - self.retention_ms
            expired = [
                record.message
                for record in self._records.values()
                if record.dispatch != "pending" and record.stored_at < cutoff
            ]
            expired_events = [
                key for key, event in self._events.items() if event.received_at < cutoff
            ]
            if not expired and not expired_events:
                return
            for message in expired:
                self._records.pop(message.key, None)
                self._drop_aliases(message)
            if expired:
                for chat_key, messages in self._chat_messages.items():
                    kept = [message for message in messages if message.key in self._records]
                    self._chat_messages[chat_key] = kept
            for key in expired_events:
                self._events.pop(key, None)
            self._persist()

        await self._writes.run(operation)

    def after(
        self,
        chat: str,
        seq: int,
        limit: int,
        keep: Callable[[ImMessage], bool] | None = None,
    ) -> list[ImMessage]:
        messages = self._chat_messages.get(chat)
        if not messages or limit <= 0:
            return []
        selected = [message for message in messages if message.seq > seq]
        if keep is None:
            return selected[:limit]
        result: list[ImMessage] = []
        for message in selected:
            if keep(message):
                result.append(message)
                if len(result) == limit:
                    break
        return result

    def before(
        self,
        chat: str,
        seq: int,
        limit: int,
        keep: Callable[[ImMessage], bool] | None = None,
    ) -> list[ImMessage]:
        messages = self._chat_messages.get(chat)
        if not messages or limit <= 0:
            return []
        selected = [message for message in messages if message.seq < seq]
        if keep is None:
            return selected[-limit:]
        result: list[ImMessage] = []
        for message in reversed(selected):
            if keep(message):
                result.append(message)
                if len(result) == limit:
                    break
        result.reverse()
        return result

    def get(self, key: str) -> ImMessage | None:
        record = self._records.get(key)
        if record is not None:
            return record.message
        canonical = self._aliases.get(key)
        if canonical is None:
            return None
        aliased = self._records.get(canonical)
        return None if aliased is None else aliased.message

    def latest(self, chat: str) -> ImMessage | None:
        messages = self._chat_messages.get(chat)
        return None if not messages else messages[-1]

    def _index_aliases(self, message: ImMessage) -> None:
        for alias in message.aliases:
            self._aliases[im_message_key(message.chat.bot, alias)] = message.key

    def _drop_aliases(self, message: ImMessage) -> None:
        for alias in message.aliases:
            self._aliases.pop(im_message_key(message.chat.bot, alias), None)


__all__ = ("ImStore", "StoredMessage", "input_bytes")
