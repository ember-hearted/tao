from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from queue import Queue
from threading import Thread
from typing import BinaryIO
from unittest.mock import Mock

import pytest

from ai.message import JsonObject, JsonValue
from app.acp import run_acp
from app.client import Client, ClientError, Event, Snapshot, Turn


class Service(Client):
    def __init__(self, cwd: Path) -> None:
        self.cwd = str(cwd)
        self.turns: list[tuple[str, str]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.replies: list[tuple[str, str, str]] = []
        self.stream: Queue[Event | ClientError] = Queue()

    def snapshot(self, previous: Snapshot | None = None) -> Snapshot:
        return Snapshot("s1", self.cwd, "demo", False, "", [], "", None, [], "")

    def new(self) -> Snapshot:
        return self.snapshot()

    def sessions(self) -> list[JsonObject]:
        return [{"id": "old", "title": "历史"}]

    def load(self, session_id: str) -> Snapshot:
        if session_id != "old":
            raise ClientError("未找到会话")
        history: list[JsonObject] = [
            {"role": "user", "text": "用户输入"},
            {
                "role": "assistant",
                "text": "开始",
                "tool_calls": [{"id": "a", "name": "write", "arguments": {}}],
            },
            {"role": "tool", "tool_call_id": "a", "is_error": True, "text": "写入失败"},
        ]
        return Snapshot(session_id, self.cwd, "demo", False, "", history, "", None, [], "")

    def start(self, session_id: str, text: str, **attachments: object) -> Turn:
        assert not attachments
        self.turns.append((session_id, text))
        return Turn(session_id, "turn", 1, None)

    def events(self, turn: Turn) -> Iterator[Event]:
        while True:
            item = self.stream.get(timeout=3)
            if isinstance(item, ClientError):
                raise item
            yield item

    def cancel(self, session_id: str, turn_id: str) -> None:
        self.cancelled.append((session_id, turn_id))
        self.stream.put(Event("done", {"cancelled": True}))

    def respond(
        self, session_id: str, request_id: str, action: str, answer: str | None = None
    ) -> None:
        self.replies.append((session_id, request_id, action))
        self.stream.put(Event("tool_end", {"id": "t", "text": "ok", "is_error": action == "deny"}))
        self.stream.put(Event("done", {"cancelled": False}))


class Peer:
    def __init__(self, source: BinaryIO, service: Service) -> None:
        self.service = service
        self.source = source
        self.out: Queue[bytes] = Queue()

    def send(self, **msg: JsonValue) -> None:
        self.source.write(json.dumps({"jsonrpc": "2.0", **msg}).encode() + b"\n")
        self.source.flush()

    def read(self) -> JsonObject:
        data: JsonObject = json.loads(self.out.get(timeout=2))
        assert data.pop("jsonrpc") == "2.0"
        return data

    def initialize(self) -> None:
        self.send(id=0, method="initialize", params={"protocolVersion": 1})
        result = self.read()["result"]
        assert isinstance(result, dict) and result["protocolVersion"] == 1
        capabilities = result["agentCapabilities"]
        assert isinstance(capabilities, dict) and capabilities["loadSession"] is True

    def new(self) -> None:
        self.initialize()
        self.send(
            id="new", method="session/new", params={"cwd": self.service.cwd, "mcpServers": []}
        )
        assert self.read() == {"id": "new", "result": {"sessionId": "s1"}}

    def prompt(self, session: str = "s1") -> None:
        self.send(
            id=2,
            method="session/prompt",
            params={
                "sessionId": session,
                "prompt": [{"type": "text", "text": "hello\n"}, {"type": "text", "text": "世界"}],
            },
        )

    def update(self, session: str = "s1") -> JsonObject:
        msg = self.read()
        assert msg["method"] == "session/update"
        params = msg["params"]
        assert isinstance(params, dict) and params["sessionId"] == session
        update = params["update"]
        assert isinstance(update, dict)
        return update

    def error(self, code: int) -> None:
        error = self.read()["error"]
        assert isinstance(error, dict) and error["code"] == code


@pytest.fixture
def peer(tmp_path: Path) -> Iterator[Peer]:
    read_fd, write_fd = os.pipe()
    service = Service(tmp_path)
    with os.fdopen(read_fd, "rb") as source:
        with os.fdopen(write_fd, "wb") as pipe:
            editor = Peer(pipe, service)
            output = Mock(spec=BinaryIO)
            output.write.side_effect = editor.out.put
            thread = Thread(
                target=run_acp,
                args=(service,),
                kwargs={"source": source, "output": output},
                daemon=True,
            )
            thread.start()
            yield editor
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_invalid_messages_do_not_start_a_turn(peer: Peer) -> None:
    peer.source.write(b"{\n[]\n")
    peer.prompt()
    peer.error(-32700)
    peer.error(-32600)
    peer.error(-32002)
    peer.new()
    peer.send(id=1, method="session/new", params={"cwd": str(Path(peer.service.cwd).parent)})
    peer.error(-32602)
    peer.send(id=1, method="session/new", params={"cwd": peer.service.cwd, "mcpServers": [{}]})
    peer.error(-32602)
    peer.send(
        id=1, method="session/prompt", params={"sessionId": "s1", "prompt": [{"type": "image"}]}
    )
    peer.error(-32602)
    peer.prompt("unknown")
    peer.error(-32602)
    peer.send(id=5, method="unsupported")
    peer.error(-32601)
    assert not peer.service.turns


def test_load_replays_text_and_tools_then_resumes(peer: Peer) -> None:
    peer.initialize()
    peer.send(id=1, method="session/list")
    assert peer.read() == {
        "id": 1,
        "result": {"sessions": [{"sessionId": "old", "title": "历史", "cwd": peer.service.cwd}]},
    }
    peer.send(id=2, method="session/load", params={"sessionId": "old", "cwd": peer.service.cwd})
    assert peer.update("old")["sessionUpdate"] == "user_message_chunk"
    assert peer.update("old")["content"] == {"type": "text", "text": "开始"}
    assert peer.update("old")["toolCallId"] == "a"
    assert peer.update("old")["status"] == "failed"
    assert peer.read() == {"id": 2, "result": {}}
    peer.prompt("old")
    peer.service.stream.put(Event("message_update", {"delta": "来自旧会话"}))
    assert peer.update("old")["content"] == {"type": "text", "text": "来自旧会话"}
    peer.service.stream.put(Event("done", {"cancelled": False}))
    assert peer.read() == {"id": 2, "result": {"stopReason": "end_turn"}}
    assert peer.service.turns == [("old", "hello\n世界")]


def permission(peer: Peer) -> JsonValue:
    peer.new()
    peer.prompt()
    peer.service.stream.put(
        Event("tool_start", {"id": "t", "name": "write", "args": {"path": "x"}})
    )
    assert peer.update()["sessionUpdate"] == "tool_call"
    peer.service.stream.put(
        Event(
            "interaction",
            {"kind": "approval", "request_id": "r", "tool": "write", "arguments": {"path": "x"}},
        )
    )
    msg = peer.read()
    assert msg["method"] == "session/request_permission"
    params = msg["params"]
    assert isinstance(params, dict) and params["toolCall"] == {
        "toolCallId": "t",
        "title": "write",
        "rawInput": {"path": "x"},
    }
    return msg["id"]


@pytest.mark.parametrize(
    "option,action", [("allow_once", "allow_once"), ("reject_once", "deny"), ("invalid", "deny")]
)
def test_approval_consumed_once(peer: Peer, option: str, action: str) -> None:
    ident = permission(peer)
    for key in ("stale", ident, ident):
        peer.send(id=key, result={"outcome": {"outcome": "selected", "optionId": option}})
    assert peer.update()["status"] == ("completed" if action == "allow_once" else "failed")
    assert peer.read() == {"id": 2, "result": {"stopReason": "end_turn"}}
    assert peer.service.replies == [("s1", "r", action)]


def test_cancel_interrupts_pending_tool_and_ignores_late_approval(peer: Peer) -> None:
    ident = permission(peer)
    peer.send(method="session/cancel", params={"sessionId": "other"})
    peer.prompt()
    peer.error(-32000)
    peer.send(method="session/cancel", params={"sessionId": "s1"})
    peer.send(id=ident, result={"outcome": {"outcome": "selected", "optionId": "allow_once"}})
    assert peer.read() == {"id": 2, "result": {"stopReason": "cancelled"}}
    assert peer.service.cancelled == [("s1", "turn")]
    assert peer.service.replies == []


def test_cancel_failure_can_be_retried(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    permission(peer)
    with monkeypatch.context() as patch:
        patch.setattr(peer.service, "cancel", Mock(side_effect=ClientError("服务未响应")))
        peer.send(method="session/cancel", params={"sessionId": "s1"})
        assert "服务未响应" in str(peer.update())
    peer.send(method="session/cancel", params={"sessionId": "s1"})
    assert peer.read() == {"id": 2, "result": {"stopReason": "cancelled"}}


def test_stream_failure_returns_error_and_allows_next_prompt(peer: Peer) -> None:
    peer.new()
    peer.prompt()
    peer.service.stream.put(ClientError("断线"))
    peer.error(-32000)
    peer.prompt()
    peer.service.stream.put(Event("run_error", {"message": "TPM"}))
    peer.error(-32000)
