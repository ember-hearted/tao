from __future__ import annotations

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from io import StringIO
from pathlib import Path
from threading import Event as Signal
from threading import Thread
from time import monotonic, sleep

import pytest

from agent.loop import ThreadedStream
from agent.session import JsonlBackend
from ai.message import JsonObject, ToolCall, Usage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamDone, StreamFn, StreamRequest, TextDelta
from app.client import Client, ClientError
from app.web import ServeOptions, WebServer
from app.web.server import _build_web_app


@contextmanager
def serve(root: Path, stream: StreamFn) -> Generator[WebServer]:
    settings = ServeOptions(
        cwd=str(root),
        provider="faux",
        model="faux-1",
        session_backend=JsonlBackend(root / "sessions"),
    )
    app = _build_web_app(settings, ThreadedStream(stream), None, StringIO())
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


def test_web_approval_answered_once_from_another_client(tmp_path: Path) -> None:
    call = ToolCall(id="w", name="write", arguments={"path": "proof.txt", "content": "approved"})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="done")]
    )
    with serve(tmp_path, stream) as server:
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
        client.respond(snap.session_id, request, "allow_once")
        with pytest.raises(ClientError):
            client.respond(snap.session_id, request, "allow_once")
        while client.snapshot().running and monotonic() < deadline:
            sleep(0.02)
        assert (tmp_path / "proof.txt").read_text() == "approved"
        assert client.snapshot().messages[-1]["text"] == "done"


def test_cross_client_cancel_stops_waiting_for_next_token(tmp_path: Path) -> None:
    hold = Signal()

    def slow(request: StreamRequest) -> Iterator[StreamChunk]:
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
            with pytest.raises(ClientError):
                b.start(session, "other")
            with pytest.raises(ClientError):
                b.new()
            with pytest.raises(ClientError):
                b.cancel(session, "old-turn")
            start = monotonic()
            b.cancel(session, turn.turn_id)
            assert list(events)[-1].data == {"cancelled": True}
            assert monotonic() - start < 2
            assert not b.snapshot().running
        finally:
            hold.set()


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
