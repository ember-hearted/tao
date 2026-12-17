"""CoT 流式链路自检: faux -> 循环 -> Runtime -> 外壳.

跑法(在 learn 目录下):

    uv run pytest tests/test_thinking_stream.py -q --no-cov

覆盖点:
1. FauxStream 先发思考增量, 再发文字增量, StreamDone 带完整思考.
2. 循环把思考增量推成 message_update.thinking_delta, 快照与定稿都把它放最前.
3. 流中中止时已生成的思考原样收进 aborted 助手消息.
4. Runtime 落盘的助手消息带 ThinkingContent, 重开会话仍能读回.
5. 打印模式把思考写 stderr, 文本仍写 stdout, 前缀只出现一次.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.loop import LoopConfig, PendingMessages, run_loop
from ai.event import AgentEvent, MessageEnd, MessageUpdate
from ai.message import (
    AssistantMessage,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
)
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamDone, StreamRequest, ThinkingDelta
from app.print_mode import PrintOptions, run_print
from runtime import ManualAbort
from runtime.runtime import Runtime
from runtime.session import SessionStore


def fixed_clock(start: int = 1_000, step: int = 1) -> Callable[[], int]:
    """每次调用前进 step 毫秒, 让时间戳可预测."""
    counter = itertools.count(start, step)
    return lambda: next(counter)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def config_for(stream: FauxStream, signal: ManualAbort | None = None) -> LoopConfig:
    return LoopConfig(
        stream=stream,
        provider="faux",
        model="faux-1",
        cwd="/repo",
        signal=signal if signal is not None else ManualAbort(),
        now_ms=fixed_clock(),
        tools={},
        system="你是测试用的助手.",
    )


class FauxThinkingTest(unittest.TestCase):
    def test_thinking_deltas_come_before_text(self) -> None:
        stream = FauxStream([FauxStep(thinking="先想", text="答")])
        chunks = list(stream(StreamRequest(messages=[], tools=[])))
        self.assertEqual(
            [chunk.type for chunk in chunks],
            ["thinking_delta", "thinking_delta", "text_delta", "stream_done"],
        )
        thinking = [chunk.text for chunk in chunks if isinstance(chunk, ThinkingDelta)]
        self.assertEqual(thinking, ["先", "想"])
        done = chunks[-1]
        assert isinstance(done, StreamDone)
        self.assertEqual(done.thinking, "先想")
        self.assertEqual(done.content, "答")


class LoopThinkingTest(unittest.TestCase):
    def test_updates_carry_thinking_then_text(self) -> None:
        stream = FauxStream([FauxStep(thinking="先想", text="答")])
        messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        events = asyncio.run(
            collect(
                run_loop(config=config_for(stream), messages=messages, pending=PendingMessages())
            )
        )
        updates = [event for event in events if isinstance(event, MessageUpdate)]
        self.assertEqual(
            [(event.delta, event.thinking_delta) for event in updates],
            [("", "先"), ("", "想"), ("答", None)],
        )
        self.assertEqual(updates[0].message.content, [ThinkingContent(thinking="先")])
        self.assertEqual(updates[1].message.content, [ThinkingContent(thinking="先想")])
        self.assertEqual(
            updates[2].message.content,
            [ThinkingContent(thinking="先想"), TextContent(text="答")],
        )
        self.assertEqual(updates[0].message.stop_reason, "pending")

    def test_final_message_puts_thinking_first(self) -> None:
        stream = FauxStream([FauxStep(thinking="先想", text="答")])
        messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        events = asyncio.run(
            collect(
                run_loop(config=config_for(stream), messages=messages, pending=PendingMessages())
            )
        )
        ends = [event for event in events if isinstance(event, MessageEnd)]
        self.assertEqual(len(ends), 1)
        final = ends[0].message
        assert isinstance(final, AssistantMessage)
        self.assertEqual(final.content[0], ThinkingContent(thinking="先想"))
        self.assertEqual(final.content[1], TextContent(text="答"))
        self.assertEqual(final.stop_reason, "stop")

    def test_abort_during_thinking_keeps_partial_thinking(self) -> None:
        stream = FauxStream([FauxStep(thinking="先想", text="不该到")])
        signal = ManualAbort()
        messages: list[Message] = [SystemMessage(content="提示", timestamp=0)]
        config = config_for(stream, signal)

        async def scenario() -> list[AgentEvent]:
            events: list[AgentEvent] = []
            async for event in run_loop(
                config=config, messages=messages, pending=PendingMessages()
            ):
                events.append(event)
                if isinstance(event, MessageUpdate) and event.thinking_delta is not None:
                    signal.abort()
            return events

        events = asyncio.run(scenario())
        updates = [event for event in events if isinstance(event, MessageUpdate)]
        self.assertEqual([event.thinking_delta for event in updates], ["先"])
        self.assertEqual([event.delta for event in updates], [""])
        ends = [event for event in events if isinstance(event, MessageEnd)]
        self.assertEqual(len(ends), 1)
        final = ends[0].message
        assert isinstance(final, AssistantMessage)
        self.assertEqual(final.stop_reason, "aborted")
        self.assertEqual(final.error_message, "已中止")
        self.assertEqual(final.content, [ThinkingContent(thinking="先")])


class RuntimeThinkingTest(unittest.TestCase):
    def test_thinking_is_saved_and_replayed_in_the_message(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            stream = FauxStream([FauxStep(thinking="先想", text="答")])
            runtime = Runtime(
                stream=stream,
                provider="faux",
                model="faux-1",
                system="提示",
                cwd=tmp,
                session=SessionStore(str(path), cwd=tmp),
            )
            asyncio.run(collect(runtime.run("问")))
            reopened = SessionStore(str(path), cwd=tmp)
            assistants = [
                message for message in reopened.messages() if isinstance(message, AssistantMessage)
            ]
            self.assertEqual(len(assistants), 1)
            self.assertEqual(
                assistants[0].content,
                [ThinkingContent(thinking="先想"), TextContent(text="答")],
            )
            self.assertEqual(assistants[0].stop_reason, "stop")
            # 落盘格式不变: 思考仍是既有 thinking 内容块, 没有新条目种类.
            self.assertIn('"type":"thinking"', path.read_text(encoding="utf-8"))


class ShellThinkingTest(unittest.TestCase):
    def test_print_writes_thinking_to_err_once(self) -> None:
        with TemporaryDirectory() as tmp:
            stream = FauxStream([FauxStep(thinking="先想", text="答")])
            out = io.StringIO()
            err = io.StringIO()
            code = asyncio.run(
                run_print(
                    PrintOptions(provider="faux", model="faux-1", prompt="问", cwd=tmp),
                    stream=stream,
                    env={},
                    out=out,
                    err=err,
                )
            )
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue(), "答\n")
            self.assertEqual(err.getvalue(), "[thinking] 先想\n")

    def test_print_without_thinking_leaves_err_empty(self) -> None:
        with TemporaryDirectory() as tmp:
            stream = FauxStream([FauxStep(text="答")])
            out = io.StringIO()
            err = io.StringIO()
            code = asyncio.run(
                run_print(
                    PrintOptions(provider="faux", model="faux-1", prompt="问", cwd=tmp),
                    stream=stream,
                    env={},
                    out=out,
                    err=err,
                )
            )
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue(), "答\n")
            self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
