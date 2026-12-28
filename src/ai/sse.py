"""SSE 传输层: 中性线事件, 翻译器与帧格式协议, 线程安全的事件缓冲.

循环事件先经翻译器 (EventTranslator) 翻成中性线事件, 再由帧格式 (SseFormatter)
编成字节. 两者都是协议, 不绑定具体前端协议; 具体线协议的名字, 翻译器与注册表在
app/web/formats.py. 本模块只依赖 ai.event, ai.message 与标准库.

id 由 EventBuffer 分配, 翻译器不决定顺序: 缓冲按发布顺序编号, 因此重放与
Last-Event-ID 续传都落在同一条序列上.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from dataclasses import dataclass, replace
from io import StringIO
from itertools import islice
from typing import Protocol

from ai.event import AgentEvent
from ai.message import JsonValue

# 缓冲只留最近这么多条. 更早的 id 重放不到, 前端按最新状态继续.
DEFAULT_BUFFER_SIZE = 1000


@dataclass(frozen=True, slots=True, kw_only=True)
class WireEvent:
    """中性线事件. type 是前端协议里的事件名, data 是可 JSON 序列化的负载.

    id 由事件缓冲在发布时分配; 翻译器给出的 id 为 None.
    """

    type: str
    data: dict[str, JsonValue]
    id: int | None = None
    thread_id: str = ""
    run_id: str = ""
    message_id: str = ""


class EventTranslator(Protocol):
    """循环事件到线事件. 一个循环事件对应一条线事件.

    翻译器只做形状映射, 不持有连接状态, 也不决定 id 顺序.
    """

    format_name: str

    def translate(self, event: AgentEvent) -> WireEvent: ...


class SseFormatter(Protocol):
    """线事件到 SSE 帧字节. 帧里带 id 与 event 名, 前端据此断点续传."""

    format_name: str

    def frame(self, event_id: int, event_name: str, data: dict[str, JsonValue]) -> bytes: ...


class SseJsonFormatter:
    """标准 SSE 帧: id / event / data 三行, 空行收尾."""

    format_name = "text/event-stream"

    def frame(self, event_id: int, event_name: str, data: dict[str, JsonValue]) -> bytes:
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return f"id: {event_id}\nevent: {event_name}\ndata: {payload}\n\n".encode()


class EventRelay(Protocol):
    def publish(self, event: WireEvent) -> WireEvent: ...
    def events_since(self, event_id: int) -> list[WireEvent]: ...
    def wait_for_events(self, event_id: int, timeout: float) -> bool: ...
    def draft(self) -> dict[str, str]: ...
    def close(self) -> None: ...
    @property
    def closed(self) -> bool: ...
    @property
    def latest_id(self) -> int: ...


def draft_change(event: WireEvent) -> dict[str, str] | None:
    if event.type in {
        "agent_start",
        "message_start",
        "message_reset",
        "message_end",
        "agent_end",
        "session_changed",
        "run_error",
    }:
        return {}
    if event.type == "message_update":
        return {
            "text": str(event.data.get("delta") or ""),
            "thinking": str(event.data.get("thinking") or ""),
        }
    return None


class EventBuffer:
    """线程安全的事件缓冲. 事件循环线程发布, 多个 HTTP 线程按 id 增量读.

    发布时分配连续 id; 重放是取 id 大于 since 的缓冲条目. 等待用条件变量,
    SSE 连接没有新事件时阻塞在 wait_for_events 上, 不轮询.
    """

    def __init__(self, size: int = DEFAULT_BUFFER_SIZE) -> None:
        self._events: deque[WireEvent] = deque(maxlen=size)
        self._condition = threading.Condition()
        self._draft: dict[str, StringIO] = {}
        self._next_id = 1
        self._closed = False

    def publish(self, event: WireEvent) -> WireEvent:
        """给事件编号并放进缓冲. 已关闭时报错: 关闭后不应再有发布者."""
        with self._condition:
            if self._closed:
                raise RuntimeError("事件缓冲已关闭")
            assigned = replace(event, id=self._next_id)
            self._next_id += 1
            change = draft_change(event)
            if change is not None:
                if not change:
                    self._draft.clear()
                else:
                    for key, value in change.items():
                        if key not in self._draft:
                            self._draft[key] = StringIO()
                        self._draft[key].write(value)
            self._events.append(assigned)
            self._condition.notify_all()
        return assigned

    def draft(self) -> dict[str, str]:
        with self._condition:
            return {key: text.getvalue() for key, text in self._draft.items()}

    def events_since(self, event_id: int) -> list[WireEvent]:
        """id 大于 event_id 的缓冲事件, 按发布顺序."""
        with self._condition:
            count = self._next_id - 1 - event_id
            if count <= 0:
                return []
            if count >= len(self._events):
                return list(self._events)
            # id 连续, 从尾部取增量, 不遍历游标之前的事件。
            pending = list(islice(reversed(self._events), count))
            pending.reverse()
            return pending

    @property
    def latest_id(self) -> int:
        """最新一条事件的 id; 还没有事件时为 0."""
        with self._condition:
            return self._next_id - 1

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def wait_for_events(self, event_id: int, timeout: float) -> bool:
        """等新事件或关闭. 返回 True 表示有新事件或已关闭, False 表示等到超时."""
        with self._condition:
            return self._condition.wait_for(
                lambda: self._closed or self._next_id - 1 > event_id, timeout
            )

    def close(self) -> None:
        """关闭缓冲并叫醒所有等待者. 可重复调用."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()


__all__ = (
    "DEFAULT_BUFFER_SIZE",
    "EventBuffer",
    "EventRelay",
    "EventTranslator",
    "SseFormatter",
    "SseJsonFormatter",
    "WireEvent",
    "draft_change",
)
