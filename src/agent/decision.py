"""单轮无工具判定的公共管道。

自动审批、语义摘要与扩展补全共用一次请求。这里只统一机械标准:
不带工具, 默认 30 秒超时, 尊重中止, 只接受一次正常收尾的答复。
问什么、允许哪些答案、失败落到哪里, 仍留在各个调用方。
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Literal

from ai.message import SystemMessage, Usage, UserMessage
from ai.stream import StreamDone, StreamFn, StreamRequest
from ai.tool import AbortHandle

DECISION_TIMEOUT = 30.0

type DecisionStatus = Literal["ok", "aborted", "invalid"]


@dataclass(frozen=True, slots=True)
class Completion:
    """一次单轮判定的结局。只有 ok 时 text 才是模型的完整答复。"""

    status: DecisionStatus
    text: str = ""
    usage: Usage | None = None


def consume_completion(stream: StreamFn, request: StreamRequest) -> Completion:
    result: Completion | None = None
    for chunk in stream(request):
        if request.cancelled():
            return Completion("aborted")
        if isinstance(chunk, StreamDone):
            if result is not None or chunk.stop_reason != "stop" or chunk.tool_calls:
                return Completion("invalid")
            result = Completion("ok", chunk.content, chunk.usage)
    return result if result is not None else Completion("invalid")


async def complete_once(
    *,
    stream: StreamFn,
    policy: str,
    payload: str,
    signal: AbortHandle | None = None,
    timeout: float | None = None,
    max_tokens: int | None = None,
) -> Completion:
    """发一次不带工具的单轮请求, 返回结局。

    timeout 不给时用 DECISION_TIMEOUT。流里的异常照常抛出, 超时抛 TimeoutError,
    都交给调用方决定兜底。
    """
    limit = DECISION_TIMEOUT if timeout is None else timeout
    if signal is not None and signal.aborted:
        return Completion("aborted")
    now = time.time_ns() // 1_000_000
    stopped = threading.Event()
    request = StreamRequest(
        messages=[
            SystemMessage(content=policy, timestamp=now),
            UserMessage(content=payload, timestamp=now),
        ],
        tools=[],
        max_tokens=max_tokens,
        cancelled=lambda: stopped.is_set() or (signal is not None and signal.aborted),
    )

    # ThreadedStream 仍是同步迭代器。整次请求放到工作线程, 不阻塞取消和超时。
    task = asyncio.create_task(asyncio.to_thread(consume_completion, stream, request))
    try:
        async with asyncio.timeout(limit):
            while not task.done() and not (signal is not None and signal.aborted):
                await asyncio.wait({task}, timeout=0.1)
            if signal is not None and signal.aborted:
                return Completion("aborted")
            return task.result()
    finally:
        stopped.set()
        task.cancel()
