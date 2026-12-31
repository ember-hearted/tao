"""Admission rules and chat matching for the platform-neutral IM host."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from agent.im import ImError

from .model import (
    ChatRef,
    ImChat,
    ImSourceConfig,
    ImSourceDispatch,
    im_chat_key,
    im_message_key,
)


class ImSourceRegistryHost(Protocol):
    def validate_source(self, source: ImSourceConfig) -> None: ...

    def source_changed(self, source: ImSourceConfig, present: bool) -> None: ...


def allows(allowlist: tuple[str, ...] | None, value: str) -> bool:
    return not allowlist or value in allowlist


def admits_chat(source: ImSourceConfig, bot: str, chat: ChatRef) -> bool:
    if source.bot != "*" and source.bot != bot:
        return False
    if allows(source.chats, chat.id):
        return True
    return (
        chat.type == "thread" and chat.parent is not None and allows(source.chats, chat.parent.id)
    )


def admitting_source(
    sources: list[ImSourceConfig],
    bot: str,
    chat: ChatRef,
) -> ImSourceConfig | None:
    return next((source for source in sources if admits_chat(source, bot, chat)), None)


def chat_of(bot: str, chat: ChatRef, source: ImSourceConfig) -> ImChat:
    parent = None
    root_message = None
    if chat.type == "thread":
        if chat.parent is not None:
            parent = im_chat_key(bot, chat.parent.id)
        if chat.root_message_id:
            root_message = im_message_key(bot, chat.root_message_id)
    return ImChat(
        key=im_chat_key(bot, chat.id),
        bot=bot,
        ref=chat,
        source=source.id,
        parent=parent,
        root_message=root_message,
    )


def _validate_dispatch(dispatch: ImSourceDispatch) -> None:
    for name in ("agent_preset", "provider", "model", "cwd"):
        if not getattr(dispatch, name).strip():
            raise ImError("configuration", f"dispatch.{name} 不能为空")
    if not Path(dispatch.cwd).is_absolute():
        raise ImError("configuration", "dispatch.cwd 必须是绝对路径")
    if dispatch.delivery not in ("steer", "followup", "inject"):
        raise ImError("configuration", f"未知 dispatch.delivery: {dispatch.delivery}")


def validate_source(source: ImSourceConfig) -> None:
    if not source.id.strip() or not source.bot.strip():
        raise ImError("configuration", "IM source 需要非空的 id 与 bot")
    if source.store not in ("all", "addressed"):
        raise ImError("configuration", f"未知 source.store: {source.store}")
    if source.dispatch is not None:
        _validate_dispatch(source.dispatch)


class ImSourceRegistry:
    def __init__(
        self,
        source_wait_ms: int,
        host: ImSourceRegistryHost | None = None,
    ) -> None:
        self._provided: dict[str, ImSourceConfig] = {}
        self._wait_until = float("inf")
        self._source_wait_ms = source_wait_ms
        self._host = host

    def start(self, now: int) -> None:
        self._wait_until = now + self._source_wait_ms

    def waiting(self, now: int) -> bool:
        return now < self._wait_until

    def provide(self, source: ImSourceConfig) -> Callable[[], None]:
        validate_source(source)
        if source.id in self._provided:
            raise ImError("configuration", f"IM source id 重复: {source.id}")
        if self._host is not None:
            self._host.validate_source(source)
        self._provided[source.id] = source
        if self._host is not None:
            self._host.source_changed(source, True)

        def withdraw() -> None:
            if source.id not in self._provided:
                return
            self._provided.pop(source.id, None)
            if self._host is not None:
                self._host.source_changed(source, False)

        return withdraw

    def check(self, source: ImSourceConfig) -> None:
        validate_source(source)
        if self._host is not None:
            self._host.validate_source(source)

    def get(self, source_id: str) -> ImSourceConfig | None:
        return self._provided.get(source_id)

    def replace(self, source: ImSourceConfig) -> None:
        """换白名单等字段后替换已提供的 source, 不必先 withdraw."""
        validate_source(source)
        if source.id not in self._provided:
            raise ImError("configuration", f"IM source 尚未提供: {source.id}")
        self._provided[source.id] = source
        if self._host is not None:
            self._host.source_changed(source, True)

    def list(self) -> list[ImSourceConfig]:
        return list(self._provided.values())


__all__ = (
    "ImSourceRegistry",
    "ImSourceRegistryHost",
    "admits_chat",
    "admitting_source",
    "allows",
    "chat_of",
    "validate_source",
)
