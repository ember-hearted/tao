"""Lark 流式卡片, 200ms 限速、合并更新、PATCH 与编辑窗口失效后重发."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import ClassVar

from ai.message import JsonValue

from ..model import ImActivity, ImToolSegment
from .adapter import LarkAdapter, LarkSentMessage
from .card import render_activity_card, render_card

CARD_STREAM_INTERVAL_MS = 200


class LarkCardStream[T]:
    _stream_name: ClassVar[str] = "message"

    def __init__(
        self,
        adapter: LarkAdapter,
        chat_id: str,
        *,
        reply_to: str | None = None,
        title: str | None = None,
        streaming: bool | None = None,
        interval_ms: int = CARD_STREAM_INTERVAL_MS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._adapter = adapter
        self._chat_id = chat_id
        self._reply_to = reply_to
        self._title = title
        self._streaming = adapter.config.card_streaming if streaming is None else streaming
        self._interval = max(0, interval_ms) / 1000
        self._clock = clock
        self._sleep = sleep
        self._latest: T | None = None
        self._pending = False
        self._message: LarkSentMessage | None = None
        self._last_sent_card: dict[str, JsonValue] | None = None
        self._last_sent_at: float | None = None
        self._closed = False
        self._close_markdown: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._error: BaseException | None = None
        self._final: LarkSentMessage | None = None

    @property
    def message_id(self) -> str | None:
        return None if self._message is None else self._message.id

    @property
    def _closed_error(self) -> str:
        return f"Lark {self._stream_name} stream is already closed"

    def _render(self, payload: T | None, final: str | None) -> dict[str, JsonValue]:
        raise NotImplementedError

    def _prepare_close(self, final: str | None) -> None:
        del final

    def _record(self, payload: T) -> None:
        if self._closed:
            raise RuntimeError(self._closed_error)
        self._latest = payload
        self._pending = True
        self._ensure_task()
        self._wake.set()

    async def close(self, final: str | None = None) -> LarkSentMessage:
        if self._closed:
            if final is not None:
                raise RuntimeError(self._closed_error)
            await self._wait_task()
            if self._error is not None:
                raise self._error
            if self._final is None:
                raise RuntimeError(f"Lark {self._stream_name} stream has no final message")
            return self._final
        self._closed = True
        self._close_markdown = final
        self._prepare_close(final)
        self._ensure_task()
        self._wake.set()
        await self._wait_task()
        if self._error is not None:
            raise self._error
        if self._final is None:
            raise RuntimeError(f"Lark {self._stream_name} stream has no final message")
        return self._final

    async def _wait_task(self) -> None:
        task = self._task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def _ensure_task(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="tao-lark-stream")

    async def _run(self) -> None:
        try:
            while True:
                if not self._pending and not self._closed:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                if not self._streaming and not self._closed:
                    self._pending = False
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                if self._pending:
                    self._pending = False
                    await self._throttle()
                    self._pending = False
                    await self._publish(self._latest, self._close_markdown)
                if self._closed:
                    await self._publish(self._latest, self._close_markdown, throttle=True)
                    if self._message is None:
                        raise RuntimeError(
                            f"Lark {self._stream_name} stream ended without a message"
                        )
                    self._final = self._message
                    break
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            self._error = error

    async def _publish(
        self, payload: T | None, final: str | None, *, throttle: bool = False
    ) -> None:
        card = self._render(payload, final)
        if self._message is not None and self._last_sent_card == card:
            return
        if throttle:
            await self._throttle()
        await self._send_or_patch(card)
        self._last_sent_card = card
        self._last_sent_at = self._clock()

    async def _throttle(self) -> None:
        if self._interval <= 0 or self._last_sent_at is None:
            return
        remaining = self._interval - (self._clock() - self._last_sent_at)
        if remaining > 0:
            await self._sleep(remaining)

    async def _send_or_patch(self, card: dict[str, JsonValue]) -> None:
        if self._message is None:
            self._message = await self._adapter.send_card(
                self._chat_id,
                card,
                reply_to=self._reply_to,
            )
            return
        try:
            await self._adapter.patch_card(self._message.id, card)
        except Exception as error:
            classified = self._adapter.classify(error)
            if classified.kind != "limit":
                raise
            old_id = self._message.id
            with contextlib.suppress(Exception):
                await self._adapter.delete_message(old_id)
            self._message = await self._adapter.send_card(
                self._chat_id,
                card,
                reply_to=self._reply_to,
            )


class LarkMessageStream(LarkCardStream[str]):
    _stream_name: ClassVar[str] = "message"

    def update(self, markdown: str) -> None:
        self._record(markdown)

    def _prepare_close(self, final: str | None) -> None:
        if final is not None:
            self._latest = final
            self._pending = True

    def _render(self, payload: str | None, final: str | None) -> dict[str, JsonValue]:
        del final
        return render_card("" if payload is None else payload, title=self._title)


class LarkActivityStream(LarkCardStream[ImActivity]):
    _stream_name: ClassVar[str] = "activity"
    _start: int = 0

    def update(self, activity: ImActivity) -> None:
        self._record(activity)

    def _render(self, payload: ImActivity | None, final: str | None) -> dict[str, JsonValue]:
        if payload is None:
            return render_card(final or "(无文本回复)", title=self._title)
        if self._start:
            payload = replace(payload, segments=payload.segments[self._start :])
        return render_activity_card(payload, title=self._title, fallback=final)

    async def _publish(
        self, payload: ImActivity | None, final: str | None, *, throttle: bool = False
    ) -> None:
        # 回答后从新消息继续, 避免后续输出只出现在问答卡上方的旧消息里。
        if self._streaming and payload is not None:
            for i in range(len(payload.segments) - 1, self._start - 1, -1):
                segment = payload.segments[i]
                if not isinstance(segment, ImToolSegment) or segment.name != "ask_user":
                    continue
                if segment.status != "done":
                    continue
                if self._message is not None:
                    before = replace(
                        payload, status="done", segments=payload.segments[: i + 1], error=None
                    )
                    try:
                        async with asyncio.timeout(2):
                            await self._adapter.patch_card(
                                self._message.id, self._render(before, None)
                            )
                    except Exception:
                        logging.getLogger(__name__).warning("问答前的过程卡更新失败", exc_info=True)
                    self._message = None
                self._start = i + 1
                break
        await super()._publish(payload, None if self._start else final, throttle=throttle)


__all__ = (
    "CARD_STREAM_INTERVAL_MS",
    "LarkActivityStream",
    "LarkCardStream",
    "LarkMessageStream",
)
