"""Lark 长连接协议、分片与重连测试."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from typing import cast

import pytest

from ai.message import JsonValue
from app.im.lark.config import LarkConfig, LarkWsConfig
from app.im.lark.errors import LarkPlatformError
from app.im.lark.events import LarkRawEvent, parse_event_envelope
from app.im.lark.http import HttpRequest, HttpResponse
from app.im.lark.proto import FragmentCache, Frame, FrameType, decode_frame, encode_frame
from app.im.lark.ws import (
    DefaultWebSocketConnector,
    LarkConnectionStatus,
    LarkLongConnection,
    fetch_ws_gateway,
    is_admitted_event,
    websocket_proxy,
)


class Clock:
    def __init__(self, value: int = 1_000_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


class GatewayHttp:
    def __init__(self, responses: list[HttpResponse | Exception]) -> None:
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected gateway request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def gateway_response(
    *,
    url: str = "wss://open.feishu.cn/callback/ws/open?service_id=7&device_id=dev",
    ping: JsonValue = 0.05,
    status: int = 200,
    code: int = 0,
    data: JsonValue = None,
) -> HttpResponse:
    payload: dict[str, JsonValue]
    if data is not None:
        payload = {"code": code, "data": data}
    else:
        payload = {
            "code": code,
            "data": {
                "URL": url,
                "ClientConfig": {"PingInterval": ping},
            },
        }
    return HttpResponse(
        status=status,
        headers={},
        body=json.dumps(payload).encode(),
    )


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.queue: asyncio.Queue[bytes | str | Exception] = asyncio.Queue()
        self.closed = False

    async def send(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("socket closed")
        self.sent.append(data)

    async def recv(self) -> bytes | str:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(ConnectionError("closed"))

    def push(self, data: bytes | str | Exception) -> None:
        self.queue.put_nowait(data)


class FakeConnector:
    def __init__(self, fail: Exception | None = None) -> None:
        self.urls: list[str] = []
        self.sockets: list[FakeSocket] = []
        self.fail = fail

    async def connect(self, url: str) -> FakeSocket:
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        socket = FakeSocket()
        self.sockets.append(socket)
        return socket


def envelope(
    event_type: str = "im.message.receive_v1",
    *,
    event_id: str = "ev_1",
    app_id: str = "cli_a",
    event: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    return {
        "schema": "2.0",
        "header": {
            "event_type": event_type,
            "event_id": event_id,
            "app_id": app_id,
            "create_time": "2026-10-25T02:00:00Z",
        },
        "event": event or {},
    }


def data_frame(
    payload: JsonValue,
    *,
    message_id: str = "frame-1",
    total: int = 1,
    seq: int = 0,
    service: int = 7,
    headers: tuple[tuple[str, str], ...] | None = None,
    payload_bytes: bytes | None = None,
) -> bytes:
    body = payload_bytes if payload_bytes is not None else json.dumps(payload).encode()
    frame_headers = headers or (
        ("type", "event"),
        ("message_id", message_id),
        ("sum", str(total)),
        ("seq", str(seq)),
    )
    return encode_frame(
        Frame(
            seq_id=1,
            log_id=2,
            service=service,
            method=int(FrameType.data),
            headers=frame_headers,
            payload=body,
        )
    )


def control_frame(kind: str, *, service: int = 7, payload: bytes = b"") -> bytes:
    return encode_frame(
        Frame(
            service=service,
            method=int(FrameType.control),
            headers=(("type", kind),),
            payload=payload,
        )
    )


async def wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.005)


def test_proto_frame_roundtrip_and_unknown_fields() -> None:
    frame = Frame(
        seq_id=9,
        log_id=10,
        service=7,
        method=int(FrameType.data),
        headers=(("type", "event"), ("message_id", "m1")),
        payload_encoding="json",
        payload_type="event",
        payload=b"payload",
        log_id_new="new-log",
    )
    encoded = encode_frame(frame)
    assert decode_frame(encoded) == frame
    updated = frame.with_header("biz_rt", "0")
    assert updated.header_dict()["biz_rt"] == "0"

    base = encode_frame(Frame(seq_id=1, log_id=0, service=7, method=1))
    unknown = (
        base
        + bytes([(10 << 3) | 0, 1])
        + bytes([(11 << 3) | 1])
        + b"\x00" * 8
        + bytes([(12 << 3) | 2, 2])
        + b"ok"
        + bytes([(13 << 3) | 5])
        + b"\x00" * 4
    )
    assert decode_frame(unknown).service == 7
    with pytest.raises(ValueError):
        decode_frame(b"\x08")
    with pytest.raises(ValueError):
        decode_frame(bytes([(30 << 3) | 3, 0]))
    with pytest.raises(ValueError):
        decode_frame(bytes([(8 << 3) | 0, 1]))
    with pytest.raises(ValueError):
        decode_frame(bytes([0x80]))
    with pytest.raises(ValueError):
        decode_frame(bytes([(5 << 3) | 2, 5]) + b"\xff\xfe")


def test_fragment_cache_reassembles_validates_and_expires() -> None:
    clock = Clock()
    cache = FragmentCache(max_parts=3, max_bytes=10, max_pending=2, timeout_ms=100, clock=clock)
    assert cache.retrieve("m", 2, 0, b"abc") is None
    # 重复分片相同内容不算缺失.
    assert cache.retrieve("m", 2, 0, b"abc") is None
    assert cache.retrieve("m", 2, 1, b"de") == b"abcde"
    assert cache.retrieve("m2", 2, 0, b"x") is None
    assert cache.retrieve("m2", 2, 1, b"y") == b"xy"
    assert cache.retrieve("conflict", 2, 0, b"a") is None
    with pytest.raises(ValueError):
        cache.retrieve("conflict", 3, 0, b"a")

    with pytest.raises(ValueError):
        cache.retrieve("x", 0, 0, b"a")
    with pytest.raises(ValueError):
        cache.retrieve("x", 2, 2, b"a")
    with pytest.raises(ValueError):
        cache.retrieve("x", 4, 0, b"a")
    with pytest.raises(ValueError):
        cache.retrieve("x", 2, 0, b"12345678901")

    cache.retrieve("a", 2, 0, b"1")
    cache.retrieve("b", 2, 0, b"2")
    with pytest.raises(ValueError):
        cache.retrieve("c", 2, 0, b"3")
    clock.advance(101)
    cache.retrieve("a", 2, 0, b"1")
    cache.retrieve("b", 2, 0, b"2")
    assert cache.retrieve("b", 2, 1, b"2") == b"22"

    cache.retrieve("size", 3, 0, b"12345")
    cache.retrieve("size", 3, 1, b"12345")
    with pytest.raises(ValueError):
        cache.retrieve("size", 3, 2, b"1")
    cache.clear()
    assert cache.retrieve("after-clear", 1, 0, b"z") == b"z"


def test_event_envelope_and_admission_helpers() -> None:
    raw = parse_event_envelope(cast(JsonValue, envelope()))
    assert raw.header.event_type == "im.message.receive_v1"
    assert raw.header.app_id == "cli_a"
    assert (
        parse_event_envelope(cast(JsonValue, envelope(event=cast(dict[str, JsonValue], {})))).event
        == {}
    )
    with pytest.raises(TypeError):
        parse_event_envelope(None)
    with pytest.raises(TypeError):
        parse_event_envelope({"schema": "1.0"})
    with pytest.raises(TypeError):
        parse_event_envelope({"schema": "2.0", "header": {}})
    assert is_admitted_event("im.message.receive_v1", False)
    assert is_admitted_event("card.action.trigger", True)
    assert not is_admitted_event("card.action.trigger", False)
    assert not is_admitted_event("unknown", True)


def test_fetch_ws_gateway_valid_and_invalid() -> None:
    config = LarkConfig(app_id="cli_a", app_secret="sec")

    async def scenario() -> None:
        http = GatewayHttp([gateway_response()])
        gateway = await fetch_ws_gateway(http, config)
        assert gateway.service_id == 7
        assert gateway.ping_interval_ms == 50
        assert http.requests[0].url == "https://open.feishu.cn/callback/ws/endpoint"
        body = json.loads(http.requests[0].body or b"{}")
        assert body == {"AppID": "cli_a", "AppSecret": "sec"}

        bad_cases: list[HttpResponse | Exception] = [
            RuntimeError("network"),
            HttpResponse(500, {}, b"not-json"),
            HttpResponse(200, {}, json.dumps({"code": 1}).encode()),
            gateway_response(url="https://no-service"),
            gateway_response(ping=0),
            gateway_response(status=500),
        ]
        for bad in bad_cases:
            bad_http = GatewayHttp([bad])
            with pytest.raises(LarkPlatformError):
                await fetch_ws_gateway(bad_http, config)

    asyncio.run(scenario())


def test_long_connection_handshake_ping_event_fragments_and_ack() -> None:
    async def scenario() -> None:
        http = GatewayHttp([gateway_response()])
        connector = FakeConnector()
        events: list[LarkRawEvent] = []
        statuses: list[LarkConnectionStatus] = []

        async def on_event(event: LarkRawEvent) -> None:
            events.append(event)

        def on_status(status: LarkConnectionStatus, error: Exception | None) -> None:
            del error
            statuses.append(status)

        connection = LarkLongConnection(
            LarkConfig(app_id="cli_a", app_secret="sec"),
            http,
            on_event,
            connector=connector,
            on_status=on_status,
        )
        await connection.start()
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: len(socket.sent) >= 1)
        ping = decode_frame(socket.sent[0])
        assert ping.method == int(FrameType.control)
        assert ping.service == 7
        assert ping.header_dict()["type"] == "ping"
        assert connection.status == "online"

        # 平台 ping 也得到 pong 控制帧.
        socket.push(control_frame("ping"))
        await wait_until(
            lambda: any(
                decode_frame(raw).header_dict().get("type") == "pong" for raw in socket.sent
            )
        )

        socket.push(control_frame("pong", payload=b'{"PingInterval":0.05}'))
        event = envelope(event={"message_id": "om_1"})
        socket.push(data_frame(cast(JsonValue, event)))
        await wait_until(lambda: len(events) == 1)
        acks = [
            frame
            for frame in (decode_frame(raw) for raw in socket.sent)
            if frame.method == int(FrameType.data)
        ]
        assert len(acks) == 1
        assert acks[0].header_dict()["biz_rt"] == "0"
        assert json.loads(acks[0].payload) == {"code": 200}

        # 分片事件在收齐后才派发和 ACK.
        body = json.dumps(envelope(event={"message_id": "om_2"}, event_id="ev_2")).encode()
        socket.push(
            data_frame(
                cast(JsonValue, None), message_id="frag", total=2, seq=0, payload_bytes=body[:10]
            )
        )
        await asyncio.sleep(0.02)
        assert len(events) == 1
        socket.push(
            data_frame(
                cast(JsonValue, None), message_id="frag", total=2, seq=1, payload_bytes=body[10:]
            )
        )
        await wait_until(lambda: len(events) == 2)
        acks = [
            frame
            for frame in (decode_frame(raw) for raw in socket.sent)
            if frame.method == int(FrameType.data)
        ]
        assert len(acks) == 2

        socket.push(control_frame("ignored"))
        await connection.stop()
        assert connection.status == "offline"
        assert socket.closed
        assert statuses[0] == "connecting" and "online" in statuses
        await connection.stop()
        http.responses.append(gateway_response())
        await connection.start()
        await wait_until(lambda: len(connector.sockets) >= 2)
        await connection.stop()

    asyncio.run(scenario())


def test_long_connection_card_callbacks_and_event_failure() -> None:
    async def scenario() -> None:
        http = GatewayHttp([gateway_response()])
        connector = FakeConnector()
        events: list[LarkRawEvent] = []
        answers: list[LarkRawEvent] = []

        async def on_event(event: LarkRawEvent) -> None:
            events.append(event)
            if event.header.event_id == "fail":
                raise RuntimeError("intake boom")

        async def on_card(event: LarkRawEvent) -> dict[str, JsonValue]:
            answers.append(event)
            return {"toast": {"type": "info", "content": "ok"}}

        connection = LarkLongConnection(
            LarkConfig(app_id="cli_a", app_secret="sec", callback_answer_ms=100),
            http,
            on_event,
            on_card_action=on_card,
            connector=connector,
        )
        await connection.start()
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(control_frame("pong"))
        socket.push(data_frame(cast(JsonValue, envelope("card.action.trigger", event_id="card_1"))))
        await wait_until(lambda: len(answers) == 1)
        await wait_until(
            lambda: any(
                frame.method == int(FrameType.data)
                for frame in (decode_frame(raw) for raw in socket.sent)
            )
        )
        card_ack = next(
            frame
            for frame in (decode_frame(raw) for raw in socket.sent)
            if frame.method == int(FrameType.data)
        )
        payload = json.loads(card_ack.payload)
        assert payload["code"] == 200
        decoded = json.loads(base64.b64decode(str(payload["data"])).decode())
        assert decoded == {"toast": {"type": "info", "content": "ok"}}

        # 回调处理失败仍会应答空对象.
        async def broken_card(event: LarkRawEvent) -> dict[str, JsonValue]:
            del event
            raise RuntimeError("boom")

        connection._on_card_action = broken_card  # type: ignore[assignment]
        socket.push(data_frame(cast(JsonValue, envelope("card.action.trigger", event_id="card_2"))))
        await wait_until(
            lambda: (
                sum(
                    1
                    for frame in (decode_frame(raw) for raw in socket.sent)
                    if frame.method == int(FrameType.data)
                )
                == 2
            )
        )

        # 事件处理失败不发送 ACK, 后续帧仍继续.
        socket.push(data_frame(cast(JsonValue, envelope(event_id="fail"))))
        await asyncio.sleep(0.03)
        acks = [
            frame
            for frame in (decode_frame(raw) for raw in socket.sent)
            if frame.method == int(FrameType.data)
        ]
        assert len(acks) == 2
        assert len(events) == 1

        # callbacks 关闭时卡片回调只普通 ACK.
        await connection.stop()
        http.responses.append(gateway_response())
        connector2 = FakeConnector()
        calls: list[str] = []

        async def no_card(event: LarkRawEvent) -> dict[str, JsonValue]:
            calls.append(event.header.event_id)
            return {}

        disabled = LarkLongConnection(
            LarkConfig(app_id="cli_a", app_secret="sec", callbacks=False),
            http,
            on_event,
            on_card_action=no_card,
            connector=connector2,
        )
        await disabled.start()
        await wait_until(lambda: bool(connector2.sockets))
        socket2 = connector2.sockets[0]
        await wait_until(lambda: bool(socket2.sent))
        socket2.push(control_frame("pong"))
        socket2.push(
            data_frame(cast(JsonValue, envelope("card.action.trigger", event_id="card_3")))
        )
        await wait_until(
            lambda: any(
                frame.method == int(FrameType.data)
                for frame in (decode_frame(raw) for raw in socket2.sent)
            )
        )
        ack = next(
            frame
            for frame in (decode_frame(raw) for raw in socket2.sent)
            if frame.method == int(FrameType.data)
        )
        assert json.loads(ack.payload) == {"code": 200}
        assert calls == []
        await disabled.stop()

    asyncio.run(scenario())


def test_long_connection_reconnects_and_goes_offline_on_initial_failure() -> None:
    async def scenario() -> None:
        http = GatewayHttp([gateway_response(), gateway_response()])
        connector = FakeConnector()
        statuses: list[LarkConnectionStatus] = []

        async def on_event(event: LarkRawEvent) -> None:
            del event

        def on_status(status: LarkConnectionStatus, error: Exception | None) -> None:
            del error
            statuses.append(status)

        connection = LarkLongConnection(
            LarkConfig(
                app_id="cli_a",
                app_secret="sec",
                ws=LarkWsConfig(
                    retry_times=1,
                    retry_interval_ms=1,
                    retry_lazy_ms=1,
                    pong_timeout_ms=500,
                ),
            ),
            http,
            on_event,
            connector=connector,
            on_status=on_status,
        )
        await connection.start()
        await wait_until(lambda: len(connector.sockets) == 1)
        connector.sockets[0].push(ConnectionError("closed"))
        await wait_until(lambda: len(connector.sockets) == 2)
        assert "reconnecting" in statuses
        await connection.stop()

        failing = GatewayHttp([RuntimeError("down"), RuntimeError("down")])
        connector2 = FakeConnector()
        offline = LarkLongConnection(
            LarkConfig(
                app_id="cli_a",
                app_secret="sec",
                ws=LarkWsConfig(retry_times=1, retry_interval_ms=1, retry_lazy_ms=1),
            ),
            failing,
            on_event,
            connector=connector2,
        )
        await offline.start()
        await wait_until(
            lambda: (
                offline.status == "offline" and offline._task is not None and offline._task.done()
            )
        )
        assert offline.last_error is not None
        await offline.stop()

        connector3 = FakeConnector(fail=RuntimeError("ws down"))
        failing_ws = GatewayHttp([gateway_response()])
        offline2 = LarkLongConnection(
            LarkConfig(
                app_id="cli_a",
                app_secret="sec",
                ws=LarkWsConfig(retry_times=0, retry_interval_ms=1, retry_lazy_ms=1),
            ),
            failing_ws,
            on_event,
            connector=connector3,
        )
        await offline2.start()
        await wait_until(lambda: offline2.status == "offline")

    asyncio.run(scenario())


def test_long_connection_heartbeat_timeout_reconnects() -> None:
    async def scenario() -> None:
        http = GatewayHttp([gateway_response(ping=0.05), gateway_response(ping=0.05)])
        connector = FakeConnector()

        async def on_event(event: LarkRawEvent) -> None:
            del event

        connection = LarkLongConnection(
            LarkConfig(
                app_id="cli_a",
                app_secret="sec",
                ws=LarkWsConfig(
                    retry_times=1,
                    retry_interval_ms=1,
                    retry_lazy_ms=1,
                    pong_timeout_ms=20,
                ),
            ),
            http,
            on_event,
            connector=connector,
        )
        await connection.start()
        await wait_until(lambda: len(connector.sockets) >= 2, timeout=2.0)
        assert connection.last_error is not None
        await connection.stop()

    asyncio.run(scenario())


def test_default_websocket_connector_roundtrip() -> None:
    async def scenario() -> None:
        from websockets.asyncio.server import ServerConnection, serve

        async def handler(socket: ServerConnection) -> None:
            await socket.send(b"hello")
            await socket.recv()
            await socket.close()

        server = await serve(handler, "127.0.0.1", 0)
        try:
            sockets = server.sockets
            port = sockets[0].getsockname()[1]
            connector = DefaultWebSocketConnector()
            connection = await connector.connect(f"ws://127.0.0.1:{port}")
            assert await connection.recv() == b"hello"
            await connection.send(b"bye")
            await connection.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_websocket_proxy_prefers_http_proxy_and_respects_bypass() -> None:
    proxies = {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
        "socks": "http://127.0.0.1:7890",
    }
    assert (
        websocket_proxy(
            "wss://msg.feishu.cn/ws",
            proxies=proxies,
            bypass=lambda _host: False,
        )
        == "http://127.0.0.1:7890"
    )
    assert (
        websocket_proxy(
            "ws://127.0.0.1:1234/ws",
            proxies={"ws": "http://proxy:8080"},
            bypass=lambda _host: False,
        )
        == "http://proxy:8080"
    )
    assert (
        websocket_proxy(
            "wss://msg.feishu.cn/ws",
            proxies={"socks": "http://127.0.0.1:7890"},
            bypass=lambda _host: False,
        )
        == "http://127.0.0.1:7890"
    )
    assert (
        websocket_proxy(
            "wss://msg.feishu.cn/ws",
            proxies=proxies,
            bypass=lambda _host: True,
        )
        is None
    )
    assert (
        websocket_proxy(
            "wss://msg.feishu.cn/ws",
            proxies={},
            bypass=lambda _host: False,
        )
        is None
    )


def test_long_connection_invalid_frames_close_and_reconnect() -> None:
    async def scenario() -> None:
        http = GatewayHttp([gateway_response(), gateway_response(), gateway_response()])
        connector = FakeConnector()

        async def on_event(event: LarkRawEvent) -> None:
            del event

        connection = LarkLongConnection(
            LarkConfig(
                app_id="cli_a",
                app_secret="sec",
                ws=LarkWsConfig(retry_times=1, retry_interval_ms=1, retry_lazy_ms=1),
            ),
            http,
            on_event,
            connector=connector,
        )
        await connection.start()
        await wait_until(lambda: len(connector.sockets) == 1)
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(control_frame("pong"))
        # 文本帧直接触发断线重连.
        socket.push("text")
        await wait_until(lambda: len(connector.sockets) >= 2)
        socket2 = connector.sockets[1]
        await wait_until(lambda: bool(socket2.sent))
        socket2.push(control_frame("pong"))
        socket2.push(data_frame(cast(JsonValue, envelope("im.message.receive_v1", app_id="other"))))
        await wait_until(lambda: len(connector.sockets) >= 3)
        assert connection.last_error is not None
        await connection.stop()

    asyncio.run(scenario())
