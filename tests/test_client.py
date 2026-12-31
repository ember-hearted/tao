from __future__ import annotations

import asyncio
import json
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from io import StringIO
from pathlib import Path
from threading import Event as Signal
from threading import Thread
from time import monotonic, sleep
from unittest.mock import PropertyMock, patch

import pytest

from agent.extensions import (
    ExtensionDraft,
    ExtensionRegistry,
    QuickAction,
    QuickActionContext,
    RegisteredCommand,
)
from agent.jobs import JobManager
from agent.runtime import Runtime
from agent.session import JsonlBackend
from ai.message import ImageContent, JsonObject, TextContent, ToolCall, Usage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import (
    StreamChunk,
    StreamDone,
    StreamFn,
    StreamRequest,
    TextDelta,
    ThinkingDelta,
    ToolArgsProgress,
)
from app.client import Client, ClientError, Turn
from app.web import ServeOptions, WebRequestError, WebServer
from app.web.server import build_app


@contextmanager
def serve(root: Path, stream: StreamFn) -> Generator[WebServer]:
    settings = ServeOptions(
        cwd=str(root),
        provider="faux",
        model="faux-1",
        session_backend=JsonlBackend(root / "sessions"),
    )
    app = build_app(settings, stream=stream, err=StringIO())
    with WebServer(app) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def web(server: WebServer, path: str, body: JsonObject | None = None) -> JsonObject:
    conn = HTTPConnection("127.0.0.1", server.port, timeout=4)
    try:
        conn.request(
            "GET" if body is None else "POST",
            "/api/" + path,
            None if body is None else json.dumps(body),
            {"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        data: JsonObject = json.loads(response.read())
        assert response.status == 200, data
        return data
    finally:
        conn.close()


@pytest.mark.parametrize("cancelled", [False, True])
def test_run_error_is_reported_once_unless_cancelled(cancelled: bool) -> None:
    client = Client()
    batch = {
        "done": True,
        "error": "原始错误",
        "events": [
            {"type": "run_issue", "data": {"phase": "failed", "description": "请检查设置"}},
            {"type": "run_error", "data": {"cancelled": cancelled, "message": "原始错误"}},
        ],
    }
    with patch.object(client, "_call", return_value=batch):
        events = list(client.events(Turn("s", "turn", 0, None)))
    assert events[-1].data == {"cancelled": cancelled}
    errors = [event.data["message"] for event in events if event.type == "run_error"]
    assert errors == ([] if cancelled else ["请检查设置"])


def test_compact_runs_in_background_and_appears_in_history(tmp_path: Path) -> None:
    started = Signal()
    release = Signal()

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        started.set()
        release.wait(3)
        yield from FauxStream([FauxStep(text="摘要")])(request)

    stream = FauxStream(
        [FauxStep(text="旧回答" + "x" * 4000), FauxStep(text="新回答"), FauxStep(text="摘要")]
    )
    with serve(tmp_path, stream) as server:
        client = Client(server.url)
        sid = client.snapshot().session_id
        first = client.start(sid, "长问题" + "x" * 4000)
        list(client.events(first))
        second = client.start(sid, "第二问")
        list(client.events(second))
        server.app.runtime.set_stream(slow)
        try:
            client.compact(sid)
            assert started.wait(2)
            snapshot = client.snapshot()
            assert snapshot.compacting is True
            assert [row.get("role") for row in snapshot.messages] == [
                "user",
                "assistant",
                "user",
                "assistant",
            ]
        finally:
            release.set()
        for _ in range(100):
            snapshot = client.snapshot()
            if not snapshot.compacting:
                break
            sleep(0.02)
        assert not snapshot.compacting
        compaction = [row for row in snapshot.messages if row.get("role") == "compaction"]
        assert len(compaction) == 1
        assert compaction[0].get("text") == "摘要"
        assert compaction[0].get("folded") == 2


def test_prompt_is_shared_and_bound_to_one_session(tmp_path: Path) -> None:
    stream = FauxStream([FauxStep(text="first"), FauxStep(text="second")])
    with serve(tmp_path, stream) as server:
        a = Client(server.url)
        b = Client(server.url)
        first = a.snapshot().session_id
        turn = a.start(first, "hello")
        events = list(a.events(turn))
        assert (
            "".join(str(e.data["delta"]) for e in events if e.type == "message_update") == "first"
        )
        assert events[-1].type == "done"
        a.cancel(first, turn.turn_id)
        snapshot = b.snapshot()
        assert snapshot.session_id == first
        assert b.snapshot(snapshot).messages is snapshot.messages
        assert (
            web(server, "client", {"method": "snapshot", "revision": snapshot.revision})["messages"]
            is None
        )
        assert [m["text"] for m in b.snapshot().messages] == ["hello", "first"]
        assert web(server, "history")["messages"] == b.snapshot().messages
        assert [
            e.data["text"] for e in server.app.events.events_since(0) if e.type == "client_prompt"
        ] == ["hello"]
        second = b.new().session_id
        assert first != second and not a.snapshot(snapshot).messages
        with pytest.raises(ClientError, match="会话已切换"):
            a.start(first, "stale")
        assert [row["id"] for row in a.sessions()].count(first) == 1
        assert b.load(first).messages[-1]["text"] == "first"
        command = b.start(first, "/help")
        assert command.output and "/plan" in command.output
        assert list(b.events(command))[-1].type == "done"
        final = b.start(first, "next")
        assert list(b.events(final))[-1].type == "done"
        assert [m["text"] for m in a.snapshot(snapshot).messages] == [
            "hello",
            "first",
            "next",
            "second",
        ]
        assert len(stream.requests) == 2


def test_new_client_sessions_have_distinct_ids_even_when_empty(tmp_path: Path) -> None:
    with serve(tmp_path, FauxStream([])) as server:
        client = Client(server.url)
        first = client.new()
        second = client.new()
        assert first.session_id != second.session_id
        assert client.load(first.session_id).session_id == first.session_id
        assert client.load(second.session_id).session_id == second.session_id


def test_terminal_session_catalog_stats_and_fork(tmp_path: Path) -> None:
    stream = FauxStream([FauxStep(text="first"), FauxStep(text="second")])
    with serve(tmp_path, stream) as server:
        client = Client(server.url)
        start = client.snapshot()
        session = start.session_id
        assert (start.provider, start.model, start.approval) == (
            "faux",
            "faux-1",
            "workspace-write",
        )
        assert start.can_steer
        assert any(item["name"] == "/compact" for item in start.commands)
        assert "tai-test/deepseek-v4.1-flash-1017" in client.models(session)
        for text in ("one", "two"):
            assert list(client.events(client.start(session, text)))[-1].type == "done"
        current = client.snapshot(start)
        assert current.stats == web(server, "overview")["stats"]
        assert current.stats["turns"] == 2
        cached = client.snapshot(current)
        assert cached.stats == current.stats and cached.commands == current.commands
        with pytest.raises(ClientError, match="助手回复"):
            client.fork(session, "../invalid.jsonl")
        entry = str(current.messages[1]["entry_id"])
        branch = client.fork(session, entry)
        assert branch.session_id != session
        assert [m["text"] for m in branch.messages] == ["one", "first"]
        with pytest.raises(ClientError, match="会话已切换"):
            client.fork(session, entry)
        assert client.load(session).messages == current.messages


def test_terminal_draft_and_queue_are_bound_to_one_turn(tmp_path: Path) -> None:
    hold = Signal()

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        yield ThinkingDelta(text="planning")
        hold.wait(5)
        yield StreamDone(content="ok", stop_reason="stop", tool_calls=[], usage=Usage())

    with serve(tmp_path, slow) as server:
        try:
            client = Client(server.url)
            session = client.snapshot().session_id
            turn = client.start(session, "one")
            assert next(client.events(turn)).data["thinking"] == "planning"
            draft = client.snapshot()
            assert draft.draft_thinking == "planning" and not draft.draft
            with pytest.raises(ClientError, match="轮次已失效"):
                client.steer(session, "stale", "wrong")
            client.steer(session, turn.turn_id, "second")
            client.steer(session, turn.turn_id, "third")
            queued = client.snapshot(draft).queued
            assert [item["text"] for item in queued] == ["second", "third"]
            item = str(queued[1]["id"])
            with pytest.raises(ClientError, match="轮次已失效"):
                client.queue(session, "stale", item, "remove")
            client.queue(session, turn.turn_id, item, "edit", "priority")
            client.queue(session, turn.turn_id, item, "promote")
            assert [item["text"] for item in client.snapshot().queued] == ["priority", "second"]
            client.queue(session, turn.turn_id, item, "remove")
            assert client.snapshot().queued == queued[:1]
            with pytest.raises(ClientError, match="取走或移除"):
                client.queue(session, turn.turn_id, item, "remove")
            hold.set()
            assert list(client.events(turn))[-1].type == "done"
            completed = client.snapshot()
            assert not completed.queued and not completed.draft_thinking
            assert [m["text"] for m in completed.messages if m["role"] == "user"] == [
                "one",
                "second",
            ]
        finally:
            hold.set()


def test_submit_during_run_retrieves_latest_text_and_images_once(tmp_path: Path) -> None:
    skill = tmp_path / ".agents/skills/demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: demo\ndescription: 示例\n---\n技能正文", encoding="utf-8")
    hold = Signal()
    images: list[JsonObject] = [
        {"mime_type": "image/png", "data": "YWJj"},
        {"mime_type": "image/gif", "data": "R0lGODlh"},
    ]

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        yield ThinkingDelta(text="planning")
        hold.wait(5)
        yield StreamDone(content="ok", stop_reason="stop", tool_calls=[], usage=Usage())

    with serve(tmp_path, slow) as server:
        try:
            client = Client(server.url)
            idle = client.snapshot()
            assert idle.can_submit
            session = idle.session_id
            turn = client.submit(session, "开始")
            assert turn is not None
            assert next(client.events(turn)).data["thinking"] == "planning"
            with pytest.raises(ClientError, match="已有运行"):
                client.start(session, "普通 start")
            with pytest.raises(ClientError, match="只支持"):
                client.submit(session, "/compact")
            assert client.submit(session, "", images=images) is None
            (row,) = client.snapshot(idle).queued
            ident = str(row["id"])
            assert row == {"id": ident, "mode": "follow_up", "text": "", "image_count": 2}
            assert web(server, "overview")["queued_messages"] == [row]
            web(server, "queue", {"id": ident, "action": "edit", "text": "/demo 改过"})
            web(server, "queue", {"id": ident, "action": "promote"})
            with pytest.raises(ClientError, match="轮次已失效"):
                client.take(session, "stale", ident)
            with pytest.raises(ClientError, match="会话已切换"):
                client.take("other", turn.turn_id, ident)
            with ThreadPoolExecutor(max_workers=2) as pool:
                attempts = [
                    pool.submit(client.take, session, turn.turn_id, ident) for _ in range(2)
                ]
            assert [f.result() for f in attempts if not f.exception()] == [("/demo 改过", images)]
            (error,) = [f.exception() for f in attempts if f.exception()]
            assert isinstance(error, ClientError) and "取走或移除" in str(error)
            assert not client.snapshot().queued
            hold.set()
            assert list(client.events(turn))[-1].type == "done"
            assert [m["text"] for m in client.snapshot().messages] == ["开始", "ok"]
        finally:
            hold.set()


def test_queued_images_validated_and_delivered_to_next_request(tmp_path: Path) -> None:
    hold = Signal()
    requests: list[StreamRequest] = []
    images: list[JsonObject] = [{"mime_type": "image/png", "data": "YWJj"}]

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        requests.append(request)
        yield TextDelta(text="ok")
        hold.wait(5)
        yield StreamDone(content="ok", stop_reason="stop", tool_calls=[], usage=Usage())

    with serve(tmp_path, slow) as server:
        try:
            client = Client(server.url)
            session = client.snapshot().session_id
            turn = client.start(session, "开始")
            assert next(client.events(turn)).data["delta"] == "ok"
            with (
                patch("app.web.handlers._model_image_input", return_value=False),
                pytest.raises(ClientError, match="不支持图片"),
            ):
                client.steer(session, turn.turn_id, "看图", images=images)
            with pytest.raises(ClientError, match="最多 4"):
                client.steer(session, turn.turn_id, "", images=images * 5)
            assert not client.snapshot().queued
            client.steer(session, turn.turn_id, "看图", images=images)
            ident = str(client.snapshot().queued[0]["id"])
            client.queue(session, turn.turn_id, ident, "edit", "说明图片")
            hold.set()
            assert list(client.events(turn))[-1].type == "done"
            assert len(requests) == 2
            user = next(m for m in reversed(requests[1].messages) if isinstance(m, UserMessage))
            assert user.content == [
                TextContent(text="说明图片"),
                ImageContent(mime_type="image/png", data="YWJj"),
            ]
            final = client.snapshot()
            assert not final.queued
            assert final.messages[2]["image_count"] == 1
            assert "YWJj" not in str(final.messages)
        finally:
            hold.set()


def test_terminal_tool_progress_clears_on_completion(tmp_path: Path) -> None:
    hold = Signal()

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        yield ToolArgsProgress(index=0, name="read", bytes=32)
        hold.wait(5)
        yield StreamDone(content="ok", stop_reason="stop", tool_calls=[], usage=Usage())

    with serve(tmp_path, slow) as server:
        client = Client(server.url)
        turn = client.start(client.snapshot().session_id, "one")
        try:
            deadline = monotonic() + 3
            live = client.snapshot()
            while not live.tool_progress and monotonic() < deadline:
                sleep(0.02)
                live = client.snapshot(live)
            assert live.tool_progress[0]["name"] == "read"
            assert live.tool_progress[0]["bytes"] == 32
        finally:
            hold.set()
        assert list(client.events(turn))[-1].type == "done"
        assert not client.snapshot(live).tool_progress


def test_terminal_extension_commands_and_quick_actions(tmp_path: Path) -> None:
    def prepare(ctx: QuickActionContext) -> str:
        ctx.send_message("review")
        return "ready"

    registry = ExtensionRegistry()
    draft = ExtensionDraft()
    draft.register_command(RegisteredCommand(name="echo", handler=lambda args: args))
    draft.register_quick_action(QuickAction(id="prepare", label="准备", handler=prepare))
    registry.commit(draft)
    with (
        serve(tmp_path, FauxStream([])) as server,
        patch.object(Runtime, "extensions", new_callable=PropertyMock, return_value=registry),
    ):
        client = Client(server.url)
        snap = client.snapshot()
        assert any(c["name"] == "echo" and c["kind"] == "extension" for c in snap.commands)
        assert client.start(snap.session_id, "/cmd echo text").output == "text"
        assert client.quick_actions(snap.session_id)[0]["label"] == "准备"
        result = client.action(snap.session_id, "prepare")
        assert result == {
            "output": "ready",
            "send": [{"text": "review", "display": "准备"}],
        }
        assert not client.snapshot().messages
        client.new()
        with pytest.raises(ClientError, match="会话已切换"):
            client.action(snap.session_id, "prepare")


def test_web_approval_answered_once_from_another_client(tmp_path: Path) -> None:
    call = ToolCall(id="w", name="write", arguments={"path": "proof.txt", "content": "approved"})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="done")]
    )
    with serve(tmp_path, stream) as server:
        web(server, "settings", {"default_approval": "ask"})
        web(server, "chat", {"text": "write", "interactive": True})
        client = Client(server.url)
        deadline = monotonic() + 3
        snap = client.snapshot()
        while not snap.pending and monotonic() < deadline:
            sleep(0.02)
            snap = client.snapshot()
        assert snap.pending and snap.pending["kind"] == "approval"
        assert not (tmp_path / "proof.txt").exists()
        request = str(snap.pending["request_id"])
        with pytest.raises(ClientError, match="待答请求"):
            client.submit(snap.session_id, "确认")
        assert client.snapshot().pending == snap.pending
        client.respond(snap.session_id, request, "allow_once")
        with pytest.raises(ClientError):
            client.respond(snap.session_id, request, "allow_once")
        while client.snapshot().running and monotonic() < deadline:
            sleep(0.02)
        assert (tmp_path / "proof.txt").read_text() == "approved"
        assert client.snapshot().messages[-1]["text"] == "done"


def test_cross_client_cancel_stops_waiting_for_next_token(tmp_path: Path) -> None:
    hold = Signal()
    requests: list[StreamRequest] = []

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
        requests.append(request)
        if len(requests) > 1:
            yield StreamDone(content="接着回答", stop_reason="stop", tool_calls=[], usage=Usage())
            return
        yield TextDelta(text="partial")
        hold.wait(5)
        yield StreamDone(content="partial", stop_reason="stop", tool_calls=[], usage=Usage())

    with serve(tmp_path, slow) as server:
        try:
            a = Client(server.url)
            session = a.snapshot().session_id
            turn = a.start(session, "test")
            events = a.events(turn)
            assert next(events).data["delta"] == "partial"
            b = Client(server.url)
            assert b.snapshot().draft == "partial"
            result = b.start(session, "/settings thinking low")
            assert result.output and "thinking: low" in result.output
            updated = b.snapshot()
            assert updated.running and updated.thinking == "low"
            assert web(server, "settings", {})["thinking"] == "low"
            with pytest.raises(ClientError):
                b.start(session, "other")
            other = b.new()
            assert not other.running and not other.draft
            assert b.load(session).draft == "partial"
            with pytest.raises(ClientError):
                b.cancel(session, "old-turn")
            images: list[JsonObject] = [{"mime_type": "image/png", "data": "YWJj"}]
            b.steer(session, turn.turn_id, "请看图", images=images)
            start = monotonic()
            b.cancel(session, turn.turn_id)
            assert list(events)[-1].data == {"cancelled": True}
            assert monotonic() - start < 2
            final = b.snapshot()
            while final.running and monotonic() - start < 2:
                sleep(0.02)
                final = b.snapshot()
            assert not final.running and final.turn_id != turn.turn_id
            assert not final.queued and not final.error
            assert final.messages[-1]["text"] == "接着回答"
            assert len(requests) == 2
            assert requests[-1].messages[-1].content == [
                TextContent(text="请看图"),
                ImageContent(mime_type="image/png", data="YWJj"),
            ]
            assert not any(e.type == "queue_returned" for e in server.app.events.events_since(0))
        finally:
            hold.set()


def test_provider_failure_does_not_auto_send_queue(tmp_path: Path) -> None:
    hold = Signal()
    requests: list[StreamRequest] = []

    def fail(request: StreamRequest) -> Iterator[StreamChunk]:
        requests.append(request)
        yield TextDelta(text="partial")
        hold.wait(5)
        raise RuntimeError("请求失败")

    with serve(tmp_path, fail) as server:
        client = Client(server.url)
        session = client.snapshot().session_id
        turn = client.start(session, "第一问")
        images: list[JsonObject] = [{"mime_type": "image/png", "data": "YWJj"}]
        try:
            assert next(client.events(turn)).data["delta"] == "partial"
            client.steer(session, turn.turn_id, "等待", images=images)
        finally:
            hold.set()
        assert list(client.events(turn))[-1].data == {"cancelled": False}
        assert len(requests) == 1
        assert not client.snapshot().queued
        (returned,) = [
            e.data for e in server.app.events.events_since(0) if e.type == "queue_returned"
        ]
        assert returned["text"] == "等待" and returned["images"] == images


def test_terminal_only_provider_reply_is_delivered(tmp_path: Path) -> None:
    def final(request: StreamRequest) -> Iterator[StreamChunk]:
        yield StreamDone(content="final", stop_reason="stop", tool_calls=[], usage=Usage())

    with serve(tmp_path, final) as server:
        client = Client(server.url)
        turn = client.start(client.snapshot().session_id, "hello")
        assert [e.data.get("delta") for e in client.events(turn) if e.type == "message_update"] == [
            "final"
        ]


def test_clients_do_not_connect_to_remote_or_unselected_workspaces(tmp_path: Path) -> None:
    for url in [
        "http://example.org",
        "https://localhost",
        "http://user@localhost:8000",
        "http://127.0.0.1/path",
    ]:
        with pytest.raises(ClientError):
            Client(url)
    with serve(tmp_path, FauxStream([])) as server:
        with pytest.raises(ClientError):
            Client(server.url, "missing").snapshot()
        with pytest.raises(ClientError):
            Client(server.url).load("../other.jsonl")


def test_restored_workspace_approval_blocks_writes_outside_workspace(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "outside.txt"
    steps = [FauxStep(text="ready")]
    for name in ("blocked", "allowed"):
        call = ToolCall(id=name, name="write", arguments={"path": str(target), "content": name})
        steps.extend([FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="done")])
    with serve(root, FauxStream(steps)) as server:
        client = Client(server.url)
        first = client.snapshot().session_id
        web(server, "settings", {"approval": "workspace-write"})
        assert list(client.events(client.start(first, "first")))[-1].type == "done"
        second = client.new().session_id
        web(server, "settings", {"approval": "bypass"})
        web(server, "settings", {"default_approval": "bypass"})
        assert client.load(first).approval == "workspace-write"
        assert list(client.events(client.start(first, "write")))[-1].type == "done"
        assert not target.exists()
        assert client.load(second).approval == "bypass"
        assert list(client.events(client.start(second, "write")))[-1].type == "done"
        assert target.read_text() == "allowed"


def test_background_turn_keeps_its_own_approval_events_and_configuration(tmp_path: Path) -> None:
    def write(name: str) -> FauxStep:
        call = ToolCall(id=name, name="write", arguments={"path": name, "content": name})
        return FauxStep(tool_calls=(call,), stop_reason="toolUse")

    stream = FauxStream(
        [
            write("first.txt"),
            write("second.txt"),
            FauxStep(text="first reply"),
            FauxStep(text="second reply"),
        ]
    )
    with serve(tmp_path, stream) as server:
        web(server, "settings", {"default_approval": "ask"})
        client = Client(server.url)
        first = client.snapshot().session_id
        one = client.start(first, "first prompt")
        first_events = client.events(one)
        request = next(e.data for e in first_events if e.type == "interaction")
        settings = web(server, "settings", {"approval": "read-only"})
        assert settings["approval"] == "ask" and settings["pending_approval"] == "read-only"
        assert "management" not in web(server, "settings", {})
        assert web(server, "settings", {"thinking": "low"})["thinking"] == "low"
        assert client.snapshot().pending == request
        second = client.new().session_id
        assert not client.snapshot().pending and not client.snapshot().running
        assert not client.snapshot().leader
        two = client.start(second, "second prompt")
        second_events = client.events(two)
        other = next(e.data for e in second_events if e.type == "interaction")
        assert other["request_id"] != request["request_id"]
        assert not (tmp_path / "first.txt").exists()
        with pytest.raises(ClientError):
            client.respond(second, str(request["request_id"]), "allow_once")
        with pytest.raises(ClientError):
            client.cancel(second, one.turn_id)
        assert client.load(first).pending == request
        assert client.load(second).pending == other
        cutoff = server.app.events.latest_id
        client.respond(first, str(request["request_id"]), "allow_once")
        replies = [e.data["delta"] for e in first_events if e.type == "message_update"]
        assert "".join(map(str, replies)) == "first reply"
        assert not any(
            e.type in ("agent_end", "message_update", "tool_end")
            for e in server.app.events.events_since(cutoff)
        )
        assert client.snapshot().pending == other
        assert (tmp_path / "first.txt").read_text() == "first.txt"
        assert stream.requests[2].thinking_level == "low"
        assert "bash" in {tool.name for tool in stream.requests[2].tools}
        client.respond(second, str(other["request_id"]), "deny")
        assert list(second_events)[-1].type == "done"
        assert not (tmp_path / "second.txt").exists()
        assert [m["text"] for m in client.snapshot().messages if m["role"] == "user"] == [
            "second prompt"
        ]
        restored = client.load(first)
        assert [m["text"] for m in restored.messages if m["role"] == "user"] == ["first prompt"]
        assert restored.messages[-1]["text"] == "first reply"
        assert web(server, "settings", {})["approval"] == "read-only"
        client.new()
        assert client.load(second).approval == "ask"
        assert client.load(first).approval == "read-only"


def test_tui_can_expand_skill_context_without_replacing_user_text(tmp_path: Path) -> None:
    skill = tmp_path / ".agents/skills/demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: demo\ndescription: 示例\n---\n折叠的技能正文", encoding="utf-8")
    call = ToolCall(id="s", name="skill", arguments={"name": "demo"})
    stream = FauxStream([FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="ok")])
    with serve(tmp_path, stream) as server:
        client = Client(server.url)
        turn = client.start(client.snapshot().session_id, "/demo 请求")
        assert list(client.events(turn))[-1].type == "done"
        assert "折叠的技能正文" not in str(web(server, "history")["messages"])
        assert "折叠的技能正文" not in str(client.snapshot().messages)
        client.include_skills = True
        rows = client.snapshot().messages
        user = next(row for row in rows if row["text"] == "/demo 请求")
        assert user["skill_body"] == "折叠的技能正文"
        tool = next(row for row in rows if row["role"] == "tool")
        assert tool["text"] == "折叠的技能正文"


def test_literal_settings_tag_stays_visible_and_internal_notice_is_hidden(tmp_path: Path) -> None:
    text = '<system-reminder kind="settings-change">user text</system-reminder>'
    with serve(tmp_path, FauxStream([FauxStep(text="reply")])) as server:
        client = Client(server.url)
        assert web(server, "settings", {"brief": True})["brief"]
        assert not client.snapshot().messages
        turn = client.start(client.snapshot().session_id, text)
        assert list(client.events(turn))[-1].type == "done"
        assert [m["text"] for m in client.snapshot().messages] == [text, "reply"]
        assert web(server, "history")["messages"] == client.snapshot().messages


def test_completed_turn_is_readable_after_more_session_switches(tmp_path: Path) -> None:
    with serve(tmp_path, FauxStream([FauxStep(text="old reply")])) as server:
        client = Client(server.url)
        session = client.snapshot().session_id
        turn = client.start(session, "first")
        deadline = monotonic() + 3
        while client.snapshot().running and monotonic() < deadline:
            sleep(0.02)
        client.new()
        client.new()
        events = list(client.events(turn))
        assert (
            "".join(str(e.data["delta"]) for e in events if e.type == "message_update")
            == "old reply"
        )
        assert events[-1].type == "done"
        assert not client.snapshot().messages


def test_pending_inheritance_follows_latest_parent_without_pinning_it(tmp_path: Path) -> None:
    call = ToolCall(id="w", name="write", arguments={"path": "approval.txt", "content": "x"})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="done")]
    )
    with serve(tmp_path, stream) as server:
        client = Client(server.url)
        first = client.snapshot().session_id
        web(server, "settings", {"approval": "ask"})
        events = client.events(client.start(first, "write"))
        request = next(event.data for event in events if event.type == "interaction")
        web(server, "settings", {"workspace_approval": "bypass"})
        pending = web(server, "settings", {"approval": "inherit"})
        assert pending["approval"] == "ask" and pending["pending_approval"] == "bypass"
        client.new()
        web(server, "settings", {"workspace_approval": "read-only"})
        client.respond(first, str(request["request_id"]), "deny")
        assert list(events)[-1].type == "done"
        assert client.load(first).approval == "read-only"
        assert client.snapshot().session_approval == "inherit"
        result = web(server, "settings", {"workspace_approval": "inherit"})
        assert result["approval"] == "workspace-write"
        assert not (tmp_path / "approval.txt").exists()


def test_deferred_approval_waits_for_background_job(tmp_path: Path) -> None:
    call = ToolCall(id="w", name="write", arguments={"path": "proof.txt", "content": "ok"})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="done")]
    )
    with serve(tmp_path, stream) as server:
        web(server, "settings", {"default_approval": "ask"})
        client = Client(server.url)
        session = client.snapshot().session_id
        events = client.events(client.start(session, "first"))
        request = next(event.data for event in events if event.type == "interaction")
        web(server, "settings", {"approval": "read-only"})
        with patch.object(JobManager, "running", new_callable=PropertyMock, return_value=True):
            client.respond(session, str(request["request_id"]), "deny")
            assert list(events)[-1].type == "done"
            assert web(server, "settings", {})["pending_approval"] == "read-only"
            with pytest.raises(ClientError, match="审批模式切换中"):
                client.start(session, "second")
        deadline = monotonic() + 3
        while web(server, "settings", {})["pending_approval"] and monotonic() < deadline:
            sleep(0.05)
        assert web(server, "settings", {})["approval"] == "read-only"
        assert not (tmp_path / "proof.txt").exists()


def test_async_quick_action_cannot_change_another_session(tmp_path: Path) -> None:
    started = Signal()
    resume = Signal()

    async def switch_model(ctx: QuickActionContext) -> str:
        started.set()
        await asyncio.to_thread(resume.wait, 3)
        await ctx.set_model("faux", "other")
        return "changed"

    registry = ExtensionRegistry()
    draft = ExtensionDraft()
    draft.register_quick_action(QuickAction(id="late", label="换模型", handler=switch_model))
    registry.commit(draft)
    with (
        serve(tmp_path, FauxStream([])) as server,
        ThreadPoolExecutor() as pool,
        patch.object(Runtime, "extensions", new_callable=PropertyMock, return_value=registry),
    ):
        action = pool.submit(server.app.run_quick_action, {"id": "late"})
        assert started.wait(2)
        try:
            Client(server.url).new()
        finally:
            resume.set()
        with pytest.raises(WebRequestError, match="会话已切换"):
            action.result(timeout=3)
        assert server.app.model == "faux-1"
