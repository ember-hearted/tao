"""Lark 入站事件解码到平台无关 IM 事件."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from ai.message import JsonValue

from ..intake import ImInboundEvent
from ..model import ChatRef, ChatType, ImMentions, ImQuote, ImUser, im_message_key
from .events import BOT_MENU_EVENT, LarkRawEvent, array_of, decode_timestamp, non_empty


@dataclass(frozen=True, slots=True)
class LarkCardAction:
    event_id: str
    chat_id: str | None
    message_id: str | None
    user_id: str | None
    tag: str | None
    value: JsonValue
    form_value: JsonValue
    option: str | None
    options: tuple[str, ...]
    checked: bool | None
    raw: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class _Mention:
    key: str | None
    id: str | None
    name: str | None
    all: bool


def chat_kind_of(value: JsonValue) -> ChatType:
    if value == "p2p":
        return "direct"
    if value == "topic":
        return "topic"
    return "group"


def _object(value: JsonValue) -> dict[str, JsonValue] | None:
    if isinstance(value, dict):
        return cast(dict[str, JsonValue], value)
    return None


def _mention_of(value: JsonValue) -> _Mention | None:
    data = _object(value)
    if data is None:
        return None
    key = non_empty(data.get("key"))
    raw_id = data.get("id")
    if isinstance(raw_id, dict):
        ids = cast(dict[str, JsonValue], raw_id)
        mention_id = (
            non_empty(ids.get("open_id"))
            or non_empty(ids.get("user_id"))
            or non_empty(ids.get("union_id"))
        )
    else:
        mention_id = non_empty(raw_id)
    name = non_empty(data.get("name"))
    all_ = key == "@_all" or data.get("mentioned_type") == "all"
    return _Mention(key=key, id=mention_id, name=name, all=all_)


def _mentions_of(value: JsonValue) -> list[_Mention]:
    result: list[_Mention] = []
    for item in array_of(value):
        mention = _mention_of(item)
        if mention is not None:
            result.append(mention)
    return result


def _replace_mention_keys(text: str, mentions: list[_Mention]) -> str:
    result = text
    for mention in sorted(mentions, key=lambda item: len(item.key or ""), reverse=True):
        if not mention.key:
            continue
        if mention.all:
            shown = f"@{mention.name}" if mention.name else "@所有人"
        else:
            shown = f"@{mention.name or mention.id or mention.key}"
        result = result.replace(mention.key, shown)
    return result


def _post_nodes_text(value: JsonValue, mentions: list[_Mention]) -> str:
    if isinstance(value, str):
        return _replace_mention_keys(value, mentions)
    data = _object(value)
    if data is not None:
        if "content" in data or "title" in data:
            title = data.get("title")
            rows = data.get("content")
            pieces: list[str] = []
            if isinstance(title, str) and title:
                pieces.append(title)
            if isinstance(rows, list):
                for row in cast(list[JsonValue], rows):
                    pieces.append(_post_nodes_text(row, mentions))
            return "\n".join(piece for piece in pieces if piece)
        if "zh_cn" in data:
            return _post_nodes_text(data["zh_cn"], mentions)
    if isinstance(value, list):
        return "".join(_post_nodes_text(item, mentions) for item in cast(list[JsonValue], value))
    if data is not None:
        tag = data.get("tag")
        if isinstance(tag, str):
            if tag == "text":
                text = data.get("text")
                return _replace_mention_keys(text, mentions) if isinstance(text, str) else ""
            if tag == "a":
                text = data.get("text")
                href = data.get("href")
                label = text if isinstance(text, str) else None
                if isinstance(href, str) and href:
                    return f"{label or href} ({href})" if label and label != href else href
                return label or ""
            if tag == "at":
                user_id = non_empty(data.get("user_id"))
                user_name = non_empty(data.get("user_name"))
                mention = next((item for item in mentions if item.key == user_id), None)
                if mention is not None:
                    return f"@{mention.name or mention.id or user_id}"
                if user_id == "@_all":
                    return "@所有人"
                return f"@{user_name or user_id or ''}"
            if tag in ("img", "image"):
                return "[图片]"
            if tag in ("media", "video"):
                return "[视频]"
            if tag == "hr":
                return "---"
            if tag == "code_block":
                text = data.get("text")
                return text if isinstance(text, str) else ""
            if tag == "md":
                text = data.get("text")
                return text if isinstance(text, str) else ""
            text = data.get("text")
            if isinstance(text, str):
                return text
    return ""


def _interactive_text(value: JsonValue) -> str:
    pieces: list[str] = []

    def walk(node: JsonValue) -> None:
        if isinstance(node, str):
            return
        if isinstance(node, list):
            for item in cast(list[JsonValue], node):
                walk(item)
            return
        if not isinstance(node, dict):
            return
        data = cast(dict[str, JsonValue], node)
        fields = ("title", "text", "content", "label", "placeholder")
        for key in fields:
            candidate = data.get(key)
            if isinstance(candidate, str) and candidate:
                if not pieces or pieces[-1] != candidate:
                    pieces.append(candidate)
            elif isinstance(candidate, dict | list):
                walk(candidate)
        for key, candidate in data.items():
            if key in fields:
                continue
            if isinstance(candidate, dict | list):
                walk(candidate)

    walk(value)
    return " ".join(pieces) if pieces else "[卡片]"


def _content_text(
    message_type: str,
    parsed: dict[str, JsonValue] | None,
    raw: str,
    mentions: list[_Mention],
) -> str:
    if message_type == "text":
        text = parsed.get("text") if parsed is not None else None
        if isinstance(text, str):
            return _replace_mention_keys(text, mentions)
        return _replace_mention_keys(raw, mentions) if raw else ""
    if message_type == "post":
        text = _post_nodes_text(cast(JsonValue, parsed), mentions) if parsed is not None else raw
        return text or "[富文本]"
    if message_type == "image":
        return "[图片]"
    if message_type == "file":
        name = parsed.get("file_name") if parsed is not None else None
        return f"[文件 {name}]" if isinstance(name, str) and name else "[文件]"
    if message_type == "audio":
        return "[语音]"
    if message_type == "media":
        return "[视频]"
    if message_type == "sticker":
        return "[表情]"
    if message_type == "interactive":
        return _interactive_text(cast(JsonValue, parsed)) if parsed is not None else "[卡片]"
    if message_type == "merge_forward":
        return raw or "[合并转发]"
    if raw:
        return raw
    return f"[{message_type}]"


_MENU_COMMANDS = {
    "compact": "/compact",
    "stop": "/stop",
    "steer": "/steer",
    "lead_status": "/lead status",
    "lead_pause": "/lead pause",
    "lead_resume": "/lead resume",
    "lead_demote": "/lead demote",
    "lead_promote": "/lead promote",
}


def decode_menu_event(
    raw: LarkRawEvent,
    *,
    bot_id: str,
    self_id: str,
    now: int,
    direct_chat: Callable[[str], ChatRef | None],
) -> ImInboundEvent | None:
    if raw.header.event_type != BOT_MENU_EVENT:
        return None
    key = non_empty(raw.event.get("event_key"))
    operator = _object(raw.event.get("operator")) or {}
    ids = _object(operator.get("operator_id")) or {}
    user = non_empty(ids.get("open_id"))
    if not user or not user.strip() or user == self_id or key not in _MENU_COMMANDS:
        return None
    chat = direct_chat(user)
    if chat is None or chat.type != "direct":
        return None
    return ImInboundEvent(
        bot=bot_id,
        self_id=self_id,
        event_id=raw.header.event_id,
        message_id=f"menu:{raw.header.event_id}",
        chat=chat,
        sender=ImUser(id=user),
        text=_MENU_COMMANDS[key],
        time=decode_timestamp(raw.event.get("timestamp"), now),
        content={"kind": BOT_MENU_EVENT, "event_key": key},
    )


def decode_message_event(
    raw: LarkRawEvent,
    *,
    bot_id: str,
    self_id: str,
    now: int,
) -> ImInboundEvent | None:
    if raw.header.event_type != "im.message.receive_v1":
        return None
    message = _object(raw.event.get("message"))
    if message is None:
        return None
    message_id = non_empty(message.get("message_id"))
    chat_id = non_empty(message.get("chat_id"))
    if message_id is None or chat_id is None:
        return None
    parent_type = chat_kind_of(message.get("chat_type"))
    parent = ChatRef(id=chat_id, type=parent_type)
    root_id = non_empty(message.get("root_id"))
    thread_id = non_empty(message.get("thread_id"))
    if thread_id:
        if root_id and root_id != message_id:
            chat = ChatRef(
                id=f"{chat_id}#{root_id}",
                type="thread",
                parent=parent,
                root_message_id=root_id,
            )
        else:
            topic_parent = ChatRef(id=chat_id, type="topic")
            chat = ChatRef(
                id=f"{chat_id}#{message_id}",
                type="thread",
                parent=topic_parent,
                root_message_id=message_id,
            )
    else:
        chat = parent

    mentions = _mentions_of(message.get("mentions", None))
    self_flag = any(not item.all and item.id == self_id for item in mentions)
    all_flag = any(item.all for item in mentions)
    users_list: list[str] = []
    for item in mentions:
        if not item.all and item.id is not None:
            users_list.append(item.id)
    users = tuple(users_list)

    sender_raw = _object(raw.event.get("sender")) or {}
    ids_raw = sender_raw.get("sender_id")
    ids = cast(dict[str, JsonValue], ids_raw) if isinstance(ids_raw, dict) else sender_raw
    sender_id = (
        non_empty(ids.get("open_id"))
        or non_empty(ids.get("id"))
        or non_empty(ids.get("user_id"))
        or ""
    )
    sender_type = non_empty(sender_raw.get("sender_type"))
    sender = ImUser(
        id=sender_id,
        is_bot=sender_type in ("app", "bot"),
        self_=bool(sender_id and sender_id == self_id),
    )

    message_type = non_empty(message.get("message_type")) or "unknown"
    wire_content = message.get("content")
    raw_content = wire_content if isinstance(wire_content, str) else ""
    parsed: dict[str, JsonValue] | None = None
    if raw_content:
        try:
            candidate = cast(JsonValue, json.loads(raw_content))
        except json.JSONDecodeError:
            candidate = None
        parsed = _object(candidate)
    text = _content_text(message_type, parsed, raw_content, mentions)
    content_payload: dict[str, JsonValue] = {
        "kind": message_type,
        "raw": cast(JsonValue, parsed) if parsed is not None else raw_content,
        "text": text,
    }
    parent_id = non_empty(message.get("parent_id"))
    quote = ImQuote(key=im_message_key(bot_id, parent_id)) if parent_id is not None else None
    time_ms = decode_timestamp(message.get("create_time"), now)
    enclosing = chat.parent if chat.type == "thread" and chat.parent is not None else chat
    referrer: dict[str, JsonValue] = {
        "event_id": raw.header.event_id,
        "receivedAt": now,
        "chatType": enclosing.type,
        "chatId": enclosing.id,
        "messageId": message_id,
    }
    return ImInboundEvent(
        bot=bot_id,
        self_id=self_id,
        event_id=raw.header.event_id,
        message_id=message_id,
        chat=chat,
        sender=sender,
        text=text,
        time=time_ms,
        quote=quote,
        mentions=ImMentions(self_=self_flag, all_=all_flag, users=users),
        content=content_payload,
        referrer=referrer,
    )


def parse_card_action(raw: LarkRawEvent) -> LarkCardAction:
    event = raw.event
    context = _object(event.get("context")) or {}
    operator = _object(event.get("operator")) or {}
    action = _object(event.get("action")) or {}
    user_id = (
        non_empty(operator.get("open_id"))
        or non_empty(operator.get("user_id"))
        or non_empty(operator.get("union_id"))
    )
    options_raw = action.get("options")
    options: list[str] = []
    if isinstance(options_raw, list):
        options = [item for item in cast(list[JsonValue], options_raw) if isinstance(item, str)]
    checked_raw = action.get("checked")
    return LarkCardAction(
        event_id=raw.header.event_id,
        chat_id=non_empty(context.get("open_chat_id")),
        message_id=non_empty(context.get("open_message_id")),
        user_id=user_id,
        tag=non_empty(action.get("tag")),
        value=action.get("value"),
        form_value=action.get("form_value"),
        option=non_empty(action.get("option")),
        options=tuple(options),
        checked=checked_raw if isinstance(checked_raw, bool) else None,
        raw=event,
    )


__all__ = (
    "LarkCardAction",
    "chat_kind_of",
    "decode_menu_event",
    "decode_message_event",
    "parse_card_action",
)
