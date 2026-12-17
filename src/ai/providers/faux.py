"""假模型. 剧本按轮给出, 不联网不花钱, 结果可预测.

每一步是一条预设回复: 思考, 文字, 工具调用, 结束原因.
剧本用完还在被调用, 直接断言失败, 不让测试静默跑偏.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from ..message import StopReason, ToolCall, Usage
from ..stream import StreamChunk, StreamDone, StreamRequest, TextDelta, ThinkingDelta


@dataclass(frozen=True, slots=True, kw_only=True)
class FauxStep:
    """剧本里的一步. 思考先于文字发出, 两者都按字符切成增量."""

    thinking: str = ""
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    stop_reason: StopReason = "stop"


class FauxStream:
    """按剧本逐轮回答的流函数."""

    def __init__(self, steps: list[FauxStep]) -> None:
        self._steps = list(steps)
        # 每次被调用时的请求, 供测试断言模型看到了什么.
        self.requests: list[StreamRequest] = []

    def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
        self.requests.append(request)
        if not self._steps:
            raise AssertionError("剧本用完了, 但循环又发了一次请求")
        step = self._steps.pop(0)
        for char in step.thinking:
            yield ThinkingDelta(text=char)
        for char in step.text:
            yield TextDelta(text=char)
        yield StreamDone(
            content=step.text,
            tool_calls=list(step.tool_calls),
            stop_reason=step.stop_reason,
            usage=Usage(),
            thinking=step.thinking,
        )
