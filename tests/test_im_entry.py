"""`tao im` 入口端到端与 CLI 测试."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from agent.permissions import ConfirmationUnavailable
from agent.session import JsonlBackend, SessionStore
from ai.message import (
    AssistantMessage,
    JsonValue,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers import FauxStep, FauxStream, ProviderError
from ai.stream import RunIssue, StreamChunk, StreamFn, StreamRequest, TextDelta
from ai.tool import ToolResult, make_result
from app.host import AgentHost
from app.im.dispatcher import dispatcher_session_key
from app.im.entry import ImEntry, ImEntryOptions, build_im_entry, run_im
from app.im.lark.http import HttpRequest, HttpResponse
from app.im.lark.proto import Frame, FrameType, encode_frame


class Clock:
    def __init__(self) -> None:
        self.value = 1_700_000_000_000

    def __call__(self) -> int:
        return self.value


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.queue: asyncio.Queue[bytes | Exception] = asyncio.Queue()
        self.closed = False

    async def send(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(data)

    async def recv(self) -> bytes:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(ConnectionError("closed"))

    def push(self, data: bytes) -> None:
        self.queue.put_nowait(data)


class FakeConnector:
    def __init__(self) -> None:
        self.sockets: list[FakeSocket] = []
        self.urls: list[str] = []

    async def connect(self, url: str) -> FakeSocket:
        self.urls.append(url)
        socket = FakeSocket()
        self.sockets.append(socket)
        return socket


def json_response(payload: JsonValue, status: int = 200) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={"content-type": "application/json"},
        body=json.dumps(payload, ensure_ascii=False).encode(),
    )


class EntryHttp:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self._messages = 0

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        url = request.url
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return json_response({"code": 0, "tenant_access_token": "token-1", "expire": 7200})
        if url.endswith("/bot/v3/info"):
            return json_response({"code": 0, "bot": {"open_id": "ou_bot", "app_name": "TAO"}})
        if url.endswith("/callback/ws/endpoint"):
            return json_response(
                {
                    "code": 0,
                    "data": {
                        "URL": "wss://example.test/ws?service_id=7&device_id=d",
                        "ClientConfig": {"PingInterval": 120},
                    },
                }
            )
        if "/im/v1/messages" in url:
            if request.method == "POST":
                self._messages += 1
                return json_response(
                    {
                        "code": 0,
                        "data": {
                            "message_id": f"om_{self._messages}",
                            "chat_id": "oc_1",
                            "create_time": "1700000000000",
                        },
                    }
                )
            return json_response({"code": 0})
        raise AssertionError(f"unexpected request {request.method} {url}")

    def message_posts(self) -> list[dict[str, JsonValue]]:
        result: list[dict[str, JsonValue]] = []
        for request in self.requests:
            if "/im/v1/messages" not in request.url or request.method != "POST":
                continue
            parsed = cast(object, json.loads(request.body or b"{}"))
            if isinstance(parsed, dict):
                result.append(cast(dict[str, JsonValue], parsed))
        return result

    def cards(self) -> list[dict[str, JsonValue]]:
        cards: list[dict[str, JsonValue]] = []
        for request in self.requests:
            if "/im/v1/messages" not in request.url or not request.body:
                continue
            parsed = cast(object, json.loads(request.body))
            if not isinstance(parsed, dict):
                continue
            raw = cast(dict[str, JsonValue], parsed).get("content")
            if not isinstance(raw, str):
                continue
            try:
                content = cast(object, json.loads(raw))
            except json.JSONDecodeError:
                continue
            if isinstance(content, dict):
                card = cast(dict[str, JsonValue], content)
                if card.get("schema") == "2.0":
                    cards.append(card)
        return cards

    def sent_text(self) -> str:
        texts: list[str] = []
        for request in self.requests:
            if not request.body:
                continue
            try:
                body_raw = cast(object, json.loads(request.body))
            except json.JSONDecodeError:
                continue
            if not isinstance(body_raw, dict):
                continue
            body = cast(dict[str, JsonValue], body_raw)
            content = body.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, dict):
                texts.append(json.dumps(content, ensure_ascii=False))
        return "\n".join(texts)


def event_frame(
    *,
    message_id: str = "om_1",
    event_id: str = "ev_1",
    text: str = "请回复",
    sender: str = "ou_user",
    chat_id: str = "oc_1",
) -> bytes:
    envelope: dict[str, JsonValue] = {
        "schema": "2.0",
        "header": {
            "event_type": "im.message.receive_v1",
            "event_id": event_id,
            "app_id": "cli_a",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": sender},
                "sender_type": "user",
            },
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "create_time": "1700000000000",
            },
        },
    }
    return data_frame(event_id, envelope)


def data_frame(event_id: str, envelope: dict[str, JsonValue]) -> bytes:
    return encode_frame(
        Frame(
            seq_id=1,
            service=7,
            method=int(FrameType.data),
            headers=(
                ("type", "event"),
                ("message_id", f"frame-{event_id}"),
                ("sum", "1"),
                ("seq", "0"),
            ),
            payload=json.dumps(envelope, ensure_ascii=False).encode(),
        )
    )


def control_frame(kind: str) -> bytes:
    return encode_frame(
        Frame(
            service=7,
            method=int(FrameType.control),
            headers=(("type", kind),),
        )
    )


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.005)


def write_config(tmp_path: Path) -> Path:
    path = tmp_path / ".tao" / "im" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "lark": {"app_id": "cli_a", "app_secret": "secret"},
                "source": {
                    "users": ["ou_user", "ou_other"],
                    "dispatch": {
                        "agent_preset": "default",
                        "provider": "faux",
                        "model": "faux-1",
                        "cwd": str(tmp_path),
                        "output": "lark",
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def make_options(tmp_path: Path) -> ImEntryOptions:
    return ImEntryOptions(
        config_path=write_config(tmp_path),
        provider="faux",
        model="faux-1",
        agent="default",
        cwd=str(tmp_path),
        approval="read-only",
        skills=(),
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )


def test_entry_end_to_end_message_reply_commands_and_stop(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        calls = [0]

        def factory(_provider: str, _model: str) -> StreamFn:
            calls[0] += 1
            return cast(
                StreamFn,
                FauxStream([FauxStep(thinking="先想一想", text="你好,这是回复")]),
            )

        entry = build_im_entry(
            make_options(tmp_path),
            stream_factory=factory,
            http=http,
            connector=connector,
        )
        await entry.start()
        assert entry.started
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(control_frame("pong"))
        socket.push(event_frame())
        await wait_until(
            lambda: "你好,这是回复" in http.sent_text(),
            timeout=3.0,
        )
        record = entry.im_host.sessions.get(dispatcher_session_key("default", "lark:cli_a|oc_1"))
        assert record is not None
        assert record.chat == "lark:cli_a|oc_1"
        session_files = list((tmp_path / "sessions").rglob(f"{record.session_id}.jsonl"))
        assert session_files
        acks = [
            frame
            for frame in (decode_frame_safe(raw) for raw in socket.sent)
            if frame is not None and frame.method == int(FrameType.data)
        ]
        assert acks
        assert json.loads(acks[0].payload) == {"code": 200}

        def activity_done() -> bool:
            activity = entry.im_host.activity.current(record.session_id)
            return activity is not None and activity.status == "done"

        await wait_until(activity_done)

        def has_thinking_panel(value: object) -> bool:
            if isinstance(value, list):
                return any(has_thinking_panel(item) for item in cast(list[object], value))
            if not isinstance(value, dict):
                return False
            mapping = cast(dict[str, object], value)
            if mapping.get("tag") == "collapsible_panel":
                header = cast(dict[str, object], mapping.get("header", {}))
                title = cast(dict[str, object], header.get("title", {}))
                content = title.get("content")
                if isinstance(content, str) and "思考过程" in content:
                    return True
            return any(has_thinking_panel(item) for item in mapping.values())

        def has_activity_card(card: dict[str, JsonValue]) -> bool:
            body = cast(dict[str, JsonValue], card["body"])
            elements = cast(list[JsonValue], body["elements"])
            has_answer = any(
                isinstance(element, dict)
                and element.get("tag") == "markdown"
                and "你好,这是回复" in str(element.get("content", ""))
                for element in elements
            )
            return has_thinking_panel(elements) and has_answer

        await wait_until(lambda: any(has_activity_card(card) for card in http.cards()))

        # /status 命令不进入模型, 直接回复会话状态.
        socket.push(
            event_frame(
                message_id="om_status",
                event_id="ev_status",
                text="/status",
            )
        )
        await wait_until(lambda: "会话:" in http.sent_text())
        assert record.session_id in http.sent_text()
        assert calls[0] == 1

        # /new 重置代际.
        socket.push(event_frame(message_id="om_new", event_id="ev_new", text="/new"))
        await wait_until(lambda: "已开始新会话。" in http.sent_text())
        updated = entry.im_host.sessions.get(dispatcher_session_key("default", "lark:cli_a|oc_1"))
        assert updated is not None
        assert updated.generation == 1
        assert updated.session_id != record.session_id

        await entry.stop()
        assert not entry.started
        assert socket.closed
        await entry.stop()

    asyncio.run(scenario())


def decode_frame_safe(data: bytes) -> Frame | None:
    from app.im.lark.proto import decode_frame

    try:
        return decode_frame(data)
    except ValueError:
        return None


def test_leader_progress_card_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent import lead_notice

    monkeypatch.setattr(lead_notice, "_PROGRESS_INTERVAL", 0)

    class ProgressHttp(EntryHttp):
        next_error = 0

        async def send(self, request: HttpRequest) -> HttpResponse:
            if request.method == "PATCH" and self.next_error:
                error, self.next_error = self.next_error, 0
                return json_response({"code": error, "msg": "patch failed"})
            return await super().send(request)

    async def scenario() -> None:
        options = replace(make_options(tmp_path), approval="allow")
        assert options.config_path
        config = json.loads(options.config_path.read_text(encoding="utf-8"))
        config["source"]["lead_users"] = ["ou_user"]
        config["host"] = {"retry_interval_ms": 25}
        options.config_path.write_text(json.dumps(config), encoding="utf-8")
        steps = [FauxStep(text="已就绪")]
        for key, kind in enumerate(("progress", "progress", "progress", "final")):
            notice = ToolCall(
                id=f"notice{key}",
                name="lead_notify",
                arguments={"kind": kind, "goal": "release", "key": f"stage{key}"},
            )
            steps.extend(
                [
                    FauxStep(text="成员内部记录"),
                    FauxStep(tool_calls=(notice,), stop_reason="toolUse"),
                    FauxStep(text=f"发布阶段{key}"),
                ]
            )
        http = ProgressHttp()
        connector = FakeConnector()
        stream = FauxStream(steps)
        entry = build_im_entry(
            options,
            stream_factory=lambda _p, _m: cast(StreamFn, stream),
            http=http,
            connector=connector,
        )
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            socket = connector.sockets[0]
            socket.push(event_frame(text="准备"))
            await wait_until(lambda: "已就绪" in http.sent_text())
            socket.push(event_frame(message_id="om_promote", event_id="ev_p", text="/lead promote"))
            await wait_until(lambda: "已升格" in http.sent_text())
            socket.push(
                event_frame(message_id="om_mode", event_id="ev_m", text="/lead notify standard")
            )
            await wait_until(lambda: "领队通知为标准" in http.sent_text())
            store = entry.agent_host.lead_service.store
            leader = store.leader_id
            assert leader
            start = len(http.message_posts())
            for key, error in enumerate((0, 230020, 230075, 0)):
                http.next_error = error
                store.command(
                    leader, {"action": "assign", "task_id": f"step{key}", "title": "发布"}
                )
                await wait_until(lambda key=key: f"发布阶段{key}" in http.sent_text(), timeout=5)
                await wait_until(lambda: not store.pending_im_reply())
                if key == 0:
                    pause = prompt_button(http, "发布阶段0", "暂停派工")
                    status = prompt_button(http, "发布阶段0", "查看详情")
                    assert pause and status
                    socket.push(click_frame("other", *pause, "oc_1", user="ou_other"))
                    assert await toast(socket, "other") == "warning"
                    socket.push(click_frame("wrong", *pause, "oc_2"))
                    assert await toast(socket, "wrong") == "warning"
                    assert not store.snapshot()["paused"]
                    socket.push(click_frame("pause", *pause, "oc_1"))
                    assert await toast(socket, "pause") == "success"
                    assert store.snapshot()["paused"]
                    socket.push(click_frame("details", *status, "oc_1"))
                    assert await toast(socket, "details") == "success"
                    assert "step0" in http.sent_text()
                    store.command(leader, {"action": "resume"})
            posts = http.message_posts()[start:]
            assert len(posts) == 4
            assert "发布阶段0" in str(posts[0]["content"])
            assert "step0" in str(posts[1]["content"])
            assert "发布阶段2" in str(posts[2]["content"])
            assert "发布阶段3" in str(posts[3]["content"])
            expired = prompt_button(http, "发布阶段2", "暂停派工")
            assert expired
            socket.push(click_frame("expired", *expired, "oc_1"))
            assert await toast(socket, "expired") == "warning"
            assert not store.snapshot()["paused"]
            patches = [
                r
                for r in http.requests
                if r.method == "PATCH"
                and ("发布阶段".encode() in (r.body or b"") or "已结束".encode() in (r.body or b""))
            ]
            assert len(patches) == 2
            assert patches[0].url != patches[1].url
            assert "发布阶段1".encode() in (patches[0].body or b"")
            assert "已结束".encode() in (patches[1].body or b"")
            assert "成员内部记录" not in http.sent_text()
        finally:
            await entry.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("owner", ["im", "web", "web_live", "revoked", "retry"])
@pytest.mark.parametrize("disconnect", [False, True], ids=["reply", "disconnect"])
def test_im_leader_receives_background_reply(tmp_path: Path, owner: str, disconnect: bool) -> None:
    from app.web import ServeOptions
    from app.web.server import build_app

    expected = "模型服务连接中断" if disconnect else "领队最终答复"

    class LeaderHttp(EntryHttp):
        attempts: list[dict[str, JsonValue]]

        def __init__(self) -> None:
            super().__init__()
            self.attempts = []

        async def send(self, request: HttpRequest) -> HttpResponse:
            if expected.encode() in (request.body or b""):
                self.attempts.append(json.loads(request.body or b"{}"))
                if owner == "retry" and len(self.attempts) == 1:
                    return json_response({"code": 230020, "msg": "rate limited"})
            return await super().send(request)

    async def scenario() -> None:
        http = LeaderHttp()
        connector = FakeConnector()
        options = replace(make_options(tmp_path), approval="allow")
        assert options.config_path
        config = json.loads(options.config_path.read_text(encoding="utf-8"))
        config["source"]["lead_users"] = ["ou_user"]
        config["host"] = {"retry_interval_ms": 25}
        options.config_path.write_text(json.dumps(config), encoding="utf-8")
        assign = ToolCall(
            id="job", name="lead_assign", arguments={"task_id": "check", "title": "检查配置"}
        )

        class LeaderStream(FauxStream):
            def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
                if disconnect and len(self.requests) >= 3:
                    self.requests.append(request)
                    if owner != "im":
                        yield TextDelta(text="未完成的草稿")
                    raise ProviderError(
                        "供应商内部错误",
                        issue=RunIssue(
                            phase="failed",
                            code="TRANSPORT",
                            message="模型服务连接中断: 供应商内部错误",
                            attempt=3,
                            max_retries=3,
                        ),
                    )
                yield from super().__call__(request)

        stream = LeaderStream(
            [
                FauxStep(text="已就绪"),
                FauxStep(tool_calls=(assign,), stop_reason="toolUse"),
                FauxStep(text="已派工"),
                FauxStep(text="成员内部记录"),
                FauxStep(text="领队最终答复"),
            ]
        )

        def build() -> ImEntry:
            return build_im_entry(
                options,
                stream_factory=lambda _p, _m: cast(StreamFn, stream),
                http=http,
                connector=connector,
            )

        entry = build()
        await entry.start()
        web = None
        try:
            await wait_until(lambda: bool(connector.sockets))
            socket = connector.sockets[0]
            socket.push(event_frame(text="准备"))
            await wait_until(lambda: "已就绪" in http.sent_text())
            socket.push(event_frame(message_id="om_promote", event_id="ev_p", text="/lead promote"))
            await wait_until(lambda: "已升格" in http.sent_text())
            store = entry.agent_host.lead_service.store
            leader = store.leader_id
            assert leader
            store.command(leader, {"action": "pause"})
            socket.push(event_frame(message_id="om_job", event_id="ev_j", text="检查配置"))
            await wait_until(lambda: "已派工" in http.sent_text())
            if owner in ("web", "web_live", "revoked"):
                await entry.stop()
                web = build_app(
                    ServeOptions(
                        provider="faux",
                        model="faux-1",
                        cwd=str(tmp_path),
                        session_backend=options.session_backend,
                    ),
                    stream=stream,
                )
                if owner == "web_live":
                    await wait_until(lambda: web._lead._owner.is_locked)
                    entry = build()
                    await entry.start()
            store.command(leader, {"action": "resume"})
            event = "领队处理消息失败" if disconnect else "领队已处理消息"
            await wait_until(lambda: event in str(store.snapshot()["events"]), timeout=5)
            path = Path(str(store.snapshot()["leader_path"]))
            log = SessionStore(path, cwd=str(tmp_path), backend=entry.agent_host.session_backend)
            assert expected in str(log.history_messages())
            if owner in ("web", "revoked"):
                assert store.pending_im_reply()
                if owner == "revoked":
                    config["source"]["lead_users"] = ["ou_other"]
                    options.config_path.write_text(json.dumps(config), encoding="utf-8")
                entry = build()
                await entry.start()
            if owner == "revoked":
                await wait_until(lambda: len(connector.sockets) == 2)
                connector.sockets[-1].push(
                    event_frame(message_id="om_status", event_id="ev_s", text="/lead status")
                )
                await wait_until(lambda: "没有领队权限" in http.sent_text())
                assert not http.attempts
                return
            await wait_until(lambda: expected in http.sent_text(), timeout=3)
            await wait_until(lambda: store.pending_im_reply() is None)
            assert len(http.attempts) == (2 if owner == "retry" else 1)
            assert http.attempts[0]["receive_id"] == "oc_1"
            assert http.attempts[0]["uuid"] == http.attempts[-1]["uuid"]
            assert 0 < len(str(http.attempts[0]["uuid"])) <= 50
            assert http.sent_text().count(expected) == 1
            if disconnect:
                assert "已重试 3 次" in http.sent_text()
                assert "继续" in http.sent_text()
                assert "未完成的草稿" not in http.sent_text()
                assert "供应商内部错误" not in http.sent_text()
            assert "成员内部记录" not in http.sent_text()
            if owner == "web_live":
                assert web
                events = web.events
                cursor = events.latest_id
                connector.sockets[-1].push(
                    event_frame(message_id="om_ungroup", event_id="ev_u", text="/lead ungroup")
                )
                await wait_until(lambda: "归纳" in http.sent_text())
                await wait_until(lambda: any(e.type == "lead" for e in events.events_since(cursor)))
                assert web.lead_status()["group_completed"] is False
            assert len(stream.requests) == 5
        finally:
            await entry.stop()
            if web:
                web.close()

    asyncio.run(scenario())


def test_im_only_schedule_defaults_to_current_chat(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        args: dict[str, JsonValue] = {
            "title": "巡检",
            "prompt": "检查部署",
            "timing": {"kind": "every", "every_seconds": 60},
        }
        calls = (
            ToolCall(id="default", name="schedule_create", arguments=args),
            ToolCall(
                id="explicit",
                name="schedule_create",
                arguments={**args, "title": "单独执行", "target": {"kind": "new_once"}},
            ),
        )
        stream = FauxStream(
            [
                FauxStep(tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="已设置"),
                FauxStep(text="巡检完成"),
            ]
        )
        entry = build_im_entry(
            replace(make_options(tmp_path), approval="allow"),
            stream_factory=lambda _p, _m: cast(StreamFn, stream),
            http=http,
            connector=connector,
        )
        schedule = entry.agent_host.schedule
        now = datetime.now(UTC)
        schedule._now = lambda: now
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            connector.sockets[0].push(event_frame(text="每分钟巡检"))
            await wait_until(lambda: "已设置" in http.sent_text())
            key = dispatcher_session_key("default", "lark:cli_a|oc_1")
            record = entry.im_host.sessions.get(key)
            assert record is not None
            tasks = {t.title: t for t in schedule.list()}
            assert tasks["单独执行"].target.kind == "new_once"
            task = tasks["巡检"]
            assert task.target.kind == "session"
            assert task.target.session_id == record.session_id.removeprefix("im-")
            before = len(http.requests)
            now += timedelta(seconds=61)
            await wait_until(lambda: "巡检完成" in http.sent_text(), timeout=4)
            assert schedule.get(task.id).scheduled_dt > now
            assert any(r.url.endswith("/om_1/reply") for r in http.requests[before:])
        finally:
            await entry.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["live", "restart", "legacy"])
def test_entry_delivers_scheduled_reminder_to_original_chat(tmp_path: Path, mode: str) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        call = ToolCall(
            id="schedule-1",
            name="schedule_create",
            arguments={
                "title": "提醒",
                "prompt": "检查部署",
                "timing": {"kind": "after", "after_seconds": 1},
                "target": {"kind": "session"},
            },
        )
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="已设置"),
                FauxStep(text="收到其他消息"),
                FauxStep(text="部署检查完成"),
            ]
        )
        options = replace(make_options(tmp_path), approval="allow")
        now = datetime.now(UTC)

        def factory(_provider: str, _model: str) -> StreamFn:
            return cast(StreamFn, stream)

        def build() -> ImEntry:
            entry = build_im_entry(options, stream_factory=factory, http=http, connector=connector)
            entry.agent_host.schedule._now = lambda: now
            return entry

        entry = build()
        web = AgentHost(
            profile=entry.agent_host.profile,
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            session_backend=entry.agent_host.session_backend,
            stream_factory=lambda _p, _m: cast(StreamFn, FauxStream([FauxStep(text="普通任务")])),
        )
        web.schedule._now = lambda: now
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))

            def legacy_result(content: str, **_: object) -> ToolResult:
                # 旧版只有工具结果正文和 IM 投递收据。
                return make_result(content)

            legacy = patch("agent.schedule.tools.make_result", legacy_result)
            with legacy if mode == "legacy" else nullcontext():
                connector.sockets[0].push(event_frame(text="稍后检查部署"))
                await wait_until(lambda: "已设置" in http.sent_text())
            [task] = web.schedule.list()
            assert task.status == "active"
            connector.sockets[0].push(
                event_frame(message_id="later", event_id="ev_later", sender="ou_other")
            )
            await wait_until(lambda: "收到其他消息" in http.sent_text())
            if mode != "live":
                await entry.stop()
            other = web.schedule.create(
                title="普通任务", prompt="检查", timing={"kind": "after", "after_seconds": 2}
            )
            web.schedule._now = lambda: now + timedelta(seconds=3)
            assert await web.schedule.process_due(web._deliver_schedule)
            assert web.schedule.get(other.id).status == "ended"
            assert web.schedule.get(task.id).status == "active"
            now += timedelta(seconds=3)
            if mode != "live":
                entry = build()
                await entry.start()
            await wait_until(lambda: "部署检查完成" in http.sent_text(), timeout=4)
            assert len(stream.requests) == 4
            users = [m for m in stream.requests[-1].messages if isinstance(m, UserMessage)]
            assert "稍后检查部署" in users[0].original_text
            assert "[SCHEDULE REMINDER]" in users[-1].original_text
            assert "检查部署" in users[-1].original_text
            replies = [r.url for r in http.requests if r.url.endswith("/reply")]
            assert replies[-1].endswith("/om_1/reply")
            done = web.schedule.get(task.id)
            assert done.status == "ended"
            assert done.last_delivery is not None
            path = Path(str(done.last_delivery["session_path"]))
            assert path.name == f"im-{task.target.session_id}.jsonl"
        finally:
            await entry.stop()

    asyncio.run(scenario())


def test_entry_checks_source_users_before_sending_prompt(tmp_path: Path) -> None:
    async def scenario() -> None:
        entry = build_im_entry(
            make_options(tmp_path),
            stream_factory=lambda _provider, _model: cast(StreamFn, FauxStream([])),
            http=EntryHttp(),
            connector=FakeConnector(),
        )
        token = entry.interaction.bind("lark:cli_a|oc_1", None, user_id="ou_outside")
        try:
            with pytest.raises(ConfirmationUnavailable):
                await asyncio.wait_for(entry.interaction.confirm("bash", {}), timeout=1)
        finally:
            entry.interaction.reset(token)
            await entry.stop()

    asyncio.run(scenario())


def test_entry_never_replays_another_chat_to_model(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        stream = FauxStream([FauxStep(text="reply_one"), FauxStep(text="reply_two")])
        entry = build_im_entry(
            make_options(tmp_path),
            stream_factory=lambda _provider, _model: cast(StreamFn, stream),
            http=http,
            connector=connector,
        )
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            socket = connector.sockets[0]
            for name, sender in (("one", "ou_user"), ("two", "ou_other")):
                socket.push(
                    event_frame(
                        message_id=f"om_{name}",
                        event_id=f"ev_{name}",
                        sender=sender,
                        text=f"test_{name}",
                        chat_id=f"oc_{name}",
                    )
                )
                await wait_until(lambda name=name: f"reply_{name}" in http.sent_text(), timeout=3)
            assert len(stream.requests) == 2
            second_inputs = [
                m.original_text for m in stream.requests[1].messages if isinstance(m, UserMessage)
            ]
            assert len(second_inputs) == 1
            assert "test_two" in second_inputs[0]
            assert "test_one" not in str(stream.requests[1].messages)
        finally:
            await entry.stop()

    asyncio.run(scenario())


def prompt_button(http: EntryHttp, question: str, label: str) -> tuple[str, JsonValue] | None:
    for index, post in enumerate(http.message_posts(), 1):
        raw = post["content"]
        if not isinstance(raw, str) or question not in raw:
            continue
        card = json.loads(raw)
        for element in card["body"]["elements"]:
            if element["tag"] == "button" and element["text"]["content"] == label:
                return f"om_{index}", element["behaviors"][0]["value"]
    return None


def click_frame(
    event_id: str,
    message_id: str,
    value: JsonValue,
    chat: str | None,
    *,
    user: str = "ou_user",
    form: JsonValue = None,
) -> bytes:
    context: dict[str, JsonValue] = {"open_message_id": message_id}
    if chat is not None:
        context["open_chat_id"] = chat
    return data_frame(
        event_id,
        {
            "schema": "2.0",
            "header": {
                "event_type": "card.action.trigger",
                "event_id": event_id,
                "app_id": "cli_a",
            },
            "event": {
                "host": "im_message",
                "context": context,
                "operator": {"open_id": user},
                "action": {"tag": "button", "value": value, "form_value": form},
            },
        },
    )


async def toast(socket: FakeSocket, key: str) -> str:
    async with asyncio.timeout(2):
        while True:
            for raw in socket.sent:
                ack = decode_frame_safe(raw)
                if ack and ack.header_dict().get("message_id") == f"frame-{key}":
                    response = json.loads(base64.b64decode(json.loads(ack.payload)["data"]))
                    return response["toast"]["type"]
            await asyncio.sleep(0.005)


def menu_frame(event_id: str, key: str, user: str = "ou_user") -> bytes:
    return data_frame(
        event_id,
        {
            "schema": "2.0",
            "header": {
                "event_type": "application.bot.menu_v6",
                "event_id": event_id,
                "app_id": "cli_a",
            },
            "event": {
                "operator": {"operator_id": {"open_id": user}},
                "event_key": key,
                "timestamp": 1700000000000,
            },
        },
    )


def test_lark_menu_compacts_original_chat_after_restart(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        options = make_options(tmp_path)
        stream = FauxStream([FauxStep(text=text) for text in ("初次回答", "第二次回答", "摘要")])

        def build() -> ImEntry:
            return build_im_entry(
                options,
                stream_factory=lambda _p, _m: cast(StreamFn, stream),
                http=http,
                connector=connector,
            )

        entry = build()
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            socket = connector.sockets[0]
            socket.push(control_frame("pong"))
            socket.push(event_frame(text="旧" * 500))
            await wait_until(lambda: "初次回答" in http.sent_text())
            socket.push(event_frame(event_id="next", message_id="om_next", text="近期"))
            await wait_until(lambda: "第二次回答" in http.sent_text())
        finally:
            await entry.stop()

        entry = build()
        await entry.start()
        try:
            await wait_until(lambda: len(connector.sockets) == 2)
            socket = connector.sockets[-1]
            socket.push(control_frame("pong"))
            socket.push(menu_frame("compress", "compact"))
            await wait_until(lambda: "已生成模型摘要" in http.sent_text())
            record = entry.im_host.sessions.get(
                dispatcher_session_key("default", "lark:cli_a|oc_1")
            )
            assert record is not None
            backend = entry.agent_host.session_backend
            store = SessionStore(
                backend.directory / f"{record.session_id}.jsonl",
                cwd=str(tmp_path),
                backend=backend,
            )
            assert len(store.history().marks) == 1
            socket.push(menu_frame("idle", "steer"))
            await wait_until(lambda: "请直接发送消息" in http.sent_text())
            assert len(stream.requests) == 3
        finally:
            await entry.stop()

    asyncio.run(scenario())


def test_lark_menu_controls_running_private_chat(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        stream = FauxStream(
            [
                FauxStep(
                    tool_calls=(
                        ToolCall(
                            id=f"ask_{i}",
                            name="ask_user",
                            arguments={
                                "question": f"问题{i}",
                                "options": ["蓝色", "黄色"],
                                "recommended": "蓝色",
                            },
                        ),
                    ),
                    stop_reason="toolUse",
                )
                for i in range(2)
            ]
        )
        entry = build_im_entry(
            make_options(tmp_path),
            stream_factory=lambda _p, _m: cast(StreamFn, stream),
            http=http,
            connector=connector,
        )
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            socket = connector.sockets[0]
            socket.push(control_frame("pong"))
            socket.push(event_frame())
            await wait_until(lambda: prompt_button(http, "问题0", "蓝色") is not None)
            socket.push(menu_frame("foreign", "stop", "ou_other"))
            socket.push(menu_frame("unknown", "new"))
            socket.push(menu_frame("compact", "compact"))
            socket.push(menu_frame("compact", "compact"))
            await wait_until(lambda: "请稍后再压缩" in http.sent_text())
            assert http.message_posts()[-1]["receive_id"] == "oc_1"
            socket.push(menu_frame("steer", "steer"))
            await wait_until(lambda: "tao_steer" in http.sent_text())
            posts = http.message_posts()
            card = json.loads(str(posts[-1]["content"]))
            form = card["body"]["elements"][0]
            field, button = form["elements"]
            assert form["tag"] == "form" and field["tag"] == "input"
            assert button["form_action_type"] == "submit"
            value = button["behaviors"][0]["value"]
            mid = f"om_{len(posts)}"

            async def submit(key: str, text: str, user: str = "ou_user", chat: str = "oc_1") -> str:
                socket.push(
                    click_frame(key, mid, value, chat, user=user, form={field["name"]: text})
                )
                return await toast(socket, key)

            assert await submit("wrong", "错误", user="ou_other") == "warning"
            assert await submit("elsewhere", "跨聊天", chat="oc_2") == "warning"
            assert await submit("empty", " ") == "warning"
            assert await submit("send", "先检查日志") == "success"
            assert await submit("again", "重复") == "warning"
            assert len(stream.requests) == 1
            socket.push(event_frame(message_id="om_answer", event_id="answer", text="蓝色"))
            await wait_until(lambda: prompt_button(http, "问题1", "蓝色") is not None)
            messages = stream.requests[1].messages
            assert "先检查日志" in str(messages[-1])
            assert any(
                isinstance(m, ToolResultMessage)
                and m.details == {"status": "answered", "answer": "蓝色"}
                for m in messages
            )
            socket.push(menu_frame("stop", "stop"))
            await wait_until(lambda: "已停止当前轮次" in http.sent_text())
            assert http.sent_text().count("请稍后再压缩") == 1
            assert "已开始新会话" not in http.sent_text()
            assert len(stream.requests) == 2
        finally:
            await entry.stop()

    asyncio.run(scenario())


def test_card_answer_resumes_only_the_original_im_session(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        streams: list[FauxStream] = []

        def factory(_provider: str, _model: str) -> StreamFn:
            name = ("one", "two")[len(streams)]
            call = ToolCall(
                id=f"ask_{name}",
                name="ask_user",
                arguments={
                    "question": f"颜色_{name}",
                    "options": ["蓝色", "黄色"],
                    "recommended": "蓝色",
                },
            )
            stream = FauxStream(
                [
                    FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                    FauxStep(text=f"继续完成_{name}"),
                ]
            )
            streams.append(stream)
            return cast(StreamFn, stream)

        entry = build_im_entry(
            make_options(tmp_path), stream_factory=factory, http=http, connector=connector
        )
        await entry.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            socket = connector.sockets[0]
            socket.push(control_frame("pong"))
            buttons: list[tuple[str, JsonValue]] = []
            for name, label in (("one", "黄色"), ("two", "蓝色")):
                socket.push(
                    event_frame(
                        message_id=f"start_{name}",
                        event_id=f"ev_{name}",
                        text=f"任务_{name}",
                        chat_id=f"oc_{name}",
                    )
                )
                await wait_until(
                    lambda name=name, label=label: (
                        prompt_button(http, f"颜色_{name}", label) is not None
                    )
                )
                button = prompt_button(http, f"颜色_{name}", label)
                assert button is not None
                buttons.append(button)
            assert [len(s.requests) for s in streams] == [1, 1]

            async def click(key: str, mid: str, value: JsonValue, chat: str | None) -> str:
                socket.push(click_frame(key, mid, value, chat))
                return await toast(socket, key)

            assert await click("wrong-chat", *buttons[0], "oc_two") == "warning"
            assert await click("wrong-card", buttons[1][0], buttons[0][1], None) == "warning"
            assert await click("mismatch", buttons[1][0], buttons[0][1], "oc_one") == "warning"
            for i, name, answer, chat in ((1, "two", "蓝色", "oc_two"), (0, "one", "黄色", None)):
                assert await click(name, *buttons[i], chat) == "info"
                assert await click(f"repeat_{name}", *buttons[i], chat) == "warning"
                stream = streams[i]
                await wait_until(lambda stream=stream: len(stream.requests) == 2)
                if i == 1:
                    assert len(streams[0].requests) == 1
                messages = stream.requests[1].messages
                users = [m for m in messages if isinstance(m, UserMessage)]
                assert len(users) == 1 and f"任务_{name}" in str(users[0].original_text)
                (result,) = [m for m in messages if isinstance(m, ToolResultMessage)]
                assert result.tool_call_id == f"ask_{name}" and not result.is_error
                assert result.details == {"status": "answered", "answer": answer}
                assert result.content == [TextContent(text=f"User answer: {answer}")]
                record = entry.im_host.sessions.get(
                    dispatcher_session_key("default", f"lark:cli_a|oc_{name}")
                )
                assert record is not None
                agent = entry.agents.live(record.session_id)
                assert agent is not None
                await asyncio.wait_for(agent.when_idle(), timeout=3)
                backend = entry.agent_host.session_backend
                stored = SessionStore(
                    backend.directory / f"{record.session_id}.jsonl",
                    cwd=str(tmp_path),
                    backend=backend,
                ).messages()
                assert [m for m in stored if isinstance(m, ToolResultMessage)] == [result]
                last = stored[-1]
                assert isinstance(last, AssistantMessage)
                assert last.content == [TextContent(text=f"继续完成_{name}")]
                posts = [
                    r for r in http.requests if r.method == "POST" and "/im/v1/messages/" in r.url
                ]
                replies = [
                    (n, r) for n, r in enumerate(posts, 1) if r.url.endswith(f"/start_{name}/reply")
                ]
                assert len(replies) == 3, "后续输出只更新了提问前的消息"
                n, continuation = replies[-1]
                assert buttons[i][0] == f"om_{replies[1][0]}"
                updates = [
                    r for r in http.requests if r.method == "PATCH" and r.url.endswith(f"/om_{n}")
                ]
                latest = updates[-1] if updates else continuation
                content = json.loads(latest.body or b"{}")["content"]
                assert f"继续完成_{name}" in content and "ask_user" not in content
            assert [len(s.requests) for s in streams] == [2, 2]
        finally:
            await entry.stop()

    asyncio.run(scenario())


def test_run_im_enters_and_stops_on_event(tmp_path: Path) -> None:
    async def scenario() -> None:
        http = EntryHttp()
        connector = FakeConnector()
        stop = asyncio.Event()

        def factory(_provider: str, _model: str) -> StreamFn:
            return cast(StreamFn, FauxStream([FauxStep(text="ok")]))

        options = make_options(tmp_path)
        task = asyncio.create_task(
            run_im(
                options,
                stream_factory=factory,
                http=http,
                connector=connector,
                stop_event=stop,
            )
        )
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        stop.set()
        assert await task == 0
        assert socket.closed

    asyncio.run(scenario())


def test_missing_config_creates_global_template(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.main import main

    with patch("app.main.load_settings", return_value={}):
        code = main(
            [
                "im",
                "--provider",
                "p",
                "--model",
                "m",
                "--cwd",
                str(tmp_path),
                "--approval",
                "read-only",
            ]
        )
    assert code == 2
    captured = capsys.readouterr()
    path = tmp_path / ".tao" / "im" / "config.json"
    assert path.is_file()
    assert "IM 启动失败: 已创建 IM 配置模板" in captured.err
    assert str(path) in captured.err
    assert "lark.app_id" in captured.err
    assert "lark.app_secret" in captured.err
    assert "source.users" not in captured.err
    assert "source.dispatch.provider" not in captured.err
    assert "source.dispatch.model" not in captured.err


def test_config_path_prefers_explicit_then_project_then_global(tmp_path: Path) -> None:
    from app.im.entry import _im_config_path

    project = tmp_path / "proj"
    project.mkdir()
    explicit = tmp_path / "custom.json"
    options = ImEntryOptions(config_path=explicit, provider="", model="", cwd=str(project))
    assert _im_config_path(options) == (explicit, True)
    # 没有项目配置时用全局的 (conftest 把它指到 tmp_path/.tao/im).
    assert _im_config_path(ImEntryOptions(provider="", model="", cwd=str(project))) == (
        tmp_path / ".tao" / "im" / "config.json",
        False,
    )
    local = project / ".tao" / "im" / "config.json"
    local.parent.mkdir(parents=True)
    local.write_text("{}", encoding="utf-8")
    assert _im_config_path(ImEntryOptions(provider="", model="", cwd=str(project))) == (
        local,
        False,
    )


def test_missing_default_config_hints_missing_model(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        build_im_entry(
            ImEntryOptions(
                provider="",
                model="",
                cwd=str(tmp_path),
            )
        )
    message = str(exc_info.value)
    assert "已创建 IM 配置模板" in message
    assert "source.dispatch.provider" in message
    assert "source.dispatch.model" in message
    assert not (tmp_path / "sessions").exists()


def test_cli_parser_and_missing_config_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.main import build_parser, main

    parsed = build_parser().parse_args(
        [
            "im",
            "--config",
            "custom.json",
            "--provider",
            "p",
            "--model",
            "m",
            "--cwd",
            str(tmp_path),
            "--approval",
            "read-only",
        ]
    )
    assert parsed.command == "im"
    assert parsed.config == "custom.json"
    assert parsed.provider == "p"
    assert parsed.model == "m"
    assert parsed.cwd == str(tmp_path)
    assert parsed.approval_arg == "read-only"

    with patch("app.main.load_settings", return_value={}):
        code = main(
            [
                "im",
                "--config",
                str(tmp_path / "missing.json"),
                "--provider",
                "p",
                "--model",
                "m",
                "--cwd",
                str(tmp_path),
                "--approval",
                "read-only",
            ]
        )
    assert code == 2
    captured = capsys.readouterr()
    assert "IM 启动失败" in captured.err
