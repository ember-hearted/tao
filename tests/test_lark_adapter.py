"""Lark 入站解码、卡片回调解析与 adapter 测试."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from ai.message import JsonValue
from app.im import (
    ChatRef,
    ImConfig,
    ImHandled,
    ImInboundEvent,
    ImIntake,
    ImMessageEvent,
    ImNext,
    ImOutcome,
    ImSourceConfig,
    ImSourceRegistry,
    ImStore,
)
from app.im.lark.adapter import LarkAdapter, receive_id_type_of
from app.im.lark.config import LarkConfig
from app.im.lark.decode import (
    LarkCardAction,
    chat_kind_of,
    decode_menu_event,
    decode_message_event,
    parse_card_action,
)
from app.im.lark.errors import LarkPlatformError
from app.im.lark.events import LarkRawEvent, parse_event_envelope
from app.im.lark.http import HttpRequest, HttpResponse
from app.im.lark.proto import Frame, FrameType, decode_frame, encode_frame


def json_response(payload: JsonValue, status: int = 200) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={"content-type": "application/json"},
        body=json.dumps(payload, ensure_ascii=False).encode(),
    )


def raw_event(
    event: dict[str, JsonValue],
    *,
    event_type: str = "im.message.receive_v1",
    event_id: str = "ev_1",
    app_id: str = "cli_a",
) -> LarkRawEvent:
    return parse_event_envelope(
        cast(
            JsonValue,
            {
                "schema": "2.0",
                "header": {
                    "event_type": event_type,
                    "event_id": event_id,
                    "app_id": app_id,
                    "create_time": "2026-10-25T02:00:00Z",
                },
                "event": event,
            },
        )
    )


def message_event(
    *,
    message_id: str = "om_1",
    chat_id: str = "oc_1",
    chat_type: str = "p2p",
    message_type: str = "text",
    content: JsonValue = None,
    mentions: JsonValue = None,
    sender_id: str = "ou_user",
    sender_type: str = "user",
    create_time: str = "1700000000000",
    **extra: JsonValue,
) -> LarkRawEvent:
    wire_content = (
        json.dumps(content, ensure_ascii=False)
        if isinstance(content, dict | list)
        else (content if isinstance(content, str) else json.dumps({"text": "hi"}))
    )
    message: dict[str, JsonValue] = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": wire_content,
        "create_time": create_time,
    }
    if mentions is not None:
        message["mentions"] = mentions
    message.update(extra)
    return raw_event(
        {
            "sender": {
                "sender_id": {"open_id": sender_id},
                "sender_type": sender_type,
            },
            "message": message,
        }
    )


def test_decode_text_mentions_quote_and_sender() -> None:
    raw = message_event(
        content={"text": "@_user_1 你好 @_all"},
        mentions=[
            {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "机器人"},
            {"key": "@_all", "mentioned_type": "all"},
        ],
        parent_id="om_parent",
        sender_id="ou_bot",
        sender_type="app",
    )
    event = decode_message_event(
        raw,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=500,
    )
    assert event is not None
    assert event.bot == "lark:cli_a"
    assert event.self_id == "ou_bot"
    assert event.event_id == "ev_1"
    assert event.message_id == "om_1"
    assert event.chat.id == "oc_1" and event.chat.type == "direct"
    assert event.sender.id == "ou_bot"
    assert event.sender.is_bot and event.sender.self_
    assert event.text == "@机器人 你好 @所有人"
    assert event.mentions.self_ and event.mentions.all_
    assert event.mentions.users == ("ou_bot",)
    assert event.quote is not None
    assert event.quote.key == "lark:cli_a|om_parent"
    assert event.time == 1_700_000_000_000
    assert isinstance(event.content, dict)
    assert event.content["kind"] == "text"
    assert event.content["text"] == event.text
    assert isinstance(event.referrer, dict)
    assert event.referrer["event_id"] == "ev_1"
    assert event.referrer["chatType"] == "direct"
    assert event.referrer["chatId"] == "oc_1"
    assert event.referrer["messageId"] == "om_1"

    group = message_event(
        chat_type="group",
        content={"text": "大家好"},
        mentions=[{"key": "@_user_1", "id": {"open_id": "ou_other"}, "name": "别人"}],
    )
    group_event = decode_message_event(
        group,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert group_event is not None
    assert group_event.chat.type == "group"
    assert not group_event.mentions.self_
    assert group_event.mentions.users == ("ou_other",)
    assert group_event.quote is None


def test_decode_thread_and_topic_chats() -> None:
    reply = message_event(
        message_id="om_reply",
        chat_type="group",
        thread_id="th_1",
        root_id="om_root",
    )
    reply_event = decode_message_event(
        reply,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert reply_event is not None
    assert reply_event.chat.type == "thread"
    assert reply_event.chat.id == "oc_1#om_root"
    assert reply_event.chat.parent is not None
    assert reply_event.chat.parent.id == "oc_1"
    assert reply_event.chat.parent.type == "group"
    assert reply_event.chat.root_message_id == "om_root"
    assert isinstance(reply_event.referrer, dict)
    assert reply_event.referrer["chatType"] == "group"
    assert reply_event.referrer["chatId"] == "oc_1"

    topic = message_event(
        message_id="om_root_new",
        chat_type="group",
        thread_id="th_new",
    )
    topic_event = decode_message_event(
        topic,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert topic_event is not None
    assert topic_event.chat.id == "oc_1#om_root_new"
    assert topic_event.chat.parent is not None
    assert topic_event.chat.parent.type == "topic"
    assert topic_event.chat.root_message_id == "om_root_new"
    assert isinstance(topic_event.referrer, dict)
    assert topic_event.referrer["chatType"] == "topic"

    quoted = message_event(root_id="om_root", parent_id="om_parent")
    quoted_event = decode_message_event(
        quoted,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert quoted_event is not None
    assert quoted_event.chat.type == "direct"
    assert quoted_event.chat.id == "oc_1"
    assert quoted_event.quote is not None
    assert quoted_event.quote.key == "lark:cli_a|om_parent"


def test_decode_post_and_other_message_types() -> None:
    post = message_event(
        message_type="post",
        content={
            "title": "标题",
            "content": [
                [
                    {"tag": "text", "text": "你好 "},
                    {"tag": "at", "user_id": "@_user_1", "user_name": "Bot"},
                    {"tag": "a", "text": "链接", "href": "https://x"},
                ],
                [{"tag": "img", "image_key": "img"}],
                [{"tag": "code_block", "text": "code"}],
                [{"tag": "media", "file_key": "file"}],
                [{"tag": "at", "user_id": "@_all"}],
            ],
        },
        mentions=[{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "机器人"}],
    )
    post_event = decode_message_event(
        post,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert post_event is not None
    assert post_event.text.splitlines()[0] == "标题"
    assert "@机器人" in post_event.text
    assert "链接 (https://x)" in post_event.text
    assert "[图片]" in post_event.text
    assert "code" in post_event.text
    assert "[视频]" in post_event.text
    assert "@所有人" in post_event.text
    assert post_event.mentions.self_
    assert post_event.mentions.all_ is False

    localized = message_event(
        message_type="post",
        content={
            "zh_cn": {
                "title": "本地化",
                "content": [[{"tag": "text", "text": "正文"}]],
            }
        },
    )
    localized_event = decode_message_event(
        localized,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert localized_event is not None
    assert "本地化" in localized_event.text and "正文" in localized_event.text

    cases: list[tuple[str, JsonValue, str]] = [
        ("image", {"image_key": "i"}, "[图片]"),
        ("file", {"file_key": "f", "file_name": "a.pdf"}, "[文件 a.pdf]"),
        ("file", {}, "[文件]"),
        ("audio", {"file_key": "a"}, "[语音]"),
        ("media", {"file_key": "v"}, "[视频]"),
        ("sticker", {}, "[表情]"),
        ("unknown", {}, "raw-body"),
        ("unknown", "", "[unknown]"),
    ]
    for message_type, content, expected in cases:
        raw = message_event(message_type=message_type, content=content)
        if message_type == "unknown" and content == {}:
            raw = message_event(message_type=message_type, content="raw-body")
        event = decode_message_event(
            raw,
            bot_id="lark:cli_a",
            self_id="ou_bot",
            now=1,
        )
        assert event is not None
        assert event.text == expected

    card = message_event(
        message_type="interactive",
        content={
            "schema": "2.0",
            "header": {"title": {"content": "卡片标题"}},
            "body": {
                "elements": [
                    {"tag": "markdown", "content": "卡片正文"},
                    {"tag": "button", "text": {"content": "按钮"}},
                ]
            },
        },
    )
    card_event = decode_message_event(
        card,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert card_event is not None
    assert "卡片标题" in card_event.text
    assert "卡片正文" in card_event.text
    assert "按钮" in card_event.text

    forward = message_event(message_type="merge_forward", content="转发标题")
    forward_event = decode_message_event(
        forward,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert forward_event is not None
    assert forward_event.text == "转发标题"

    invalid_json = message_event(message_type="text", content="{bad")
    invalid_event = decode_message_event(
        invalid_json,
        bot_id="lark:cli_a",
        self_id="ou_bot",
        now=1,
    )
    assert invalid_event is not None
    assert invalid_event.text == "{bad"
    assert isinstance(invalid_event.content, dict)
    assert invalid_event.content["raw"] == "{bad"


def test_decode_rejects_missing_identity_or_wrong_event() -> None:
    raw = raw_event({})
    assert decode_message_event(raw, bot_id="lark:cli_a", self_id="ou_bot", now=1) is None
    no_chat = raw_event({"message": {"message_id": "om"}})
    assert decode_message_event(no_chat, bot_id="lark:cli_a", self_id="ou_bot", now=1) is None
    other = raw_event({"message": {"message_id": "om", "chat_id": "oc"}}, event_type="other")
    assert decode_message_event(other, bot_id="lark:cli_a", self_id="ou_bot", now=1) is None
    assert chat_kind_of("p2p") == "direct"
    assert chat_kind_of("topic") == "topic"
    assert chat_kind_of(None) == "group"


def test_menu_only_resolves_known_actions_for_the_operators_direct_chat() -> None:
    def decode(key: JsonValue, operator: JsonValue, chat: ChatRef | None) -> ImInboundEvent | None:
        raw = raw_event(
            {
                "event_key": key,
                "operator": operator,
                "timestamp": 1700000000,
                "chat_id": "oc_other",
            },
            event_type="application.bot.menu_v6",
        )
        return decode_menu_event(
            raw,
            bot_id="lark:cli_a",
            self_id="ou_bot",
            now=10,
            direct_chat=lambda user: chat if user == "ou_user" else None,
        )

    direct = ChatRef(id="oc_1", type="direct")
    operator: JsonValue = {"operator_id": {"open_id": "ou_user"}}
    commands = {
        "compact": "/compact",
        "stop": "/stop",
        "steer": "/steer",
        "lead_status": "/lead status",
        "lead_pause": "/lead pause",
        "lead_resume": "/lead resume",
        "lead_demote": "/lead demote",
        "lead_promote": "/lead promote",
    }
    for key, text in commands.items():
        event = decode(key, operator, direct)
        assert event is not None and event.text == text
        assert event.chat == direct and event.sender.id == "ou_user"
        assert event.event_id == "ev_1" and event.time == 1700000000000
        assert event.content == {"kind": "application.bot.menu_v6", "event_key": key}
    assert decode("new", operator, direct) is None
    assert decode("lead_unknown", operator, direct) is None
    assert decode(["stop"], operator, direct) is None
    assert decode("stop", {"operator_id": "ou_user"}, direct) is None
    assert decode("stop", operator, None) is None
    assert decode("stop", operator, ChatRef(id="oc_group", type="group")) is None


def test_parse_card_action() -> None:
    raw = raw_event(
        {
            "operator": {"open_id": "ou_user", "user_id": "u"},
            "context": {"open_chat_id": "oc_1", "open_message_id": "om_card"},
            "action": {
                "tag": "button",
                "value": {"v4": {"id": "approve", "data": "1"}},
                "form_value": {"field": "value"},
                "option": "a",
                "options": ["a", "b", 3],
                "checked": True,
            },
        },
        event_type="card.action.trigger",
        event_id="card_ev",
    )
    action = parse_card_action(raw)
    assert action == LarkCardAction(
        event_id="card_ev",
        chat_id="oc_1",
        message_id="om_card",
        user_id="ou_user",
        tag="button",
        value={"v4": {"id": "approve", "data": "1"}},
        form_value={"field": "value"},
        option="a",
        options=("a", "b"),
        checked=True,
        raw=raw.event,
    )
    empty = parse_card_action(raw_event({}, event_type="card.action.trigger"))
    assert empty.chat_id is None and empty.checked is None and empty.options == ()


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.queue: asyncio.Queue[bytes | Exception] = asyncio.Queue()
        self.closed = False

    async def send(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(data)

    async def recv(self) -> bytes:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(ConnectionError("closed"))

    def push(self, data: bytes) -> None:
        self.queue.put_nowait(data)


class FakeConnector:
    def __init__(self) -> None:
        self.sockets: list[FakeSocket] = []
        self.urls: list[str] = []

    async def connect(self, url: str) -> FakeSocket:
        self.urls.append(url)
        socket = FakeSocket()
        self.sockets.append(socket)
        return socket


class RouterHttp:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self.bot_info: JsonValue = {"open_id": "ou_bot", "app_name": "TAO"}
        self.message_responses: list[HttpResponse] = []

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        url = request.url
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return json_response({"code": 0, "tenant_access_token": "token-1", "expire": 7200})
        if url.endswith("/bot/v3/info"):
            return json_response({"code": 0, "bot": self.bot_info})
        if url.endswith("/callback/ws/endpoint"):
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "URL": "wss://example.test/ws?service_id=7&device_id=d",
                        "ClientConfig": {"PingInterval": 0.05},
                    },
                }
            )
        if self.message_responses:
            return self.message_responses.pop(0)
        raise AssertionError(f"unexpected request {request.method} {url}")


def data_event_frame(raw: LarkRawEvent, *, message_id: str = "frame-1") -> bytes:
    payload: dict[str, JsonValue] = {
        "schema": "2.0",
        "header": {
            "event_type": raw.header.event_type,
            "event_id": raw.header.event_id,
            "app_id": raw.header.app_id,
        },
        "event": raw.event,
    }
    return encode_frame(
        Frame(
            seq_id=1,
            service=7,
            method=int(FrameType.data),
            headers=(
                ("type", "event"),
                ("message_id", message_id),
                ("sum", "1"),
                ("seq", "0"),
            ),
            payload=json.dumps(payload).encode(),
        )
    )


def control_frame(kind: str) -> bytes:
    return encode_frame(
        Frame(
            service=7,
            method=int(FrameType.control),
            headers=(("type", kind),),
        )
    )


async def wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.005)


def test_adapter_start_inbound_card_stop_and_missing_identity() -> None:
    async def scenario() -> None:
        http = RouterHttp()
        connector = FakeConnector()
        inbound: list[ImInboundEvent] = []
        actions: list[LarkCardAction] = []

        async def on_inbound(event: ImInboundEvent) -> None:
            inbound.append(event)

        async def on_card(action: LarkCardAction) -> dict[str, JsonValue]:
            actions.append(action)
            return {"toast": {"type": "info", "content": "ok"}}

        adapter = LarkAdapter(
            LarkConfig(app_id="cli_a", app_secret="sec"),
            on_inbound,
            on_card_action=on_card,
            http=http,
            connector=connector,
        )
        await adapter.start()
        await adapter.start()
        assert adapter.started
        assert adapter.self_id == "ou_bot"
        assert adapter.bot_name == "TAO"
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(control_frame("pong"))

        raw = message_event(
            content={"text": "@_user_1 hi"},
            mentions=[
                {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "Tao"},
            ],
        )
        socket.push(data_event_frame(raw))
        await wait_until(lambda: len(inbound) == 1)
        assert inbound[0].text == "@Tao hi"
        assert inbound[0].mentions.self_

        await wait_until(
            lambda: any(
                frame.method == int(FrameType.data)
                for frame in (decode_frame(item) for item in socket.sent)
            )
        )
        card = raw_event(
            {
                "operator": {"open_id": "ou_user"},
                "context": {
                    "open_chat_id": "oc_1",
                    "open_message_id": "om_card",
                },
                "action": {"tag": "button", "value": {"v4": {"id": "ok"}}},
            },
            event_type="card.action.trigger",
            event_id="card_1",
        )
        socket.push(data_event_frame(card, message_id="frame-card"))
        await wait_until(lambda: len(actions) == 1)
        assert actions[0].message_id == "om_card"
        await wait_until(
            lambda: (
                sum(
                    1
                    for frame in (decode_frame(item) for item in socket.sent)
                    if frame.method == int(FrameType.data)
                )
                == 2
            )
        )
        card_acks = [
            frame
            for frame in (decode_frame(item) for item in socket.sent)
            if frame.method == int(FrameType.data)
        ]
        decoded = json.loads(base64.b64decode(str(json.loads(card_acks[1].payload)["data"])))
        assert decoded == {"toast": {"type": "info", "content": "ok"}}

        await adapter.stop()
        assert not adapter.started
        assert socket.closed
        await adapter.stop()
        await adapter.start()
        await wait_until(lambda: len(connector.sockets) == 2)
        await adapter.stop()

        bad_http = RouterHttp()
        bad_http.bot_info = {}
        bad = LarkAdapter(
            LarkConfig(app_id="cli_a", app_secret="sec"),
            on_inbound,
            http=bad_http,
            connector=FakeConnector(),
        )
        with pytest.raises(LarkPlatformError):
            await bad.start()
        assert not bad.started
        bad.invalidate_token()
        assert bad.classify(LarkPlatformError("retryable", "x")).kind == "retryable"

    asyncio.run(scenario())


def test_adapter_feeds_real_host_intake_and_store(tmp_path: Path) -> None:
    async def scenario() -> None:
        root = tmp_path / "im"
        config = ImConfig(source_wait_ms=0)
        store = ImStore(root)
        await store.start()
        sources = ImSourceRegistry(config.source_wait_ms)
        sources.provide(ImSourceConfig(id="lark", bot="lark:cli_a", writable=True))
        intake = ImIntake(config, store, sources)
        handled: list[str] = []

        async def listener(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del proceed
            handled.append(event.message.key)
            return ImHandled(by="test")

        intake.on_message(listener)
        http = RouterHttp()
        connector = FakeConnector()
        adapter = LarkAdapter(
            LarkConfig(app_id="cli_a", app_secret="sec"),
            intake.receive,
            http=http,
            connector=connector,
        )
        await adapter.start()
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(control_frame("pong"))
        socket.push(
            data_event_frame(
                message_event(
                    message_id="om_1",
                    chat_id="oc_1",
                    chat_type="group",
                    content={"text": "@_user_1 你好"},
                    mentions=[
                        {
                            "key": "@_user_1",
                            "id": {"open_id": "ou_bot"},
                            "name": "Tao",
                        }
                    ],
                )
            )
        )
        await wait_until(lambda: handled == ["lark:cli_a|om_1"])
        stored = store.latest("lark:cli_a|oc_1")
        assert stored is not None
        assert stored.text == "@Tao 你好"
        assert stored.sender.id == "ou_user"
        assert stored.mentions.self_
        assert stored.addressed
        state = store.state(stored.key)
        assert state is not None and state.dispatch == "done"
        await adapter.stop()
        await intake.dispose()
        await store.dispose()

    asyncio.run(scenario())


def test_adapter_send_text_card_update_patch_delete() -> None:
    async def scenario() -> None:
        http = RouterHttp()
        adapter = LarkAdapter(
            LarkConfig(app_id="cli_a", app_secret="sec"),
            lambda event: asyncio.sleep(0),
            http=http,
        )
        http.message_responses.extend(
            [
                json_response(
                    {
                        "code": 0,
                        "data": {
                            "message_id": "om_1",
                            "chat_id": "oc_1",
                            "create_time": "1700000000000",
                        },
                    }
                ),
                json_response({"code": 0, "data": {"message_id": "om_2"}}),
                json_response({"code": 0, "data": {"message_id": "om_3"}}),
                json_response({"code": 0}),
                json_response({"code": 0}),
                json_response({"code": 0}),
            ]
        )
        sent = await adapter.send_text("oc_1", "你好", uuid="u1")
        assert sent.id == "om_1"
        assert sent.chat_id == "oc_1"
        assert sent.time == 1_700_000_000_000
        reply = await adapter.send_text("oc_1", "回复", reply_to="om_1")
        assert reply.id == "om_2"
        assert reply.chat_id == "oc_1"
        card = await adapter.send_card(
            "ou_user",
            {
                "schema": "2.0",
                "config": {"update_multi": True},
                "body": {"elements": []},
            },
        )
        assert card.id == "om_3"
        await adapter.update_text("om_1", "新文本")
        await adapter.patch_card("om_1", {"schema": "2.0", "body": {"elements": []}})
        await adapter.delete_message("om_1")

        message_requests = [
            request for request in http.requests if "/im/v1/messages" in request.url
        ]
        assert message_requests[0].url.endswith("/im/v1/messages?receive_id_type=chat_id")
        first_body = json.loads(message_requests[0].body or b"{}")
        assert first_body["receive_id"] == "oc_1"
        assert first_body["msg_type"] == "text"
        assert first_body["uuid"] == "u1"
        assert json.loads(first_body["content"]) == {"text": "你好"}
        assert message_requests[1].url.endswith("/im/v1/messages/om_1/reply")
        reply_body = json.loads(message_requests[1].body or b"{}")
        assert "receive_id" not in reply_body
        assert message_requests[2].url.endswith("/im/v1/messages?receive_id_type=open_id")
        assert json.loads(message_requests[2].body or b"{}")["receive_id"] == "ou_user"
        update = message_requests[3]
        assert update.method == "PUT"
        assert json.loads(json.loads(update.body or b"{}")["content"]) == {"text": "新文本"}
        patch = message_requests[4]
        assert patch.method == "PATCH"
        assert json.loads(patch.body or b"{}")["content"].startswith('{"schema":"2.0"')
        assert message_requests[5].method == "DELETE"

        assert receive_id_type_of("ou_1") == "open_id"
        assert receive_id_type_of("on_1") == "union_id"
        assert receive_id_type_of("oc_1") == "chat_id"

    asyncio.run(scenario())
