"""IM 适配器协议与一个本地 JSONL 文件适配器.

平台适配器只做两件事: 把平台事件转成 ImInbound 交给服务 (通过 start 注册的
receive 回调), 以及把发消息请求转成平台调用. 收发逻辑与持久化都在服务里.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from ai.message import JsonValue

from .model import ImError, ImInbound

# 适配器收到外部消息时调用服务注册的回调.
type ReceiveCallback = Callable[[ImInbound], Awaitable[None]]


class ImAdapter(Protocol):
    """平台接入协议. name 是平台前缀 (例如 lark), 用于按 "name:chat" 分流."""

    name: str

    async def start(self, receive: ReceiveCallback) -> None: ...

    async def stop(self) -> None: ...

    async def send(self, chat: str, text: str, reply_to: str | None) -> str:
        """发一条消息, 返回平台消息 id; 失败抛异常."""
        ...


class FileImAdapter:
    """本地文件适配器: 轮询 inbox.jsonl, 发送追加到 outbox.jsonl.

    inbox.jsonl 每行是 {"chat", "sender", "text"} 的 JSON 对象; 文件偏移持久化在
    inbox.offset, 宿主重启后从上次位置继续读, 不丢停机期间到达的消息.
    """

    name = "local"

    def __init__(
        self,
        root: str | Path,
        *,
        name: str = "local",
        poll_interval: float = 0.2,
        outbox_name: str = "outbox.jsonl",
    ) -> None:
        self.name = name
        self.root = Path(root)
        self.inbox_path = self.root / "inbox.jsonl"
        self.offset_path = self.root / "inbox.offset"
        self.outbox_path = self.root / outbox_name
        self._poll_interval = max(0.01, poll_interval)
        self._lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None
        self._receive: ReceiveCallback | None = None
        self._offset = 0

    def _read_offset(self) -> int:
        try:
            raw = self.offset_path.read_text(encoding="utf-8").strip()
            return max(0, int(raw))
        except (OSError, ValueError):
            return 0

    def _write_offset(self, offset: int) -> None:
        self.offset_path.parent.mkdir(parents=True, exist_ok=True)
        self.offset_path.write_text(str(offset), encoding="utf-8")

    async def start(self, receive: ReceiveCallback) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._receive = receive
        self._offset = self._read_offset()
        if self.inbox_path.exists() and self.inbox_path.stat().st_size < self._offset:
            self._offset = 0
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._poll(), name=f"im-file-{self.name}")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        self._receive = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _poll(self) -> None:
        while True:
            await self._drain()
            await asyncio.sleep(self._poll_interval)

    async def _drain(self) -> None:
        if self._receive is None or not self.inbox_path.exists():
            return
        try:
            size = self.inbox_path.stat().st_size
        except OSError:
            return
        if size < self._offset:
            self._offset = 0
        if size == self._offset:
            return
        try:
            with self.inbox_path.open("rb") as handle:
                handle.seek(self._offset)
                raw = handle.read()
        except OSError:
            return
        # 只消费完整的行, 写到一半的尾行留给下一次轮询.
        end = raw.rfind(b"\n")
        if end < 0:
            return
        chunk = raw[: end + 1]
        new_offset = self._offset + len(chunk)
        for line in chunk.decode("utf-8", errors="replace").splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                value: object = json.loads(text)
            except json.JSONDecodeError:
                continue
            inbound = _decode_inbound(value)
            if inbound is None:
                continue
            try:
                await self._receive(inbound)
            except Exception:  # 单条落盘/驱动失败不能让轮询停掉
                continue
        self._offset = new_offset
        self._write_offset(new_offset)

    async def send(self, chat: str, text: str, reply_to: str | None) -> str:
        payload: dict[str, JsonValue] = {
            "chat": chat,
            "text": text,
            "at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        if reply_to is not None:
            payload["reply_to"] = reply_to
        platform_id = f"local-{secrets.token_hex(6)}"
        payload["id"] = platform_id
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with self._lock, self.outbox_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as error:
            raise ImError("send_failed", f"写 outbox 失败: {error}") from error
        return platform_id


def _decode_inbound(value: object) -> ImInbound | None:
    if not isinstance(value, dict):
        return None
    data = cast(dict[str, object], value)
    chat = data.get("chat", "local")
    text = data.get("text")
    sender = data.get("sender", "user")
    if not isinstance(chat, str) or not isinstance(text, str) or not text.strip():
        return None
    if not isinstance(sender, str):
        sender = "user"
    external = data.get("id")
    return ImInbound(
        chat=chat,
        text=text,
        sender=sender,
        external_id=external if isinstance(external, str) else None,
    )


__all__ = ("FileImAdapter", "ImAdapter", "ReceiveCallback")
