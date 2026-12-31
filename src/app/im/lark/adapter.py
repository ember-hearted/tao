"""LarkAdapter(连接 host intake、长连接、事件解码与基础发送)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ai.message import JsonValue

from ..intake import ImInboundEvent
from ..model import ChatRef
from .card import render_card
from .client import LarkApi
from .config import LarkConfig, resolve_base_url
from .decode import LarkCardAction, decode_menu_event, decode_message_event, parse_card_action
from .errors import LarkPlatformError, classify
from .events import BOT_MENU_EVENT, LarkRawEvent, decode_timestamp
from .http import LarkHttp, UrllibLarkHttp
from .post import render_post
from .token import AccessToken, http_token_poster
from .ws import LarkLongConnection, WebSocketConnector

if TYPE_CHECKING:
    from .stream import LarkActivityStream, LarkMessageStream

type InboundHandler = Callable[[ImInboundEvent], Awaitable[None]]
type CardActionHandler = Callable[[LarkCardAction], Awaitable[dict[str, JsonValue]]]
type Sleep = Callable[[float], Awaitable[None]]
type LarkRenderMode = Literal["card", "post"]


@dataclass(frozen=True, slots=True)
class LarkSentMessage:
    id: str
    chat_id: str
    time: int
    raw: dict[str, JsonValue]


def _now_ms() -> int:
    return int(time.time() * 1000)


def receive_id_type_of(chat_id: str) -> str:
    if chat_id.startswith("ou_"):
        return "open_id"
    if chat_id.startswith("on_"):
        return "union_id"
    return "chat_id"


class LarkAdapter:
    def __init__(
        self,
        config: LarkConfig,
        on_inbound: InboundHandler,
        *,
        on_card_action: CardActionHandler | None = None,
        direct_chat: Callable[[str], ChatRef | None] | None = None,
        http: LarkHttp | None = None,
        connector: WebSocketConnector | None = None,
        clock: Callable[[], int] = _now_ms,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.config = config
        self._on_inbound = on_inbound
        self._direct_chat = direct_chat
        self._on_card_action = on_card_action
        self._clock = clock
        self._http: LarkHttp = http or UrllibLarkHttp(config.proxy)
        base_url = resolve_base_url(config)
        self.tokens = AccessToken(
            app_id=config.app_id,
            app_secret=config.app_secret,
            base_url=base_url,
            post=http_token_poster(self._http),
            now=clock,
        )
        self.api = LarkApi(
            http=self._http,
            base_url=base_url,
            token=self.tokens.get,
        )
        self.connection = LarkLongConnection(
            config,
            self._http,
            on_event=self._handle_event,
            on_card_action=self._handle_card_action,
            connector=connector,
            clock=clock,
            sleep=sleep,
        )
        self.self_id: str | None = None
        self.bot_name: str | None = None
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        await self.tokens.get()
        info = await self.api.get_bot_info()
        self_id = info.get("open_id")
        if not isinstance(self_id, str) or not self_id:
            raise LarkPlatformError(
                "fatal",
                "Lark bot info carried no open_id",
                published="no",
            )
        self.self_id = self_id
        name = info.get("app_name")
        self.bot_name = name if isinstance(name, str) else None
        self._started = True
        await self.connection.start()

    async def stop(self) -> None:
        self._started = False
        await self.connection.stop()

    def invalidate_token(self) -> None:
        self.tokens.invalidate()

    @staticmethod
    def classify(error: BaseException) -> LarkPlatformError:
        return classify(error)

    async def _handle_event(self, raw: LarkRawEvent) -> None:
        if self.self_id is None:
            raise RuntimeError("LarkAdapter is not initialized")
        if raw.header.event_type == BOT_MENU_EVENT:
            if self._direct_chat is None:
                return
            event = decode_menu_event(
                raw,
                bot_id=self.config.bot_id,
                self_id=self.self_id,
                now=self._clock(),
                direct_chat=self._direct_chat,
            )
        else:
            event = decode_message_event(
                raw,
                bot_id=self.config.bot_id,
                self_id=self.self_id,
                now=self._clock(),
            )
        if event is not None:
            await self._on_inbound(event)

    async def _handle_card_action(self, raw: LarkRawEvent) -> dict[str, JsonValue]:
        action = parse_card_action(raw)
        if self._on_card_action is None:
            return {}
        return await self._on_card_action(action)

    async def _send_payload(
        self,
        chat_id: str,
        reply_to: str | None,
        msg_type: str,
        content: dict[str, JsonValue],
        uuid: str | None,
    ) -> LarkSentMessage:
        body: dict[str, JsonValue] = {
            "msg_type": msg_type,
            "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
        }
        if uuid is not None:
            body["uuid"] = uuid
        if reply_to is not None:
            answer = await self.api.reply_message(reply_to, body)
        else:
            body["receive_id"] = chat_id
            answer = await self.api.create_message(receive_id_type_of(chat_id), body)
        message_id = answer.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            raise LarkPlatformError(
                "invalid",
                "Lark send answer carried no message id",
                published="unknown",
            )
        actual_chat = answer.get("chat_id")
        resolved_chat = actual_chat if isinstance(actual_chat, str) and actual_chat else chat_id
        return LarkSentMessage(
            id=message_id,
            chat_id=resolved_chat,
            time=decode_timestamp(answer.get("create_time"), self._clock()),
            raw=answer,
        )

    async def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        uuid: str | None = None,
    ) -> LarkSentMessage:
        return await self._send_payload(
            chat_id,
            reply_to,
            "text",
            {"text": text},
            uuid,
        )

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, JsonValue],
        *,
        reply_to: str | None = None,
        uuid: str | None = None,
    ) -> LarkSentMessage:
        return await self._send_payload(
            chat_id,
            reply_to,
            "interactive",
            card,
            uuid,
        )

    async def send_post(
        self,
        chat_id: str,
        markdown: str,
        *,
        reply_to: str | None = None,
        uuid: str | None = None,
        title: str | None = None,
    ) -> LarkSentMessage:
        return await self._send_payload(
            chat_id,
            reply_to,
            "post",
            render_post(markdown, title=title),
            uuid,
        )

    async def send_markdown(
        self,
        chat_id: str,
        markdown: str,
        *,
        reply_to: str | None = None,
        uuid: str | None = None,
        title: str | None = None,
        mode: LarkRenderMode = "card",
    ) -> LarkSentMessage:
        if mode == "post":
            return await self.send_post(
                chat_id,
                markdown,
                reply_to=reply_to,
                uuid=uuid,
                title=title,
            )
        return await self.send_card(
            chat_id,
            render_card(markdown, title=title),
            reply_to=reply_to,
            uuid=uuid,
        )

    def stream_markdown(
        self,
        chat_id: str,
        *,
        reply_to: str | None = None,
        title: str | None = None,
        streaming: bool | None = None,
        interval_ms: int | None = None,
    ) -> LarkMessageStream:
        from .stream import CARD_STREAM_INTERVAL_MS, LarkMessageStream

        return LarkMessageStream(
            self,
            chat_id,
            reply_to=reply_to,
            title=title,
            streaming=streaming,
            interval_ms=(CARD_STREAM_INTERVAL_MS if interval_ms is None else interval_ms),
        )

    def stream_activity(
        self,
        chat_id: str,
        *,
        reply_to: str | None = None,
        title: str | None = None,
        streaming: bool | None = None,
        interval_ms: int | None = None,
    ) -> LarkActivityStream:
        from .stream import CARD_STREAM_INTERVAL_MS, LarkActivityStream

        return LarkActivityStream(
            self,
            chat_id,
            reply_to=reply_to,
            title=title,
            streaming=streaming,
            interval_ms=(CARD_STREAM_INTERVAL_MS if interval_ms is None else interval_ms),
        )

    async def update_text(self, message_id: str, text: str) -> None:
        await self.api.update_message(
            message_id,
            {
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        )

    async def patch_card(self, message_id: str, card: dict[str, JsonValue]) -> None:
        await self.api.patch_message(
            message_id,
            json.dumps(card, ensure_ascii=False, separators=(",", ":")),
        )

    async def delete_message(self, message_id: str) -> None:
        await self.api.delete_message(message_id)


__all__ = (
    "CardActionHandler",
    "InboundHandler",
    "LarkAdapter",
    "LarkRenderMode",
    "LarkSentMessage",
    "receive_id_type_of",
)
