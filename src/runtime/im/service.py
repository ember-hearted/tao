"""IM 服务: 持久消息库, 聊天到会话的绑定, 入站驱动与显式发送."""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from hashlib import sha1
from pathlib import Path
from typing import cast

from ai.message import JsonValue

from .adapters import ImAdapter
from .model import ImError, ImInbound, ImMessage, ImReceipt, MessageDirection

# 入站消息落盘后, 服务把 (chat, 消息, 目标会话路径) 交给宿主驱动一轮.
type InboundHandler = Callable[[str, ImMessage, str], Awaitable[None]]

HISTORY_LIMIT = 50
HISTORY_MAX = 200


class ImService:
    """一个工作区的 IM 状态: 每个 chat 一条消息流, 一个绑定的会话文件."""

    def __init__(
        self,
        root: str | Path,
        *,
        home_chat: str = "local",
        session_dir: str | Path | None = None,
    ) -> None:
        self.root = Path(root)
        self.store_path = self.root / "store.json"
        self.session_dir = Path(session_dir) if session_dir is not None else self.root / "sessions"
        self.home_chat = home_chat
        self._lock = threading.RLock()
        self._chats: dict[str, list[ImMessage]] = {}
        self._next_seq: dict[str, int] = {}
        self._bindings: dict[str, str] = {}
        self._adapters: dict[str, ImAdapter] = {}
        self._default_adapter: ImAdapter | None = None
        self._handler: InboundHandler | None = None
        self._started: list[ImAdapter] = []
        self._load()

    # ---- 持久化 ----

    def _load(self) -> None:
        if not self.store_path.exists():
            return
        try:
            raw: object = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ImError(
                "invalid_store", f"读不了 IM 任务库 {self.store_path}: {error}"
            ) from error
        if not isinstance(raw, dict):
            raise ImError("invalid_store", "IM 任务库顶层必须是对象")
        data = cast(Mapping[str, object], raw)
        raw_chats = data.get("chats", {})
        if not isinstance(raw_chats, dict):
            raise ImError("invalid_store", "IM 任务库 chats 必须是对象")
        for chat, items in cast(Mapping[str, object], raw_chats).items():
            if not isinstance(items, list):
                raise ImError("invalid_store", f"chat {chat} 的消息必须是列表")
            messages = [ImMessage.from_payload(item) for item in cast(list[JsonValue], items)]
            self._chats[chat] = messages
            self._next_seq[chat] = max((message.seq for message in messages), default=0) + 1
        raw_bindings = data.get("bindings", {})
        if not isinstance(raw_bindings, dict):
            raise ImError("invalid_store", "IM 任务库 bindings 必须是对象")
        for chat, path in cast(Mapping[str, object], raw_bindings).items():
            if isinstance(path, str):
                self._bindings[chat] = path

    def _save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload: dict[str, JsonValue] = {
            "version": 1,
            "chats": {
                chat: [message.to_payload() for message in messages]
                for chat, messages in sorted(self._chats.items())
            },
            "bindings": dict(sorted(self._bindings.items())),
        }
        temp = self.store_path.with_name(self.store_path.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.store_path)

    # ---- 适配器 ----

    def register_adapter(self, adapter: ImAdapter, *, default: bool = False) -> None:
        """登记平台适配器; default=True 时用于不带平台前缀的 chat."""
        self._adapters[adapter.name] = adapter
        if default or self._default_adapter is None:
            self._default_adapter = adapter

    def set_inbound_handler(self, handler: InboundHandler | None) -> None:
        self._handler = handler

    async def start(self) -> None:
        """启动全部适配器; 适配器的 receive 回调统一进 ingest."""
        self._started = list(self._adapters.values())
        for adapter in self._started:
            await adapter.start(self._receive_inbound)

    async def _receive_inbound(self, inbound: ImInbound) -> None:
        await self.ingest(inbound)

    async def stop(self) -> None:
        started = self._started
        self._started = []
        for adapter in started:
            await adapter.stop()

    # ---- 绑定 ----

    def binding(self, chat: str) -> str | None:
        with self._lock:
            return self._bindings.get(chat)

    def bind(self, chat: str, session_path: str | Path) -> str:
        """显式把一个 chat 绑到会话文件."""
        with self._lock:
            path = str(Path(session_path))
            self._bindings[chat] = path
            self._save()
            return path

    def ensure_binding(self, chat: str) -> str:
        """取 chat 的会话文件; 未绑定时在 im/sessions 下分配一个并持久化."""
        with self._lock:
            existing = self._bindings.get(chat)
            if existing is not None:
                return existing
            safe = re.sub(r"[^A-Za-z0-9._-]+", "-", chat).strip("-.")[:40] or "chat"
            digest = sha1(chat.encode("utf-8")).hexdigest()[:8]
            path = self.session_dir / f"{safe}-{digest}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            stored = str(path)
            self._bindings[chat] = stored
            self._save()
            return stored

    # ---- 消息 ----

    def _stamp(self) -> str:
        return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _append(
        self,
        *,
        chat: str,
        sender: str,
        text: str,
        direction: MessageDirection,
        reply_to: str | None = None,
        platform_id: str | None = None,
    ) -> ImMessage:
        with self._lock:
            seq = self._next_seq.get(chat, 1)
            message = ImMessage(
                id=f"{chat}#{seq}",
                seq=seq,
                chat=chat,
                sender=sender,
                text=text,
                at=self._stamp(),
                direction=direction,
                reply_to=reply_to,
                platform_id=platform_id,
            )
            self._chats.setdefault(chat, []).append(message)
            self._next_seq[chat] = seq + 1
            self._save()
            return message

    async def ingest(self, inbound: ImInbound) -> ImMessage:
        """一条外部消息入站: 落盘, 再交给宿主驱动绑定会话."""
        valid = inbound.validate()
        message = self._append(
            chat=valid.chat,
            sender=valid.sender,
            text=valid.text,
            direction="in",
            platform_id=valid.external_id,
        )
        handler = self._handler
        if handler is not None:
            session_path = self.ensure_binding(valid.chat)
            await handler(valid.chat, message, session_path)
        return message

    def history(
        self,
        chat: str | None = None,
        *,
        before: int | None = None,
        after: int | None = None,
        limit: int = HISTORY_LIMIT,
    ) -> list[ImMessage]:
        """按 seq 读一页消息, 返回升序列表.

        before 取 seq 严格小于它的旧消息; after 取严格大于它的新消息;
        两者都给时限定区间. limit 默认 50, 上限 200.
        """
        chosen = self.home_chat if chat is None else chat
        if limit <= 0 or limit > HISTORY_MAX:
            raise ImError("invalid_input", f"limit 必须在 1 到 {HISTORY_MAX} 之间")
        with self._lock:
            messages = list(self._chats.get(chosen, []))
        selected = [
            message
            for message in messages
            if (before is None or message.seq < before) and (after is None or message.seq > after)
        ]
        selected = selected[-limit:] if after is None and before is None else selected[:limit]
        return selected

    def read(self, message_id: str, chat: str | None = None) -> ImMessage:
        with self._lock:
            chats = [chat] if chat is not None else list(self._chats)
            for key in chats:
                for message in self._chats.get(key, []):
                    if message.id == message_id:
                        return message
        raise ImError("not_found", f"没有这条 IM 消息: {message_id}")

    def _adapter_for(self, chat: str) -> ImAdapter:
        prefix, separator, _rest = chat.partition(":")
        if separator and prefix in self._adapters:
            return self._adapters[prefix]
        if self._default_adapter is None:
            raise ImError("no_adapter", "没有登记可用的 IM 适配器")
        return self._default_adapter

    async def send(self, chat: str | None, text: str, *, reply_to: str | None = None) -> ImReceipt:
        """显式发一条消息. 助手文本不会自动发布, 必须由模型或代码调用这里."""
        chosen = self.home_chat if chat is None else chat
        if not chosen.strip():
            raise ImError("invalid_input", "chat 不能为空")
        if not text.strip():
            raise ImError("invalid_input", "消息文本不能为空")
        adapter = self._adapter_for(chosen)
        try:
            platform_id = await adapter.send(chosen, text, reply_to)
        except ImError:
            raise
        except Exception as error:
            raise ImError("send_failed", f"{type(error).__name__}: {error}") from error
        message = self._append(
            chat=chosen,
            sender="assistant",
            text=text,
            direction="out",
            reply_to=reply_to,
            platform_id=platform_id,
        )
        return ImReceipt(
            chat=chosen,
            message_id=message.id,
            status="confirmed",
            platform_id=platform_id,
        )


__all__ = ("HISTORY_LIMIT", "HISTORY_MAX", "ImService", "InboundHandler")
