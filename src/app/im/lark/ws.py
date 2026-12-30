"""Lark 长连接(gateway 握手、protobuf 帧、心跳、ACK 与重连)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from importlib import import_module
from typing import Literal, Protocol, cast
from urllib.parse import parse_qs, urlsplit

from ai.message import JsonValue

from .config import LarkConfig, resolve_base_url
from .errors import LarkPlatformError
from .events import (
    ADMITTED_EVENT_TYPES,
    CARD_ACTION_EVENT,
    LarkRawEvent,
    parse_event_envelope,
)
from .http import HttpRequest, LarkHttp, parse_json_body
from .proto import FragmentCache, Frame, FrameType, decode_frame, encode_frame
from .proxy import resolve_proxy

DEFAULT_PING_INTERVAL_MS = 90_000
EVENT_ACK: dict[str, JsonValue] = {"code": 200}

type LarkConnectionStatus = Literal["offline", "connecting", "online", "reconnecting"]
type EventHandler = Callable[[LarkRawEvent], Awaitable[None]]
type CardActionHandler = Callable[[LarkRawEvent], Awaitable[dict[str, JsonValue]]]
type StatusHandler = Callable[[LarkConnectionStatus, Exception | None], None]
type Sleep = Callable[[float], Awaitable[None]]


class WebSocketLike(Protocol):
    async def send(self, data: bytes) -> None: ...

    async def recv(self) -> bytes | str: ...

    async def close(self) -> None: ...


class WebSocketConnector(Protocol):
    async def connect(self, url: str) -> WebSocketLike: ...


def websocket_proxy(
    url: str,
    *,
    proxies: Mapping[str, str] | None = None,
    bypass: Callable[[str], bool] | None = None,
    setting: str = "",
) -> str | None:
    """选择代理; 没显式给 proxies/bypass 时按 lark.proxy 设置解析."""
    if proxies is None and bypass is None:
        return resolve_proxy(url, setting)
    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        return None
    port = parts.port or (443 if parts.scheme in ("wss", "https") else 80)
    check = bypass or urllib.request.proxy_bypass
    try:
        if check(f"{host}:{port}"):
            return None
    except Exception:
        pass
    values: Mapping[str, str] = proxies if proxies is not None else {}
    schemes = (
        ("wss", "https", "http", "socks")
        if parts.scheme in ("wss", "https")
        else ("ws", "http", "https", "socks")
    )
    for scheme in schemes:
        value = values.get(scheme)
        if value:
            return value
    return None


class DefaultWebSocketConnector:
    def __init__(self, max_size: int = 1024 * 1024, *, proxy_setting: str = "") -> None:
        self._max_size = max_size
        self._proxy_setting = proxy_setting

    async def connect(self, url: str) -> WebSocketLike:
        module_name = "websockets.asyncio.client"
        try:
            module = import_module(module_name)
        except ModuleNotFoundError:
            try:
                module = import_module("websockets")
            except ModuleNotFoundError as error:
                raise LarkPlatformError(
                    "fatal",
                    "websockets is required for the Lark long connection; install websockets>=15",
                    code="missing-dependency",
                    published="no",
                ) from error
        candidate = getattr(module, "connect", None)
        if not callable(candidate):
            raise LarkPlatformError(
                "fatal",
                "the installed websockets module provides no connect()",
                code="missing-dependency",
                published="no",
            )
        factory = cast(Callable[..., Awaitable[object]], candidate)
        proxy = websocket_proxy(url, setting=self._proxy_setting)
        try:
            connection = await factory(url, max_size=self._max_size, proxy=proxy)
        except TypeError as error:
            if "proxy" not in str(error):
                raise
            connection = await factory(url, max_size=self._max_size)
        except ImportError as error:
            raise LarkPlatformError(
                "fatal",
                "websocket SOCKS proxy requires python-socks; use an HTTP proxy or install it",
                code="missing-dependency",
                published="no",
            ) from error
        return cast(WebSocketLike, connection)


@dataclass(frozen=True, slots=True)
class GatewayInfo:
    url: str
    service_id: int
    ping_interval_ms: int


def _now_ms() -> int:
    return int(time.time() * 1000)


def is_admitted_event(event_type: str, callbacks: bool) -> bool:
    if event_type in ADMITTED_EVENT_TYPES:
        return True
    return callbacks and event_type == CARD_ACTION_EVENT


async def fetch_ws_gateway(http: LarkHttp, config: LarkConfig) -> GatewayInfo:
    base = resolve_base_url(config)
    parts = urlsplit(base)
    endpoint = f"{parts.scheme}://{parts.netloc}/callback/ws/endpoint"
    payload: dict[str, JsonValue] = {
        "AppID": config.app_id,
        "AppSecret": config.app_secret,
    }
    request = HttpRequest(
        method="POST",
        url=endpoint,
        headers={"Content-Type": "application/json; charset=utf-8"},
        body=json.dumps(payload).encode(),
    )
    try:
        response = await http.send(request)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise LarkPlatformError(
            "retryable",
            f"Lark gateway request failed: {error}",
            published="unknown",
        ) from error
    body = parse_json_body(response.text())
    if not isinstance(body, dict):
        raise LarkPlatformError("retryable", "Lark gateway request failed", published="unknown")
    data = body.get("data")
    client_config = data.get("ClientConfig") if isinstance(data, dict) else None
    code = body.get("code")
    if (
        response.status >= 400
        or code != 0
        or not isinstance(data, dict)
        or not isinstance(client_config, dict)
    ):
        raise LarkPlatformError(
            "retryable",
            "Lark gateway request failed",
            code=code if isinstance(code, int) else response.status,
            published="no" if response.status < 500 else "unknown",
        )
    url_raw = data.get("URL")
    ping_raw = client_config.get("PingInterval")
    if not isinstance(url_raw, str) or not url_raw:
        raise LarkPlatformError("retryable", "Invalid Lark gateway configuration", published="no")
    try:
        service_raw = parse_qs(urlsplit(url_raw).query).get("service_id", [""])[0]
        service_id = int(service_raw)
    except ValueError as error:
        raise LarkPlatformError(
            "retryable",
            "Invalid Lark gateway configuration",
            published="no",
        ) from error
    if not isinstance(ping_raw, int | float) or isinstance(ping_raw, bool) or ping_raw <= 0:
        raise LarkPlatformError("retryable", "Invalid Lark gateway configuration", published="no")
    return GatewayInfo(
        url=url_raw,
        service_id=service_id,
        ping_interval_ms=max(1, int(float(ping_raw) * 1000)),
    )


class LarkLongConnection:
    def __init__(
        self,
        config: LarkConfig,
        http: LarkHttp,
        on_event: EventHandler,
        *,
        on_card_action: CardActionHandler | None = None,
        connector: WebSocketConnector | None = None,
        clock: Callable[[], int] = _now_ms,
        sleep: Sleep = asyncio.sleep,
        on_status: StatusHandler | None = None,
    ) -> None:
        self._config = config
        self._http = http
        self._on_event = on_event
        self._on_card_action = on_card_action
        self._connector = connector or DefaultWebSocketConnector(
            config.ws.max_frame_bytes,
            proxy_setting=config.proxy,
        )
        self._sleep = sleep
        self._on_status = on_status
        self._fragments = FragmentCache(
            max_parts=config.ws.max_frame_parts,
            max_bytes=config.ws.max_frame_bytes,
            max_pending=config.ws.max_pending_frames,
            timeout_ms=config.ws.frame_timeout_ms,
            clock=clock,
        )
        self.status: LarkConnectionStatus = "offline"
        self.last_error: Exception | None = None
        self._task: asyncio.Task[None] | None = None
        self._ws: WebSocketLike | None = None
        self._stopping = False
        self._service_id = 0
        self._ping_interval_ms = DEFAULT_PING_INTERVAL_MS

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run_forever(), name="tao-lark-ws")

    async def stop(self) -> None:
        self._stopping = True
        task = self._task
        self._task = None
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                logging.getLogger(__name__).debug("closing Lark websocket failed", exc_info=True)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._set_status("offline", None)

    def _set_status(
        self,
        status: LarkConnectionStatus,
        error: Exception | None,
    ) -> None:
        self.status = status
        if error is not None:
            self.last_error = error
        if self._on_status is not None:
            self._on_status(status, error)

    async def _run_forever(self) -> None:
        established = False
        retry_count = 0
        while not self._stopping:
            self._set_status("connecting" if not established else "reconnecting", None)
            ws: WebSocketLike | None = None
            try:
                gateway = await fetch_ws_gateway(self._http, self._config)
                ws = await self._connector.connect(gateway.url)
                self._ws = ws
                self._service_id = gateway.service_id
                self._ping_interval_ms = gateway.ping_interval_ms
                self._set_status("online", None)
                established = True
                retry_count = 0
                await self._serve(ws)
                if self._stopping:
                    break
                raise ConnectionError("Lark websocket closed")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if self._stopping:
                    break
                self.last_error = error
                if not established and retry_count >= self._config.ws.retry_times:
                    self._set_status("offline", error)
                    return
                delay = (
                    self._config.ws.retry_lazy_ms
                    if retry_count >= self._config.ws.retry_times
                    else self._config.ws.retry_interval_ms
                )
                retry_count += 1
                self._set_status("reconnecting", error)
                await self._sleep(delay / 1000)
            finally:
                if ws is not None:
                    if self._ws is ws:
                        self._ws = None
                    try:
                        await ws.close()
                    except Exception:
                        logging.getLogger(__name__).debug(
                            "closing Lark websocket failed",
                            exc_info=True,
                        )
        self._set_status("offline", None)

    async def _serve(self, ws: WebSocketLike) -> None:
        self._fragments.clear()
        pong = asyncio.Event()
        heartbeat_error: list[Exception] = []

        async def on_pong() -> None:
            pong.set()

        async def heartbeat() -> None:
            try:
                while not self._stopping:
                    sent_at = asyncio.get_running_loop().time()
                    await self._send_control(ws, "ping")
                    timeout = (
                        min(
                            self._ping_interval_ms,
                            self._config.ws.pong_timeout_ms,
                        )
                        / 1000
                    )
                    try:
                        await asyncio.wait_for(pong.wait(), timeout)
                    except TimeoutError as error:
                        raise ConnectionError("Lark heartbeat timed out") from error
                    pong.clear()
                    elapsed = asyncio.get_running_loop().time() - sent_at
                    remaining = self._ping_interval_ms / 1000 - elapsed
                    if remaining > 0:
                        await self._sleep(remaining)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                heartbeat_error.append(error)
                with contextlib.suppress(Exception):
                    await ws.close()

        heartbeat_task = asyncio.create_task(heartbeat(), name="tao-lark-heartbeat")
        receive_error: Exception | None = None
        try:
            while not self._stopping:
                data = await ws.recv()
                if isinstance(data, str):
                    raise ValueError("Invalid Lark binary frame")
                await self._handle_frame(ws, data, pong, on_pong)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            receive_error = error
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if heartbeat_error:
            raise heartbeat_error[0]
        if receive_error is not None and not self._stopping:
            raise receive_error

    async def _handle_frame(
        self,
        ws: WebSocketLike,
        data: bytes,
        pong: asyncio.Event,
        on_pong: Callable[[], Awaitable[None]],
    ) -> None:
        if len(data) > self._config.ws.max_frame_bytes:
            raise ValueError("Lark frame exceeds byte limit")
        frame = decode_frame(data)
        headers = frame.header_dict()
        if frame.method != int(FrameType.data):
            kind = headers.get("type")
            if kind == "pong":
                if frame.payload:
                    self._update_ping_interval(frame.payload)
                await on_pong()
                pong.set()
            elif kind == "ping":
                await self._send_control(ws, "pong")
            return
        if headers.get("type") != "event":
            return
        message_id = headers.get("message_id")
        if not message_id:
            raise ValueError("Invalid Lark frame message ID")
        try:
            total = int(headers.get("sum", ""))
            seq = int(headers.get("seq", ""))
        except ValueError as error:
            raise ValueError("Invalid Lark frame fragment") from error
        payload = self._fragments.retrieve(message_id, total, seq, frame.payload)
        if payload is None:
            return
        try:
            raw_json = cast(JsonValue, json.loads(payload.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Invalid Lark frame payload") from error
        event = parse_event_envelope(raw_json)
        if event.header.app_id != self._config.app_id:
            raise ValueError("Lark event belongs to another application")
        event_type = event.header.event_type
        if event_type == CARD_ACTION_EVENT:
            if not self._config.callbacks:
                await self._ack(ws, frame, EVENT_ACK)
                return
            answer: dict[str, JsonValue] = {}
            if self._on_card_action is not None:
                try:
                    answer = await asyncio.wait_for(
                        self._on_card_action(event),
                        self._config.callback_answer_ms / 1000,
                    )
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Lark card action handler failed",
                        exc_info=True,
                    )
                    answer = {}
            encoded = base64.b64encode(
                json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode()
            ).decode()
            body: dict[str, JsonValue] = {"code": 200, "data": encoded}
            await self._ack(ws, frame, body)
            return
        if event_type in ADMITTED_EVENT_TYPES:
            try:
                await self._on_event(event)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Lark event %s was not acknowledged",
                    event.header.event_id,
                )
                return
        await self._ack(ws, frame, EVENT_ACK)

    def _update_ping_interval(self, payload: bytes) -> None:
        try:
            raw = cast(JsonValue, json.loads(payload.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        value = raw.get("PingInterval")
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            self._ping_interval_ms = max(1, int(float(value) * 1000))

    async def _send_control(self, ws: WebSocketLike, kind: str) -> None:
        frame = Frame(
            method=int(FrameType.control),
            service=self._service_id,
            headers=(("type", kind),),
        )
        await ws.send(encode_frame(frame))

    async def _ack(
        self,
        ws: WebSocketLike,
        frame: Frame,
        body: dict[str, JsonValue],
    ) -> None:
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        ack = replace(
            frame,
            headers=(*frame.headers, ("biz_rt", "0")),
            payload=payload,
        )
        await ws.send(encode_frame(ack))


__all__ = (
    "DEFAULT_PING_INTERVAL_MS",
    "DefaultWebSocketConnector",
    "GatewayInfo",
    "LarkConnectionStatus",
    "LarkLongConnection",
    "WebSocketConnector",
    "WebSocketLike",
    "fetch_ws_gateway",
    "is_admitted_event",
)
