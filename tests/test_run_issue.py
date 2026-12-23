from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

from agent.loop import ThreadedStream
from agent.runtime import Runtime
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import AssistantMessage, TextContent, Usage
from ai.providers import FauxStep, FauxStream, ProviderError
from ai.relay import RelayEncoder
from ai.stream import RunIssue, StreamChunk, StreamDone, StreamRequest, TextDelta
from tests.test_loop import EchoTool, tool_call
from tests.test_provider import fake_server, stream_for


def test_retry_survives_reload_without_becoming_a_message(tmp_path: Path) -> None:
    path = tmp_path / "retry.jsonl"
    retry = RunIssue(
        phase="retrying", code="TIMEOUT", message="读取超时", attempt=1, max_retries=3, delay_ms=500
    )

    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        yield retry
        yield TextDelta(text="ok")
        yield StreamDone(content="ok", tool_calls=[], stop_reason="stop", usage=Usage())

    runtime = Runtime(
        provider="test",
        model="demo",
        cwd=".",
        stream=ThreadedStream(stream),
        session=SessionStore(path, cwd="."),
    )

    async def run() -> list[AgentEvent]:
        return [event async for event in runtime.run("hello")]

    events = asyncio.run(run())
    encoder = RelayEncoder()
    wire = [encoder.encode(e, "test") for e in events]
    notices = [e for e in wire if e.type == "run_issue"]
    assert len(notices) == 1
    assert notices[0].data["phase"] == "retrying"
    assert "1/3" in str(notices[0].data["description"])
    assert notices[0].message_id == next(e.message_id for e in wire if e.type == "message_update")
    assert runtime.error_message is None
    stored = SessionStore(path, cwd=".")
    assert [e.payload["code"] for e in stored.events() if e.type == "run/issue"] == ["TIMEOUT"]
    assert [m.content for m in stored.history().messages if isinstance(m, AssistantMessage)] == [
        [TextContent(text="ok")]
    ]


def test_failure_keeps_partial_answer_and_emits_one_terminal_issue(tmp_path: Path) -> None:
    path = tmp_path / "failed.jsonl"

    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        yield TextDelta(text="partial")
        raise ProviderError("unavailable", status=503)

    runtime = Runtime(
        provider="test", model="demo", cwd=".", stream=stream, session=SessionStore(path, cwd=".")
    )

    async def run() -> list[AgentEvent]:
        return [event async for event in runtime.run("hello")]

    events = asyncio.run(run())
    assert [e.type for e in events].count("message_start") == 1
    issues = [event for event in events if isinstance(event, RunIssue)]
    assert [(e.phase, e.code, e.status) for e in issues] == [("failed", "SERVER", 503)]
    final = SessionStore(path, cwd=".").history().messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.content == [TextContent(text="partial")]
    assert final.stop_reason == "error"
    assert final.issue == issues[0]


def test_retry_after_tool_sends_same_result_without_replaying_tool() -> None:
    first = FauxStream(
        [FauxStep(tool_calls=(tool_call("call1", text="once"),), stop_reason="toolUse")]
    )
    with fake_server(statuses=[503, 200], retry_after="0") as server:
        provider = stream_for(server)

        def stream(request: StreamRequest) -> Iterator[StreamChunk]:
            if any(m.role == "toolResult" for m in request.messages):
                yield from provider(request)
            else:
                yield from first(request)

        runtime = Runtime(
            provider="test",
            model="demo",
            cwd=".",
            stream=ThreadedStream(stream),
            tools={"echo": EchoTool()},
        )

        async def run() -> list[AgentEvent]:
            return [event async for event in runtime.run("hello")]

        events = asyncio.run(run())
        assert [e.type for e in events].count("tool_execution_start") == 1
        assert [(e.phase, e.code) for e in events if isinstance(e, RunIssue)] == [
            ("retrying", "SERVER")
        ]
        assert len(server.bodies) == 2 and server.bodies[0] == server.bodies[1]
        assert "echo: once" in str(server.bodies[1]["messages"])
        assert runtime.messages[-1].content == [TextContent(text="ok")]
        assert runtime.error_message is None


def test_terminal_chunk_stops_even_if_stream_has_more_content() -> None:
    issue = RunIssue(phase="failed", code="PROTOCOL", message="模型响应格式异常")

    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        yield issue
        raise AssertionError("must not resume after terminal failure")

    runtime = Runtime(provider="test", model="demo", cwd=".", stream=stream)

    async def run() -> list[AgentEvent]:
        return [event async for event in runtime.run("hello")]

    assert [e for e in asyncio.run(run()) if isinstance(e, RunIssue)] == [issue]
    assert runtime.error_message == issue.message


def test_cancel_at_retry_does_not_start_next_attempt() -> None:
    def stream(request: StreamRequest) -> Iterator[StreamChunk]:
        yield RunIssue(
            phase="retrying", code="TRANSPORT", message="连接断开", attempt=1, max_retries=3
        )
        raise AssertionError("cancelled request restarted")

    runtime = Runtime(provider="test", model="demo", cwd=".", stream=ThreadedStream(stream))

    async def run() -> list[AgentEvent]:
        events: list[AgentEvent] = []
        async for event in runtime.run("hello"):
            events.append(event)
            if isinstance(event, RunIssue):
                await runtime.abort()
        return events

    assert [e.phase for e in asyncio.run(run()) if isinstance(e, RunIssue)] == ["retrying"]
    final = runtime.messages[-1]
    assert isinstance(final, AssistantMessage) and final.stop_reason == "aborted"
