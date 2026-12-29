"""IM 的值类型与错误."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from ai.message import JsonValue

type MessageDirection = Literal["in", "out"]
type ReceiptStatus = Literal["confirmed", "failed"]


class ImError(ValueError):
    """IM 输入, 聊天或发送失败; code 是稳定的机器码."""

    def __init__(self, code: str, message: str, *, permanent: bool = False) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.permanent = permanent


@dataclass(frozen=True, slots=True, kw_only=True)
class ImMessage:
    """一条持久消息. seq 在同一 chat 内从 1 递增."""

    id: str
    seq: int
    chat: str
    sender: str
    text: str
    at: str
    direction: MessageDirection
    reply_to: str | None = None
    platform_id: str | None = None

    def to_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "id": self.id,
            "seq": self.seq,
            "chat": self.chat,
            "sender": self.sender,
            "text": self.text,
            "at": self.at,
            "direction": self.direction,
        }
        if self.reply_to is not None:
            payload["reply_to"] = self.reply_to
        if self.platform_id is not None:
            payload["platform_id"] = self.platform_id
        return payload

    @classmethod
    def from_payload(cls, value: JsonValue) -> ImMessage:
        if not isinstance(value, dict):
            raise ImError("invalid_store", "消息必须是对象")
        data = cast(Mapping[str, JsonValue], value)

        def text(key: str) -> str:
            raw = data.get(key)
            if not isinstance(raw, str):
                raise ImError("invalid_store", f"消息字段 {key} 必须是字符串")
            return raw

        raw_seq = data.get("seq")
        if not isinstance(raw_seq, int) or isinstance(raw_seq, bool):
            raise ImError("invalid_store", "消息字段 seq 必须是整数")
        raw_direction = data.get("direction")
        if raw_direction not in ("in", "out"):
            raise ImError("invalid_store", "消息字段 direction 只能是 in 或 out")
        reply_to = data.get("reply_to")
        platform_id = data.get("platform_id")
        if reply_to is not None and not isinstance(reply_to, str):
            raise ImError("invalid_store", "消息字段 reply_to 必须是字符串")
        if platform_id is not None and not isinstance(platform_id, str):
            raise ImError("invalid_store", "消息字段 platform_id 必须是字符串")
        return cls(
            id=text("id"),
            seq=raw_seq,
            chat=text("chat"),
            sender=text("sender"),
            text=text("text"),
            at=text("at"),
            direction=raw_direction,
            reply_to=reply_to,
            platform_id=platform_id,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ImInbound:
    """适配器交给服务的一条外部消息."""

    chat: str
    text: str
    sender: str = "user"
    external_id: str | None = None

    def validate(self) -> ImInbound:
        if not self.chat.strip():
            raise ImError("invalid_input", "chat 不能为空")
        if not self.text.strip():
            raise ImError("invalid_input", "消息文本不能为空")
        return self


@dataclass(frozen=True, slots=True, kw_only=True)
class ImReceipt:
    """一次发送的回执. confirmed 表示平台已接受, 不代表对方已读."""

    chat: str
    message_id: str
    status: ReceiptStatus
    platform_id: str | None = None
    error: str | None = None

    def to_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "chat": self.chat,
            "message_id": self.message_id,
            "status": self.status,
        }
        if self.platform_id is not None:
            payload["platform_id"] = self.platform_id
        if self.error is not None:
            payload["error"] = self.error
        return payload


__all__ = (
    "ImError",
    "ImInbound",
    "ImMessage",
    "ImReceipt",
    "MessageDirection",
    "ReceiptStatus",
)
