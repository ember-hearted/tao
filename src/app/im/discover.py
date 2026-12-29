"""`tao im --list-chats`: 列出机器人所在的群与成员 open_id, 方便填白名单."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ai.message import JsonValue

from .lark.client import LarkApi
from .lark.config import LarkConfig, resolve_base_url
from .lark.http import LarkHttp, UrllibLarkHttp
from .lark.token import AccessToken, http_token_poster

PAGE_SIZE = 100
MAX_PAGES = 20

PERMISSION_HINT = (
    "需要应用权限 im:chat:readonly (列群) 与 im:chat.members:read (列成员); 没权限时飞书会拒绝请求"
)


@dataclass(frozen=True, slots=True)
class ImChatListing:
    chat_id: str
    name: str
    members: tuple[tuple[str, str], ...]

    def member_ids(self) -> tuple[str, ...]:
        return tuple(member_id for member_id, _ in self.members)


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


async def _members(api: LarkApi, chat_id: str) -> tuple[tuple[str, str], ...]:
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
    return tuple(sorted(found.items(), key=lambda pair: (pair[1], pair[0])))


async def list_chats(
    lark: LarkConfig,
    *,
    http: LarkHttp | None = None,
    with_members: bool = True,
) -> tuple[ImChatListing, ...]:
    """列出机器人所在的群, 可选带每个群的成员 open_id."""
    api = _client(lark, http or UrllibLarkHttp())
    listings: list[ImChatListing] = []
    token: str | None = None
    for _ in range(MAX_PAGES):
        payload = await _chat_page(api, token)
        for item in _as_list(payload.get("items")):
            chat_id = _as_str(item.get("chat_id"))
            if not chat_id:
                continue
            members = await _members(api, chat_id) if with_members else ()
            listings.append(
                ImChatListing(
                    chat_id=chat_id,
                    name=_as_str(item.get("name")),
                    members=members,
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
    for listing in listings:
        label = listing.name or "(无名群)"
        lines.append(f"chat  {listing.chat_id}  {label}")
        if not with_members:
            continue
        for member_id, name in listing.members:
            lines.append(f"  user  {member_id}  {name or '(无名)'}")
    lines.append("")
    lines.append(f"把放行的 ID 填进 {config_path}:")
    lines.append("  source.chats 填 chat 行的 oc_ 开头 ID, source.users 填 user 行的 ou_ 开头 ID")
    lines.append("只填 chats 表示该群所有成员都能驱动; 只填 users 表示无论私聊还是群只认这些人")
    return "\n".join(lines)


__all__ = (
    "PERMISSION_HINT",
    "ImChatListing",
    "format_listings",
    "list_chats",
)
