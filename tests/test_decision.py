"""单轮无工具判定的公共管道行为。

机械标准: 不带工具, 一次正常收尾, 尊重中止, 超时可被取消, 异常交回调用方。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator

import pytest

from agent.agent import ManualAbort
from agent.decision import Completion, complete_once
from agent.loop import ThreadedStream
from ai.message import StopReason, SystemMessage, ToolCall, Usage, UserMessage
from ai.stream import StreamChunk, StreamDone, StreamFn, StreamRequest, TextDelta


def done(text: str = '{"answer":"yes"}', reason: StopReason = "stop") -> StreamDone:
    return StreamDone(content=text, tool_calls=[], stop_reason=reason, usage=Usage())


def run(
    stream: StreamFn, *, signal: ManualAbort | None = None, timeout: float = 30.0
) -> Completion:
    return asyncio.run(
        complete_once(
            stream=stream,
            policy="policy text",
            payload='{"question":1}',
            signal=signal,
            timeout=timeout,
        )
    )


def test_request_carries_policy_and_payload_without_tools() -> None:
    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        assert request.tools == []
        system, user = request.messages
        assert isinstance(system, SystemMessage) and system.content == "policy text"
        assert isinstance(user, UserMessage) and user.content == '{"question":1}'
        yield TextDelta(text='{"answer":')
        yield done()

    assert run(stream) == Completion("ok", '{"answer":"yes"}', Usage())


@pytest.mark.parametrize("reason", ["length", "error", "aborted", "toolUse", "pending", "deferred"])
def test_requires_normal_stop(reason: StopReason) -> None:
    assert run(lambda request: iter([done(reason=reason)])).status == "invalid"


def test_requires_single_complete_tool_free_response() -> None:
    call = done()
    call.tool_calls.append(ToolCall(id="1", name="write", arguments={}))
    assert run(lambda request: iter([call])).status == "invalid"
    assert run(lambda request: iter([TextDelta(text="yes")])).status == "invalid"
    assert run(lambda request: iter([done(), done()])).status == "invalid"


def test_abort_before_request_sends_nothing() -> None:
    def unexpected(request: StreamRequest) -> Iterator[StreamChunk]:
        pytest.fail("不应请求模型")

    signal = ManualAbort()
    signal.abort()
    assert run(unexpected, signal=signal).status == "aborted"


def test_abort_mid_stream_yields_aborted() -> None:
    signal = ManualAbort()

    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        signal.abort()
        yield done()

    assert run(ThreadedStream(stream), signal=signal).status == "aborted"


def test_stream_error_propagates() -> None:
    def broken(request: StreamRequest) -> Iterator[StreamChunk]:
        yield TextDelta(text="partial")
        raise OSError("断流")

    with pytest.raises(OSError, match="断流"):
        run(broken)


def test_timeout_raises_and_cancels_the_request() -> None:
    seen: list[StreamRequest] = []

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        seen.append(request)
        threading.Event().wait(0.05)
        yield done()

    with pytest.raises(TimeoutError):
        run(ThreadedStream(slow), timeout=0.01)
    assert seen and seen[0].cancelled()
