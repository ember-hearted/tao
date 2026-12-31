"""`tao im --list-chats`: 列出机器人所在的群与成员 open_id, 方便填白名单."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ai.message import JsonValue

from .intake import ImInboundEvent
from .lark.adapter import LarkAdapter
from .lark.client import LarkApi
from .lark.config import LarkConfig, resolve_base_url
from .lark.errors import LarkApiError, LarkPlatformError
from .lark.http import LarkHttp, UrllibLarkHttp
from .lark.token import AccessToken, http_token_poster
from .lark.ws import WebSocketConnector

PAGE_SIZE = 100
MAX_PAGES = 20

PERMISSION_HINT = (
    "列群需要 im:chat:readonly 或 im:chat; 列成员需要 im:chat.members:read 或 im:chat. "
    "缺权限时飞书会拒绝请求, 成员不可读不影响 chat_id 的打印. "
    "只用私聊时不必列群, 跑 tao im --discover 发一条消息即可"
)

CHAT_TYPE_LABELS: dict[str, str] = {
    "direct": "私聊",
    "group": "群",
    "topic": "话题群",
    "thread": "话题",
}


@dataclass(frozen=True, slots=True)
class ImChatListing:
    chat_id: str
    name: str
    members: tuple[tuple[str, str], ...] = ()
    members_error: str | None = None

    def member_ids(self) -> tuple[str, ...]:
        return tuple(member_id for member_id, _ in self.members)


def describe_lark_error(error: LarkApiError | LarkPlatformError) -> str:
    """把飞书响应里的 msg 带出来; 缺权限时它带着可点击的申请链接."""
    text = str(error)
    body = error.body if isinstance(error, LarkApiError) else None
    raw_msg = body.get("msg") if isinstance(body, dict) else None
    if isinstance(raw_msg, str):
        msg = raw_msg.strip()
        if msg and msg not in text:
            return f"{text}: {msg}"
    return text


def _as_list(value: JsonValue) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list):
        return []
    return [
        cast(dict[str, JsonValue], item)
        for item in cast(list[JsonValue], value)
        if isinstance(item, dict)
    ]


def _as_str(value: JsonValue) -> str:
    return value if isinstance(value, str) else ""


def _page_token(payload: dict[str, JsonValue]) -> str | None:
    if payload.get("has_more") is not True:
        return None
    token = payload.get("page_token")
    if not isinstance(token, str) or not token:
        return None
    return token


def _client(lark: LarkConfig, http: LarkHttp) -> LarkApi:
    tokens = AccessToken(
        app_id=lark.app_id,
        app_secret=lark.app_secret,
        base_url=resolve_base_url(lark),
        post=http_token_poster(http),
    )
    return LarkApi(
        http=http,
        base_url=resolve_base_url(lark),
        token=tokens.get,
    )


async def _chat_page(api: LarkApi, page_token: str | None) -> dict[str, JsonValue]:
    return await api.list_chats(
        query={
            "page_size": PAGE_SIZE,
            "page_token": page_token,
            "user_id_type": "open_id",
        }
    )


async def _member_page(
    api: LarkApi,
    chat_id: str,
    page_token: str | None,
) -> dict[str, JsonValue]:
    return await api.get_chat_members(
        chat_id,
        query={
            "page_size": PAGE_SIZE,
            "page_token": page_token,
            "member_id_type": "open_id",
        },
    )


async def _read_members(api: LarkApi, chat_id: str) -> dict[str, str]:
    found: dict[str, str] = {}
    token: str | None = None
    for _ in range(MAX_PAGES):
        payload = await _member_page(api, chat_id, token)
        for item in _as_list(payload.get("items")):
            member_id = _as_str(item.get("member_id"))
            if not member_id:
                continue
            found[member_id] = _as_str(item.get("name"))
        token = _page_token(payload)
        if token is None:
            break
    return found


async def _members(
    api: LarkApi,
    chat_id: str,
) -> tuple[tuple[tuple[str, str], ...], str | None]:
    """读成员列表; 缺权限或网络失败时降级, 保留已经拿到的群 ID."""
    try:
        found = await _read_members(api, chat_id)
    except (LarkApiError, LarkPlatformError) as error:
        return (), describe_lark_error(error)
    return tuple(sorted(found.items(), key=lambda pair: (pair[1], pair[0]))), None


async def list_chats(
    lark: LarkConfig,
    *,
    http: LarkHttp | None = None,
    with_members: bool = True,
) -> tuple[ImChatListing, ...]:
    """列出机器人所在的群, 可选带每个群的成员 open_id."""
    api = _client(lark, http or UrllibLarkHttp(lark.proxy))
    listings: list[ImChatListing] = []
    token: str | None = None
    for _ in range(MAX_PAGES):
        payload = await _chat_page(api, token)
        for item in _as_list(payload.get("items")):
            chat_id = _as_str(item.get("chat_id"))
            if not chat_id:
                continue
            members: tuple[tuple[str, str], ...] = ()
            members_error: str | None = None
            if with_members:
                members, members_error = await _members(api, chat_id)
            listings.append(
                ImChatListing(
                    chat_id=chat_id,
                    name=_as_str(item.get("name")),
                    members=members,
                    members_error=members_error,
                )
            )
        token = _page_token(payload)
        if token is None:
            break
    return tuple(sorted(listings, key=lambda listing: (listing.name, listing.chat_id)))


def format_listings(
    listings: tuple[ImChatListing, ...],
    *,
    config_path: str | Path,
    with_members: bool = True,
) -> str:
    """把清单排成可读文档, 末尾给出该填哪两个字段."""
    lines: list[str] = []
    if not listings:
        lines.append("机器人不在任何群里; 把它拉进目标群后重跑, 或直接用私聊的 open_id")
        lines.append(PERMISSION_HINT)
        return "\n".join(lines)
    member_errors = False
    for listing in listings:
        label = listing.name or "(无名群)"
        lines.append(f"chat  {listing.chat_id}  {label}")
        if not with_members:
            continue
        for member_id, name in listing.members:
            lines.append(f"  user  {member_id}  {name or '(无名)'}")
        if listing.members_error is not None:
            member_errors = True
            lines.append(f"  (成员读不到: {listing.members_error})")
    lines.append("")
    if member_errors:
        lines.append(PERMISSION_HINT)
    lines.append(f"把放行的 ID 填进 {config_path}:")
    lines.append("  source.chats 填 chat 行的 oc_ 开头 ID, source.users 填 user 行的 ou_ 开头 ID")
    lines.append("只填 chats 表示该群所有成员都能驱动; 只填 users 表示无论私聊还是群只认这些人")
    return "\n".join(lines)


def format_inbound(event: ImInboundEvent) -> str:
    """把一条收到的消息排成 chat / user 两行, 与 --list-chats 的输出一致."""
    label = CHAT_TYPE_LABELS.get(event.chat.type, event.chat.type)
    chat_name = f"  {event.chat.name}" if event.chat.name else ""
    user_name = f"  {event.sender.name}" if event.sender.name else ""
    return f"chat  {event.chat.id}  ({label}){chat_name}\nuser  {event.sender.id}{user_name}"


async def watch_ids(
    lark: LarkConfig,
    *,
    http: LarkHttp | None = None,
    connector: WebSocketConnector | None = None,
    out: Callable[[str], None] = print,
    stop_event: asyncio.Event | None = None,
    once: bool = True,
) -> int:
    """连上长连接, 把收到的每条消息的 chat_id 与发送者 open_id 打印出来.

    不经过白名单也不驱动 agent; 默认收到第一条就退出, 只用来查自己的 ID.
    """
    stop = stop_event or asyncio.Event()

    async def on_inbound(event: ImInboundEvent) -> None:
        out(format_inbound(event))
        if once:
            stop.set()

    adapter = LarkAdapter(lark, on_inbound, http=http, connector=connector)
    await adapter.start()
    try:
        await stop.wait()
    finally:
        await adapter.stop()
    return 0


__all__ = (
    "PERMISSION_HINT",
    "ImChatListing",
    "describe_lark_error",
    "format_inbound",
    "format_listings",
    "list_chats",
    "watch_ids",
)
