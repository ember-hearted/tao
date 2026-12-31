"""Inbound intake: dedupe, admission, durable storage, ordered dispatch, outbound echo."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import cast

from agent.im import ImError
from ai.message import JsonValue

from .config import ImConfig
from .model import (
    ChatRef,
    ImChat,
    ImCommand,
    ImIgnored,
    ImMentions,
    ImMessage,
    ImMessageDraft,
    ImOutcome,
    ImQuote,
    ImSourceConfig,
    ImUser,
    StoredEvent,
    im_message_key,
)
from .serial import WriteQueue
from .sources import ImSourceRegistry, admits_chat, admitting_source, allows, chat_of
from .store import ImStore, StoredMessage, input_bytes

DELIVERY_ENVELOPE_BYTES = 512
OWN_ENVELOPE_BYTES = 1024

type ImNext = Callable[[], Awaitable[ImOutcome]]
type ImMessageListener = Callable[[ImMessageEvent, ImNext], Awaitable[ImOutcome]]
type UnhandledHandler = Callable[[ImMessageEvent], Awaitable[ImOutcome]]


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class ImInboundEvent:
    bot: str
    self_id: str
    event_id: str | None
    message_id: str
    chat: ChatRef
    sender: ImUser
    text: str
    time: int
    aliases: tuple[str, ...] = ()
    quote: ImQuote | None = None
    mentions: ImMentions = field(default_factory=ImMentions)
    content: JsonValue = None
    referrer: JsonValue = None

    def to_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "bot": self.bot,
            "self_id": self.self_id,
            "event_id": self.event_id,
            "message_id": self.message_id,
            "chat": self.chat.to_payload(),
            "sender": self.sender.to_payload(),
            "text": self.text,
            "time": self.time,
            "aliases": list(self.aliases),
            "mentions": self.mentions.to_payload(),
            "content": self.content,
            "referrer": self.referrer,
        }
        if self.quote is not None:
            payload["quote"] = self.quote.to_payload()
        return payload


@dataclass(frozen=True, slots=True)
class ImOutboundEvent:
    bot: str
    self_id: str
    message_id: str
    chat: ChatRef
    text: str
    time: int
    self_name: str | None = None
    aliases: tuple[str, ...] = ()
    quote: ImQuote | None = None
    content: JsonValue = None
    referrer: JsonValue = None


@dataclass(frozen=True, slots=True)
class ImMessageEvent:
    message: ImMessage
    source: ImSourceConfig


def parse_command(text: str) -> ImCommand | None:
    stripped = text.lstrip()
    if not stripped.startswith("/"):
        return None
    head, separator, tail = stripped.partition(" ")
    name = head[1:]
    if not name or not all(char.isalnum() or char in "_.-" for char in name):
        return None
    if separator == "" and tail == "":
        return ImCommand(name=name, raw_input="")
    return ImCommand(name=name, raw_input=tail if separator else "")


def canonical_json(value: JsonValue) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(event: ImInboundEvent) -> str:
    payload: JsonValue = cast(JsonValue, event.to_payload())
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _draft_of(event: ImInboundEvent, source: ImSourceConfig) -> ImMessageDraft:
    command_text = event.text
    if event.mentions.self_:
        stripped = command_text.lstrip()
        if stripped.startswith("@"):
            parts = stripped.split(maxsplit=1)
            if len(parts) == 2:
                command_text = parts[1]
    command = parse_command(command_text)
    addressed = event.chat.type == "direct" or event.mentions.self_
    return ImMessageDraft(
        key=im_message_key(event.bot, event.message_id),
        chat=chat_of(event.bot, event.chat, source),
        sender=event.sender,
        text=event.text,
        time=event.time,
        via="platform",
        aliases=event.aliases,
        quote=event.quote,
        mentions=event.mentions,
        addressed=addressed,
        command=command,
        content=event.content,
        referrer=event.referrer,
    )


async def ensure_parent_chat(store: ImStore, chat: ImChat) -> None:
    if chat.ref.type != "thread" or chat.ref.parent is None or chat.parent is None:
        return
    if store.chat(chat.parent) is not None:
        return
    await store.touch_chat(
        ImChat(
            key=chat.parent,
            bot=chat.bot,
            ref=chat.ref.parent,
            source=chat.source,
        )
    )


def _admit_event(
    sources: list[ImSourceConfig],
    event: ImInboundEvent,
) -> ImSourceConfig | None:
    return next(
        (
            source
            for source in sources
            if admits_chat(source, event.bot, event.chat) and allows(source.users, event.sender.id)
        ),
        None,
    )


def _admit_stored(
    sources: list[ImSourceConfig],
    message: ImMessage,
) -> ImSourceConfig | None:
    return next(
        (
            source
            for source in sources
            if admits_chat(source, message.chat.bot, message.chat.ref)
            and allows(source.users, message.sender.id)
        ),
        None,
    )


class ImIntake:
    def __init__(
        self,
        config: ImConfig,
        store: ImStore,
        sources: ImSourceRegistry,
        *,
        unhandled: UnhandledHandler | None = None,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self.config = config
        self.store = store
        self.sources = sources
        self._unhandled = unhandled
        self._clock = clock
        self._listeners: list[ImMessageListener] = []
        self._writes = WriteQueue()
        self._receiving: set[asyncio.Task[None]] = set()
        self._draining: dict[str, asyncio.Task[None]] = {}
        self._more: set[str] = set()
        self._held = False
        self._disposed = False

    def on_message(
        self,
        listener: ImMessageListener,
        *,
        prepend: bool = False,
    ) -> Callable[[], None]:
        if prepend:
            self._listeners.insert(0, listener)
        else:
            self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    async def receive(self, event: ImInboundEvent) -> None:
        task = asyncio.create_task(self._receive_frame(event), name="tao-im-receive")
        self._receiving.add(task)
        try:
            await task
        finally:
            self._receiving.discard(task)

    async def _receive_frame(self, event: ImInboundEvent) -> None:
        if self._disposed:
            raise ImError("unavailable", "IM intake is shutting down; frame was not stored")
        if event.sender.id == event.self_id:
            return
        event_key = f"{event.bot}|{event.event_id or event.message_id}"
        digest = _digest(event)
        known = self.store.event(event_key)
        if known is not None:
            if known.digest != digest:
                logging.getLogger(__name__).warning(
                    "IM event %s redelivered with a different payload; first delivery stands",
                    event_key,
                )
            self.pump()
            return
        source = _admit_event(self.sources.list(), event)
        draft = None if source is None else _draft_of(event, source)
        if (
            draft is not None
            and source is not None
            and source.store == "addressed"
            and not draft.addressed
        ):
            draft = None
        await self._writes.run(lambda: self._accept(event_key, digest, draft))
        self.pump()

    async def _accept(
        self,
        event_key: str,
        digest: str,
        draft: ImMessageDraft | None,
    ) -> None:
        if self.store.event(event_key) is not None:
            return
        received_at = self._clock()
        if draft is None:
            await self.store.remember(
                event_key,
                StoredEvent(digest=digest, received_at=received_at),
            )
            return
        payload: JsonValue = cast(JsonValue, draft.to_payload())
        size = input_bytes(payload)
        if size + DELIVERY_ENVELOPE_BYTES > self.config.max_input_bytes:
            logging.getLogger(__name__).warning(
                "IM message %s is %s bytes, over maxInputBytes (%s); acknowledged without "
                "dispatching",
                draft.key,
                size,
                self.config.max_input_bytes,
            )
            await self.store.remember(
                event_key,
                StoredEvent(digest=digest, received_at=received_at),
            )
            return
        await ensure_parent_chat(self.store, draft.chat)
        await self.store.touch_chat(draft.chat)
        stored = await self.store.put(draft, "pending")
        await self.store.remember(
            event_key,
            StoredEvent(digest=digest, message=stored.key, received_at=received_at),
        )

    async def outbound(self, event: ImOutboundEvent) -> ImMessage | None:
        if self._disposed:
            raise ImError("unavailable", "IM intake is shutting down; outbound was not stored")
        source = admitting_source(self.sources.list(), event.bot, event.chat)
        if source is None:
            return None
        draft = self._outbound_draft(event, source)
        bounded = self._bounded_own(draft)
        await ensure_parent_chat(self.store, bounded.chat)
        await self.store.touch_chat(bounded.chat)
        return await self.store.put(bounded, "none")

    def _outbound_draft(
        self,
        event: ImOutboundEvent,
        source: ImSourceConfig,
    ) -> ImMessageDraft:
        return ImMessageDraft(
            key=im_message_key(event.bot, event.message_id),
            chat=chat_of(event.bot, event.chat, source),
            sender=ImUser(
                id=event.self_id,
                name=event.self_name,
                is_bot=True,
                self_=True,
            ),
            text=event.text,
            time=event.time,
            via="self",
            aliases=event.aliases,
            quote=event.quote,
            mentions=ImMentions(),
            addressed=False,
            content=event.content,
            referrer=event.referrer,
        )

    def _bounded_own(self, draft: ImMessageDraft) -> ImMessageDraft:
        payload: JsonValue = cast(JsonValue, draft.to_payload())
        budget = self.config.max_input_bytes
        if input_bytes(payload) <= budget:
            return draft
        room = max(1, (budget - OWN_ENVELOPE_BYTES) // 2)
        bounded = self._headed(draft, room)
        while input_bytes(cast(JsonValue, bounded.to_payload())) > budget and room > 1:
            room //= 2
            bounded = self._headed(draft, room)
        logging.getLogger(__name__).warning(
            "IM own message %s over maxInputBytes (%s); only its text head is stored",
            draft.key,
            budget,
        )
        return bounded

    def _headed(self, draft: ImMessageDraft, room: int) -> ImMessageDraft:
        text = draft.text
        encoded = text.encode("utf-8")
        head = encoded[:room].decode("utf-8", errors="ignore")
        return ImMessageDraft(
            key=draft.key,
            chat=draft.chat,
            sender=draft.sender,
            text=head,
            time=draft.time,
            via=draft.via,
            aliases=draft.aliases,
            quote=draft.quote,
            mentions=draft.mentions,
            addressed=draft.addressed,
            command=draft.command,
            content={"type": "text", "text": head},
            referrer=draft.referrer,
        )

    def hold(self) -> None:
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        self.pump()

    def pump(self) -> None:
        if self._disposed or self._held:
            return
        pending = self.store.pending()
        if not pending:
            return
        chats: dict[str, list[StoredMessage]] = {}
        for state in pending:
            chats.setdefault(state.message.chat.key, []).append(state)
        for chat in chats:
            if chat in self._draining:
                self._more.add(chat)
                continue
            self._start_drain(chat)

    def _start_drain(self, chat: str) -> None:
        task = asyncio.create_task(self._drain_chat(chat), name=f"tao-im-drain-{chat}")
        self._draining[chat] = task

        def done(finished: asyncio.Task[None]) -> None:
            if self._draining.get(chat) is finished:
                self._draining.pop(chat, None)
            more = chat in self._more
            self._more.discard(chat)
            if more and not self._disposed:
                self.pump()

        task.add_done_callback(done)

    async def _drain_chat(self, chat: str) -> None:
        while not self._disposed:
            pending = [state for state in self.store.pending() if state.message.chat.key == chat]
            if not pending:
                return
            settled = await self._dispatch(pending[0])
            if not settled:
                return

    async def _dispatch(self, state: StoredMessage) -> bool:
        message = state.message
        source = self._source_for(message)
        if source is None:
            if self.sources.waiting(self._clock()):
                return False
            await self.store.settle(
                message.key,
                ImIgnored(reason=f"source {message.chat.source} removed"),
            )
            return True
        event = ImMessageEvent(message=message, source=source)
        try:
            outcome = await self._waterfall(event, 0)
            await self.store.settle(message.key, outcome)
            return True
        except ImError as error:
            if error.code == "capacity" and error.permanent:
                logging.getLogger(__name__).warning(
                    "IM message %s cannot be dispatched and was dropped: %s",
                    message.key,
                    error.message,
                )
                try:
                    await self.store.settle(
                        message.key,
                        ImIgnored(reason=error.message),
                    )
                except ImError:
                    logging.getLogger(__name__).exception(
                        "IM message %s could not be settled",
                        message.key,
                    )
                    return False
                return True
            logging.getLogger(__name__).warning(
                "IM message %s was not dispatched and stays pending: %s",
                message.key,
                error.message,
            )
            return False
        except Exception as error:
            logging.getLogger(__name__).warning(
                "IM message %s was not dispatched and stays pending: %s",
                message.key,
                error,
            )
            return False

    def _source_for(self, message: ImMessage) -> ImSourceConfig | None:
        sources = self.sources.list()
        by_id = self.sources.get(message.chat.source)
        if (
            by_id is not None
            and admits_chat(by_id, message.chat.bot, message.chat.ref)
            and allows(by_id.users, message.sender.id)
        ):
            return by_id
        return _admit_stored(sources, message)

    async def _waterfall(self, event: ImMessageEvent, index: int) -> ImOutcome:
        if index >= len(self._listeners):
            if self._unhandled is not None:
                return await self._unhandled(event)
            return ImIgnored()
        listener = self._listeners[index]

        async def proceed() -> ImOutcome:
            return await self._waterfall(event, index + 1)

        return await listener(event, proceed)

    async def idle(self) -> None:
        while self._draining:
            tasks = list(self._draining.values())
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)
            self._draining = {
                chat: task for chat, task in self._draining.items() if not task.done()
            }

    async def dispose(self) -> None:
        self._disposed = True
        receiving = list(self._receiving)
        if receiving:
            await asyncio.gather(*receiving, return_exceptions=True)
        await self._writes.drain()
        await self.idle()


__all__ = (
    "DELIVERY_ENVELOPE_BYTES",
    "ImInboundEvent",
    "ImIntake",
    "ImMessageEvent",
    "ImMessageListener",
    "ImNext",
    "ImOutboundEvent",
    "canonical_json",
    "ensure_parent_chat",
    "parse_command",
)
