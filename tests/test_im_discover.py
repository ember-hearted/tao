"""`tao im --list-chats` 测试."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import cast

import pytest

from ai.message import JsonValue
from app.im.discover import (
    ImChatListing,
    describe_lark_error,
    format_inbound,
    format_listings,
    list_chats,
    watch_ids,
)
from app.im.entry import ImEntryOptions, run_im_list_chats, run_im_watch
from app.im.intake import ImInboundEvent
from app.im.lark.config import LarkConfig
from app.im.lark.errors import LarkApiError
from app.im.lark.http import HttpRequest, HttpResponse
from app.im.lark.proto import Frame, FrameType, encode_frame
from app.im.model import ChatRef, ImUser


def json_response(payload: JsonValue, status: int = 200) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={"content-type": "application/json"},
        body=json.dumps(payload, ensure_ascii=False).encode(),
    )


def page(items: list[dict[str, str]], token: str | None = None) -> dict[str, JsonValue]:
    data: dict[str, JsonValue] = {
        "items": cast(JsonValue, items),
        "has_more": token is not None,
        "page_token": token or "",
    }
    return {"code": 0, "data": data}


class DiscoverHttp:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        url = request.url
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return json_response({"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        if "/im/v1/chats/oc_1/members" in url:
            if "page_token=p2" in url:
                return json_response(
                    page([{"member_id": "ou_b", "name": "李四", "member_id_type": "open_id"}])
                )
            return json_response(
                page(
                    [{"member_id": "ou_a", "name": "张三", "member_id_type": "open_id"}],
                    "p2",
                )
            )
        if "/im/v1/chats/oc_2/members" in url:
            return json_response(page([{"member_id": "ou_c", "name": "王五"}]))
        if url.split("?")[0].endswith("/im/v1/chats"):
            if "page_token=next" in url:
                return json_response(page([{"chat_id": "oc_2", "name": "二群"}]))
            return json_response(
                page([{"chat_id": "oc_1", "name": "一群"}], "next"),
            )
        raise AssertionError(f"unexpected request {request.method} {url}")

    def urls(self) -> list[str]:
        return [request.url for request in self.requests]


def test_list_chats_paginates_chats_and_members() -> None:
    http = DiscoverHttp()
    lark = LarkConfig(app_id="cli_a", app_secret="secret")
    listings = asyncio.run(list_chats(lark, http=http))
    assert [listing.chat_id for listing in listings] == ["oc_1", "oc_2"]
    assert listings[0].name == "一群"
    assert listings[0].member_ids() == ("ou_a", "ou_b")
    assert listings[1].member_ids() == ("ou_c",)
    assert [name for _, name in listings[0].members] == ["张三", "李四"]
    assert any("member_id_type=open_id" in url for url in http.urls())


def test_list_chats_can_skip_members() -> None:
    http = DiscoverHttp()
    lark = LarkConfig(app_id="cli_a", app_secret="secret")
    listings = asyncio.run(list_chats(lark, http=http, with_members=False))
    assert [listing.members for listing in listings] == [(), ()]
    assert not any("/members" in url for url in http.urls())


def test_list_chats_surfaces_api_errors() -> None:
    class RefusingHttp(DiscoverHttp):
        async def send(self, request: HttpRequest) -> HttpResponse:
            if "/im/v1/chats" in request.url:
                return json_response({"code": 99991672, "msg": "no scope"}, status=403)
            return await super().send(request)

    lark = LarkConfig(app_id="cli_a", app_secret="secret")
    with pytest.raises(LarkApiError) as exc_info:
        asyncio.run(list_chats(lark, http=RefusingHttp()))
    assert exc_info.value.code == 99991672


def test_list_chats_keeps_chat_ids_when_members_are_forbidden() -> None:
    class SharingHttp(DiscoverHttp):
        async def send(self, request: HttpRequest) -> HttpResponse:
            if "/members" in request.url:
                return json_response(
                    {"code": 99991672, "msg": "Access denied, need im:chat.members:read"},
                    status=400,
                )
            return await super().send(request)

    lark = LarkConfig(app_id="cli_a", app_secret="secret")
    listings = asyncio.run(list_chats(lark, http=SharingHttp()))
    assert [listing.chat_id for listing in listings] == ["oc_1", "oc_2"]
    assert all(listing.members == () for listing in listings)
    errors = [listing.members_error for listing in listings]
    assert all(error is not None for error in errors)
    assert any("im:chat.members:read" in cast(str, error) for error in errors)
    text = format_listings(listings, config_path="/tmp/config.json")
    assert "成员读不到" in text
    assert "im:chat.members:read" in text


def test_describe_lark_error_carries_platform_message() -> None:
    error = LarkApiError(
        "GET /im/v1/chats answered 400",
        code=99991672,
        status=400,
        body={"code": 99991672, "msg": "Access denied, need im:chat.members:read"},
    )
    detail = describe_lark_error(error)
    assert detail.startswith("GET /im/v1/chats answered 400")
    assert "im:chat.members:read" in detail


def test_format_listings_prints_ids_and_hint(tmp_path: Path) -> None:
    listings = (ImChatListing(chat_id="oc_1", name="一群", members=(("ou_a", "张三"),)),)
    text = format_listings(listings, config_path=tmp_path / "config.json")
    assert "chat  oc_1  一群" in text
    assert "user  ou_a  张三" in text
    assert str(tmp_path / "config.json") in text
    assert "source.chats" in text
    assert "source.users" in text


def test_format_listings_when_bot_has_no_group(tmp_path: Path) -> None:
    text = format_listings((), config_path=tmp_path / "config.json")
    assert "不在任何群里" in text
    assert "im:chat:readonly" in text


def write_lark_config(
    path: Path,
    *,
    app_id: str = "cli_a",
    app_secret: str = "secret",
    bind: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    source: dict[str, object] = {"users": [], "chats": []}
    if bind is not None:
        source["bind"] = bind
    path.write_text(
        json.dumps(
            {
                "lark": {"app_id": app_id, "app_secret": app_secret},
                "source": source,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_run_list_chats_does_not_need_whitelist(tmp_path: Path) -> None:
    config_path = write_lark_config(tmp_path / ".tao" / "im" / "config.json")
    lines: list[str] = []
    code = asyncio.run(
        run_im_list_chats(
            ImEntryOptions(provider="", model="", cwd=str(tmp_path)),
            http=DiscoverHttp(),
            out=lines.append,
        )
    )
    assert code == 0
    text = "\n".join(lines)
    assert "chat  oc_1  一群" in text
    assert "user  ou_b  李四" in text
    assert str(config_path) in text


def test_run_list_chats_creates_template_when_missing(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as exc_info:
        asyncio.run(
            run_im_list_chats(
                ImEntryOptions(provider="", model="", cwd=str(tmp_path)),
                http=DiscoverHttp(),
                out=lambda _text: None,
            )
        )
    message = str(exc_info.value)
    assert "已创建 IM 配置模板" in message
    assert "--list-chats" in message
    assert (tmp_path / ".tao" / "im" / "config.json").is_file()


def test_missing_whitelist_error_hints_at_lookup_commands(tmp_path: Path) -> None:
    from app.im.entry import build_im_entry

    write_lark_config(tmp_path / ".tao" / "im" / "config.json", bind="off")
    with pytest.raises(ValueError) as exc_info:
        build_im_entry(ImEntryOptions(provider="p", model="m", cwd=str(tmp_path)))
    message = str(exc_info.value)
    assert "白名单" in message
    assert "--discover" in message
    assert "--list-chats" in message


def test_cli_discover_flag_is_parsed() -> None:
    from app.main import build_parser

    parsed = build_parser().parse_args(["im", "--discover", "--cwd", "/tmp"])
    assert parsed.command == "im"
    assert parsed.discover is True
    assert parsed.list_chats is False


def test_format_inbound_labels_direct_chat() -> None:
    event = ImInboundEvent(
        bot="lark:cli_a",
        self_id="ou_bot",
        event_id="ev_1",
        message_id="om_1",
        chat=ChatRef(id="oc_1", type="direct"),
        sender=ImUser(id="ou_me", name="张三"),
        text="你好",
        time=1,
    )
    text = format_inbound(event)
    assert "chat  oc_1  (私聊)" in text
    assert "user  ou_me  张三" in text


class WatchSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.queue: asyncio.Queue[bytes | Exception] = asyncio.Queue()
        self.closed = False

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def recv(self) -> bytes:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
        self.queue.put_nowait(ConnectionError("closed"))

    def push(self, data: bytes) -> None:
        self.queue.put_nowait(data)


class WatchConnector:
    def __init__(self) -> None:
        self.sockets: list[WatchSocket] = []

    async def connect(self, url: str) -> WatchSocket:
        del url
        socket = WatchSocket()
        self.sockets.append(socket)
        return socket


class WatchHttp:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        url = request.url
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return json_response({"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        if url.endswith("/bot/v3/info"):
            return json_response({"code": 0, "bot": {"open_id": "ou_bot", "app_name": "TAO"}})
        if url.endswith("/callback/ws/endpoint"):
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "URL": "wss://example.test/ws?service_id=7&device_id=d",
                        "ClientConfig": {"PingInterval": 120},
                    },
                }
            )
        raise AssertionError(f"unexpected request {request.method} {url}")


def message_frame(
    *,
    message_id: str = "om_1",
    event_id: str = "ev_1",
    chat_id: str = "oc_1",
    sender: str = "ou_me",
    chat_type: str = "p2p",
) -> bytes:
    envelope: dict[str, JsonValue] = {
        "schema": "2.0",
        "header": {
            "event_type": "im.message.receive_v1",
            "event_id": event_id,
            "app_id": "cli_a",
        },
        "event": {
            "sender": {"sender_id": {"open_id": sender}, "sender_type": "user"},
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_type": "text",
                "content": json.dumps({"text": "你好"}, ensure_ascii=False),
                "create_time": "1700000000000",
            },
        },
    }
    return encode_frame(
        Frame(
            seq_id=1,
            service=7,
            method=int(FrameType.data),
            headers=(
                ("type", "event"),
                ("message_id", f"frame-{event_id}"),
                ("sum", "1"),
                ("seq", "0"),
            ),
            payload=json.dumps(envelope, ensure_ascii=False).encode(),
        )
    )


async def wait_until(predicate: object, timeout: float = 2.0) -> None:
    from collections.abc import Callable as _Callable

    check = cast(_Callable[[], bool], predicate)
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


def test_watch_ids_prints_chat_and_user_from_p2p_message() -> None:
    async def scenario() -> None:
        connector = WatchConnector()
        lines: list[str] = []
        task = asyncio.create_task(
            watch_ids(
                LarkConfig(app_id="cli_a", app_secret="secret"),
                http=WatchHttp(),
                connector=connector,
                out=lines.append,
            )
        )
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(message_frame(chat_id="oc_direct", sender="ou_me"))
        assert await asyncio.wait_for(task, 3.0) == 0
        text = "\n".join(lines)
        assert "chat  oc_direct  (私聊)" in text
        assert "user  ou_me" in text
        assert socket.closed

    asyncio.run(scenario())


def test_run_im_watch_uses_lark_section_only(tmp_path: Path) -> None:
    async def scenario() -> None:
        config_path = write_lark_config(tmp_path / ".tao" / "im" / "config.json")
        connector = WatchConnector()
        lines: list[str] = []
        task = asyncio.create_task(
            run_im_watch(
                ImEntryOptions(provider="", model="", cwd=str(tmp_path)),
                http=WatchHttp(),
                connector=connector,
                out=lines.append,
            )
        )
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(message_frame())
        assert await asyncio.wait_for(task, 3.0) == 0
        text = "\n".join(lines)
        assert "正在监听" in text
        assert "user  ou_me" in text
        assert str(config_path) in text

    asyncio.run(scenario())


def test_cli_list_chats_flag_reports_template(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from unittest.mock import patch

    from app.main import build_parser, main

    parsed = build_parser().parse_args(["im", "--list-chats", "--cwd", str(tmp_path)])
    assert parsed.command == "im"
    assert parsed.list_chats is True

    with patch("app.main.load_settings", return_value={}):
        code = main(["im", "--list-chats", "--cwd", str(tmp_path)])
    assert code == 2
    captured = capsys.readouterr()
    assert "列出群会话失败" in captured.err
    assert "已创建 IM 配置模板" in captured.err
