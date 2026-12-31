"""长期宿主把到期任务与 IM 入站投进会话的集成测试."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent.im import ImInbound
from agent.profile import AgentProfile
from agent.runtime import Runtime
from agent.session import SessionStore, session_id_from_path
from ai.message import Message, TextContent
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamFn
from app.host import AgentHost
from app.settings import save_defaults
from app.web.handlers import WebApp


def _profile() -> AgentProfile:
    return AgentProfile(name="kb", system="你是知识库助手.")


def _host(tmp_path: Path, steps: list[FauxStep]) -> AgentHost:
    def factory(_provider: str, _model: str) -> StreamFn:
        return cast(StreamFn, FauxStream(list(steps)))

    return AgentHost(
        profile=_profile(),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        approval="allow",
        stream_factory=factory,
    )


def _message_text(message: Message) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content if isinstance(block, TextContent))


def _texts(session: SessionStore) -> list[str]:
    return [_message_text(message) for message in session.messages()]


def test_schedule_delivery_creates_new_session_and_persists(tmp_path: Path) -> None:
    host = _host(tmp_path, [FauxStep(text="检查完成")])
    now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    host.schedule._now = lambda: now  # type: ignore[method-assign]
    task = host.schedule.create(
        title="巡检",
        prompt="检查部署",
        timing={"kind": "after", "after_seconds": 60},
        target={"kind": "new_once"},
    )
    host.schedule._now = lambda: now + timedelta(seconds=61)  # type: ignore[method-assign]

    async def scenario() -> None:
        assert await host.schedule.process_due(host._deliver_schedule) is True

    asyncio.run(scenario())
    done = host.schedule.get(task.id)
    assert done.status == "ended"
    assert done.target.kind == "session"
    assert done.target.session_path is not None
    session = SessionStore(done.target.session_path, cwd=str(tmp_path))
    header = session.header
    assert header is not None
    assert header.id == session_id_from_path(done.target.session_path)
    texts = _texts(session)
    assert any("[SCHEDULE REMINDER]" in text and "检查部署" in text for text in texts)
    assert any("检查完成" in text for text in texts)


def test_schedule_delivery_finds_bound_session_by_id(tmp_path: Path) -> None:
    host = _host(tmp_path, [FauxStep(text="提醒已收到")])
    session_path = tmp_path / ".tao" / "sessions" / "renamed.jsonl"
    seeded = SessionStore(session_path, cwd=str(tmp_path))
    seeded.append_custom("seed")
    header = seeded.header
    assert header is not None
    host.session_backend.set_archived(session_path, True)
    now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    host.schedule._now = lambda: now  # type: ignore[method-assign]
    task = host.schedule.create(
        title="提醒",
        prompt="五分钟到了",
        timing={"kind": "after", "after_seconds": 60},
        target={"kind": "session", "session_id": header.id},
    )
    host.schedule._now = lambda: now + timedelta(seconds=61)  # type: ignore[method-assign]

    async def scenario() -> None:
        assert await host.schedule.process_due(host._deliver_schedule) is True

    asyncio.run(scenario())
    done = host.schedule.get(task.id)
    assert done.status == "ended"
    assert done.target.session_id == header.id
    assert host.session_backend.is_archived(session_path)
    assert done.last_delivery is not None
    assert done.last_delivery["session_path"] == str(session_path)
    texts = _texts(SessionStore(session_path, cwd=str(tmp_path)))
    assert any("[SCHEDULE REMINDER]" in text and "五分钟到了" in text for text in texts)
    assert any("提醒已收到" in text for text in texts)


def test_im_inbound_runs_session_and_keeps_assistant_text_private(tmp_path: Path) -> None:
    root = tmp_path / ".tao" / "im"
    host = _host(tmp_path, [FauxStep(text="私有回复")])

    async def scenario() -> None:
        await host.im.ingest(ImInbound(chat="team", text="在吗", sender="alice"))

    asyncio.run(scenario())
    session_path = host.im.binding("team")
    assert session_path is not None
    session = SessionStore(session_path, cwd=str(tmp_path))
    texts = _texts(session)
    assert any("[IM MESSAGE]" in text and "在吗" in text for text in texts)
    assert any("私有回复" in text for text in texts)
    assert not (root / "outbox.jsonl").exists()


def test_im_inbound_can_publish_with_im_send_tool(tmp_path: Path) -> None:
    from ai.message import ToolCall

    call = ToolCall(
        id="call-im",
        name="im_send",
        arguments={"chat": "team", "text": "公开回复"},
    )
    steps = [
        FauxStep(tool_calls=(call,), stop_reason="toolUse"),
        FauxStep(text="已发送"),
    ]
    host = _host(tmp_path, steps)

    async def scenario() -> None:
        await host.im.ingest(ImInbound(chat="team", text="请回复", sender="alice"))

    asyncio.run(scenario())
    root = tmp_path / ".tao" / "im"
    outbox = (root / "outbox.jsonl").read_text(encoding="utf-8")
    assert "公开回复" in outbox
    assert "已发送" not in outbox


def test_host_start_refuses_without_stream_factory(tmp_path: Path) -> None:
    host = AgentHost(
        profile=_profile(),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
    )
    assert host.can_start is False
    try:
        asyncio.run(host.start())
    except RuntimeError:
        pass
    else:
        raise AssertionError("没有流工厂时应拒绝启动后台投递")


def test_host_background_loop_delivers_schedule_and_im(tmp_path: Path) -> None:
    host = _host(tmp_path, [FauxStep(text="完成") for _ in range(4)])

    async def scenario() -> None:
        task = host.schedule.create(
            title="巡检",
            prompt="检查部署",
            timing={"kind": "after", "after_seconds": 1},
            target={"kind": "new_once"},
        )
        inbox_root = tmp_path / ".tao" / "im"
        inbox_root.mkdir(parents=True, exist_ok=True)
        (inbox_root / "inbox.jsonl").write_text(
            json.dumps({"chat": "team", "sender": "alice", "text": "在吗"}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        await host.start()
        try:
            schedule_done = False
            im_done = False
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and not (schedule_done and im_done):
                current = host.schedule.get(task.id)
                schedule_done = current.status == "ended" and current.target.kind == "session"
                im_path = host.im.binding("team")
                im_done = im_path is not None and Path(im_path).exists()
                await asyncio.sleep(0.1)
            assert schedule_done
            assert im_done
            current = host.schedule.get(task.id)
            assert current.target.session_path is not None
            assert Path(current.target.session_path).exists()
        finally:
            await host.stop()

    asyncio.run(scenario())
    assert host.started is False


def test_web_app_starts_and_stops_background_services(tmp_path: Path) -> None:
    class Services:
        def __init__(self) -> None:
            self.started = 0
            self.stopped = 0

        async def start(self) -> None:
            self.started += 1

        async def stop(self) -> None:
            self.stopped += 1

    services = Services()
    runtime = Runtime(
        stream=cast(StreamFn, FauxStream([])),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
    )
    app = WebApp(
        runtime,
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        services=services,
    )
    try:
        assert services.started == 1
    finally:
        app.close()
    assert services.stopped == 1


def test_host_precheck_is_scoped_and_skips_before_session_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.profiles.default import build_profile

    home = tmp_path / "home"
    workspace = tmp_path / "work"
    workspace.mkdir()
    registry = home / ".tao" / "prechecks.json"
    registry.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    calls: list[str] = []

    def factory(_provider: str, model: str) -> StreamFn:
        calls.append(model)
        return cast(StreamFn, FauxStream([FauxStep(text="完成")]))

    host = AgentHost(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        cwd=str(workspace),
        approval="allow",
        stream_factory=factory,
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    host.schedule._now = lambda: now

    def fire(command: str) -> str:
        nonlocal now
        task = host.schedule.create(
            title="检查",
            prompt="查收",
            timing={"kind": "after", "after_seconds": 1},
            precheck={"command": command, "timeout_seconds": 1},
        )
        now += timedelta(seconds=2)
        assert asyncio.run(host.schedule.process_due(host._deliver_schedule))
        done = host.schedule.get(task.id)
        assert done.status == "ended"
        result = done.history[-1]
        if result["status"] == "delivered":
            return "delivered"
        assert result["status"] == "skipped_precheck"
        assert done.target.kind == "new_once"
        return str(result["reason"])

    marker = workspace / "marker"
    command = "test -e marker"
    registry.write_text(json.dumps({str(home): ["touch marker"]}))
    assert "授权" in fire("touch marker")
    assert not marker.exists()
    registry.write_text(
        json.dumps({str(workspace.resolve()): [command, "sleep 30", "touch marker"]})
    )
    assert "退出码 1" in fire(command)
    assert "超时" in fire("sleep 30")
    save_defaults(workspace_approval=(str(workspace), "read-only"))
    assert "拒绝" in fire("touch marker")
    save_defaults(workspace_approval=(str(workspace), "allow"))
    host.approval = "read-only"
    host.approval_locked = True
    assert "拒绝" in fire("touch marker")
    assert not marker.exists()
    assert not calls
    marker.touch()
    host.approval = "allow"
    assert fire(command) == "delivered"
    assert calls == ["faux-1"]
