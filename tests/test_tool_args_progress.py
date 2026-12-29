from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from agent.loop import ThreadedStream
from agent.runtime import Runtime
from ai.event import AgentEvent, MessageEnd, ToolExecutionEnd
from ai.message import AssistantMessage, TextContent
from ai.providers.faux import FauxStep, FauxStream
from ai.relay import RelayEncoder
from ai.sse import EventBuffer
from ai.stream import StreamChunk, StreamRequest
from app.web.formats import create_format
from tests.test_loop import EchoTool
from tests.test_provider import FakeServer, stream_for


def fragment(index: int, args: object, name: str = "", finish: str | None = None) -> bytes:
    call = {"index": index, "function": {"name": name, "arguments": args}}
    choice = {"delta": {"tool_calls": [call]}, "finish_reason": finish}
    return f"data: {json.dumps({'choices': [choice]})}\n\n".encode()


DONE = b"data: [DONE]\n\n"


def run(lines: list[bytes], *, cancel: bool = False) -> list[AgentEvent]:
    provider = stream_for(FakeServer(base_url="http://localhost", bodies=[], auths=[]))
    follow_up = FauxStream([FauxStep(text="ok")])

    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        if any(m.role == "toolResult" for m in request.messages):
            yield from follow_up(request)
        else:
            yield from provider(request)

    agent = Runtime(
        stream=ThreadedStream(stream),
        provider="test",
        model="test-1",
        cwd=".",
        tools={"echo": EchoTool()},
    )

    async def collect() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        async for event in agent.run("echo"):
            events.append(event)
            if cancel and event.type == "tool_args_progress":
                await agent.abort()
        return events

    with patch("ai.providers._shared.urlopen") as http, patch("ai.providers._shared.time") as clock:
        clock.monotonic.return_value = 1.0
        response = http.return_value.__enter__.return_value
        response.__iter__.return_value = iter(lines)
        return asyncio.run(collect())


def test_interleaved_progress_on_tao_sse() -> None:
    events = run(
        [
            b'data: {"choices":[{"delta":{"content":"start"}}]}\n\n',
            fragment(0, '{"text":"', "ec"),
            fragment(1, '{"text":"中', "echo"),
            fragment(0, "private", "ho"),
            fragment(1, '文"}'),
            fragment(0, '"}', finish="tool_calls"),
            DONE,
        ]
    )
    encoder = RelayEncoder()
    buffer = EventBuffer()
    wire = create_format("tao/v1")
    frames = [wire.frame(buffer.publish(encoder.encode(e, None))) for e in events]
    progress = [f for f in frames if b"event: tool_args_progress\n" in f]
    assert [json.loads(f.split(b"data: ")[1]) for f in progress] == [
        {"index": 0, "name": "ec", "bytes": 9},
        {"index": 1, "name": "echo", "bytes": 12},
        {"index": 0, "name": "echo", "bytes": 18},
        {"index": 1, "name": "echo", "bytes": 17},
    ]
    types = [e.type for e in events]
    assert types.index("message_update") < types.index("tool_args_progress")
    end = types.index("message_end")
    assert frames.index(progress[-1]) < end < types.index("tool_execution_start")
    assert [e.result.content for e in events if isinstance(e, ToolExecutionEnd)] == [
        [TextContent(text="echo: private")],
        [TextContent(text="echo: 中文")],
    ]


def test_live_progress_resumes_after_throttle_interval() -> None:
    provider = stream_for(FakeServer(base_url="http://localhost", bodies=[], auths=[]))
    with patch("ai.providers._shared.urlopen") as http, patch("ai.providers._shared.time") as clock:
        response = http.return_value.__enter__.return_value
        response.__iter__.return_value = iter(
            [
                fragment(0, "{"),
                fragment(0, '"text":', "echo"),
                fragment(0, '"a"'),
                fragment(0, "}", finish="tool_calls"),
                DONE,
            ]
        )
        clock.monotonic.side_effect = [1.0, 1.01, 1.12, 1.13, 1.14]
        chunks = provider(StreamRequest(messages=[], tools=[]))
        progress = [(c.name, c.bytes) for c in chunks if c.type == "tool_args_progress"]
        assert progress == [("", 1), ("echo", 11), ("echo", 12)]


def test_pure_tool_response_with_split_name_executes_once() -> None:
    events = run([fragment(0, "{", "ec"), fragment(0, "}", "ho", "tool_calls"), DONE])
    assert [(e.name, e.bytes) for e in events if e.type == "tool_args_progress"] == [
        ("ec", 1),
        ("echo", 2),
    ]
    assert [e.args for e in events if e.type == "tool_execution_start"] == [{}]
    assert [e.result.is_error for e in events if isinstance(e, ToolExecutionEnd)] == [False]


def test_cancel_pure_tool_stream() -> None:
    events = run(
        [
            fragment(0, '{"text":"hidden-value', "echo"),
            fragment(0, '"}', finish="tool_calls"),
            DONE,
        ],
        cancel=True,
    )
    assert [e.bytes for e in events if e.type == "tool_args_progress"] == [21]
    assert "hidden-value" not in repr(events)
    encoder = RelayEncoder()
    buffer = EventBuffer()
    wire = create_format("tao/v1")
    for event in events:
        frame = wire.frame(buffer.publish(encoder.encode(event, None)))
        assert b"hidden-value" not in frame
        assert not buffer.draft()
    final = next(e.message for e in events if isinstance(e, MessageEnd))
    assert isinstance(final, AssistantMessage) and final.stop_reason == "aborted"
    assert not final.content
    assert not any(e.type == "tool_execution_start" for e in events)


@pytest.mark.parametrize("args", ["{bad", "[]", ""])
def test_parse_error_never_executes_with_empty_defaults(args: str) -> None:
    events = run([fragment(0, args, "echo", "tool_calls"), DONE])
    result = next(e.result for e in events if isinstance(e, ToolExecutionEnd))
    assert result.is_error
    assert not any(e.type == "tool_execution_update" for e in events)


@pytest.mark.parametrize(
    "lines",
    [
        [fragment(0, "{}", "echo")],
        [fragment(0, "{}", "echo", "tool_calls")],
        [fragment(0, "{}", "echo"), b'data: {"error": {}}\n', DONE],
        [fragment(0, {}, "echo", "tool_calls"), DONE],
        [fragment(0, "{}", "echo", "length"), DONE],
        [fragment(0, "{}", "echo"), b"data: {bad\n"],
    ],
)
def test_interrupted_stream_discards_even_parseable_calls(lines: list[bytes]) -> None:
    events = run(lines)
    final = next(e.message for e in events if isinstance(e, MessageEnd))
    assert isinstance(final, AssistantMessage) and final.stop_reason == "error"
    assert not any(e.type == "tool_execution_start" for e in events)
