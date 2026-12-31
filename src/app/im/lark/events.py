"""Lark 事件信封与共享线格式辅助."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from ai.message import JsonValue

BOT_MENU_EVENT = "application.bot.menu_v6"

ADMITTED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        BOT_MENU_EVENT,
        "im.message.receive_v1",
        "im.message.recalled_v1",
        "im.message.reaction.created_v1",
        "im.message.reaction.deleted_v1",
    }
)

CARD_ACTION_EVENT = "card.action.trigger"


@dataclass(frozen=True, slots=True)
class LarkEventHeader:
    event_type: str
    event_id: str
    app_id: str
    create_time: str | None = None
    token: str | None = None
    tenant_key: str | None = None


@dataclass(frozen=True, slots=True)
class LarkRawEvent:
    header: LarkEventHeader
    event: dict[str, JsonValue]


def is_dict(value: JsonValue) -> bool:
    return isinstance(value, dict)


def non_empty(value: JsonValue) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def required_string(value: JsonValue, field: str) -> str:
    text = non_empty(value)
    if text is None:
        raise TypeError(f"Invalid Lark {field}")
    return text


def array_of(value: JsonValue) -> list[JsonValue]:
    if isinstance(value, list):
        return cast(list[JsonValue], value)
    return []


def parse_event_envelope(value: JsonValue) -> LarkRawEvent:
    if not isinstance(value, dict):
        raise TypeError("Invalid Lark event envelope")
    body = cast(dict[str, JsonValue], value)
    if body.get("schema") != "2.0":
        raise TypeError("Invalid Lark event envelope")
    header_raw = body.get("header")
    if not isinstance(header_raw, dict):
        raise TypeError("Invalid Lark event header")
    header = cast(dict[str, JsonValue], header_raw)
    event_type = required_string(header.get("event_type"), "event type")
    event_id = required_string(header.get("event_id"), "event ID")
    app_id = required_string(header.get("app_id"), "application ID")
    create_time = non_empty(header.get("create_time"))
    token = non_empty(header.get("token"))
    tenant_key = non_empty(header.get("tenant_key"))
    event_raw = body.get("event")
    event = cast(dict[str, JsonValue], event_raw) if isinstance(event_raw, dict) else {}
    return LarkRawEvent(
        header=LarkEventHeader(
            event_type=event_type,
            event_id=event_id,
            app_id=app_id,
            create_time=create_time,
            token=token,
            tenant_key=tenant_key,
        ),
        event=event,
    )


def decode_timestamp(value: JsonValue, fallback: int) -> int:
    if isinstance(value, int | float) and not isinstance(value, bool):
        number = float(value)
        return int(number * 1000) if 0 < number < 1e11 else int(number)
    if not isinstance(value, str) or not value.strip():
        return fallback
    text = value.strip()
    if text.isdigit():
        number = int(text)
        return number * 1000 if number < 1e11 else number
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


__all__ = (
    "ADMITTED_EVENT_TYPES",
    "BOT_MENU_EVENT",
    "CARD_ACTION_EVENT",
    "LarkEventHeader",
    "LarkRawEvent",
    "array_of",
    "decode_timestamp",
    "is_dict",
    "non_empty",
    "parse_event_envelope",
    "required_string",
)
