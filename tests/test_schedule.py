"""定时任务服务与工具测试."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent.agent import ManualAbort
from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.profile import AgentProfile
from agent.schedule import (
    ScheduleCreateTool,
    ScheduledTask,
    ScheduleEditTool,
    ScheduleError,
    ScheduleListTool,
    ScheduleService,
    ScheduleViewTool,
    cron_next,
)
from agent.session import SessionStore
from ai.message import JsonValue, TextContent, ToolCall
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import ToolContext, ToolResult


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def test_after_one_shot_delivers_once_and_ends(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    service = ScheduleService(tmp_path / "schedule.json", now=clock)
    task = service.create(
        title="提醒",
        prompt="检查部署",
        timing={"kind": "after", "after_seconds": 60},
    )
    assert task.scheduled_at == "2026-01-01T00:01:00.000Z"
    delivered: list[ScheduledTask] = []

    async def deliver(item: ScheduledTask) -> str:
        delivered.append(item)
        return str(tmp_path / "s.jsonl")

    assert asyncio.run(service.process_due(deliver)) is False
    clock.advance(61)
    assert asyncio.run(service.process_due(deliver)) is True
    assert [item.id for item in delivered] == [task.id]
    done = service.get(task.id)
    assert done.status == "ended"
    assert done.last_delivery is not None
    assert done.last_delivery["session_path"] == str(tmp_path / "s.jsonl")
    assert asyncio.run(service.process_due(deliver)) is False

    reloaded = ScheduleService(tmp_path / "schedule.json", now=clock)
    assert reloaded.get(task.id).status == "ended"


def test_schedule_visible_to_already_running_service(tmp_path: Path) -> None:
    path = tmp_path / "schedule.json"
    web = ScheduleService(path)
    im = ScheduleService(path)
    task = im.create(
        title="提醒",
        prompt="检查部署",
        timing={"kind": "after", "after_seconds": 60},
        target={"kind": "session", "session_id": "im-session"},
    )
    assert web.list() == [task]
    other = im.create(title="新任务", prompt="巡检", timing={"kind": "after", "after_seconds": 60})
    web.pause(task.id)
    assert im.get(task.id).status == "paused"
    assert web.get(other.id) == other
    im.delete(other.id)
    assert web.list() == [im.get(task.id)]


def test_schedule_only_one_service_delivers_while_others_can_edit(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, tzinfo=UTC))
    path = tmp_path / "schedule.json"
    first = ScheduleService(path, now=clock)
    second = ScheduleService(path, now=clock)
    task = first.create(title="提醒", prompt="检查", timing={"kind": "after", "after_seconds": 1})
    clock.advance(2)
    calls: list[str] = []

    async def deliver(item: ScheduledTask) -> None:
        calls.append(item.id)
        await asyncio.sleep(0)
        second.create(title="巡检", prompt="巡检", timing={"kind": "after", "after_seconds": 60})

    async def scenario() -> None:
        results = await asyncio.gather(first.process_due(deliver), second.process_due(deliver))
        assert sorted(results) == [False, True]

    asyncio.run(scenario())
    assert calls == [task.id]
    assert second.get(task.id).status == "ended"
    assert [item.title for item in first.list(active=True)] == ["巡检"]


def test_every_catches_up_to_latest_occurrence(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    service = ScheduleService(tmp_path / "schedule.json", now=clock)
    task = service.create(
        title="巡检",
        prompt="检查",
        timing={"kind": "every", "every_seconds": 60},
    )
    delivered: list[ScheduledTask] = []

    async def deliver(item: ScheduledTask) -> str:
        delivered.append(item)
        return "/tmp/巡检.jsonl"

    clock.advance(125)
    assert asyncio.run(service.process_due(deliver)) is True
    done = service.get(task.id)
    assert done.status == "active"
    assert done.last_delivery is not None
    assert done.last_delivery["scheduled_at"] == "2026-01-01T00:02:00.000Z"
    assert done.scheduled_at == "2026-01-01T00:03:00.000Z"
    assert len(delivered) == 1


def test_pause_resume_update_delete_roundtrip(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    service = ScheduleService(tmp_path / "schedule.json", now=clock)
    task = service.create(
        title="旧名",
        prompt="旧指令",
        timing={"kind": "every", "every_seconds": 60},
    )
    paused = service.pause(task.id)
    assert paused.status == "paused"
    clock.advance(200)
    assert service.due() == []
    resumed = service.resume(task.id)
    assert resumed.status == "active"
    assert resumed.scheduled_at == "2026-01-01T00:04:20.000Z"
    updated = service.update(
        task.id,
        title="新名",
        prompt="新指令",
        timing={"kind": "after", "after_seconds": 10},
    )
    assert updated.title == "新名"
    assert updated.prompt == "新指令"
    assert updated.scheduled_at == "2026-01-01T00:03:30.000Z"
    removed = service.delete(task.id)
    assert removed.id == task.id
    with pytest.raises(ScheduleError):
        service.get(task.id)


def test_target_new_once_turns_into_session_after_delivery(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    service = ScheduleService(tmp_path / "schedule.json", now=clock)
    task = service.create(
        title="新会话",
        prompt="开始",
        timing={"kind": "after", "after_seconds": 1},
        target={"kind": "new_once"},
    )
    clock.advance(2)
    target_path = str(tmp_path / "new.jsonl")

    async def deliver(_item: ScheduledTask) -> str:
        return target_path

    asyncio.run(service.process_due(deliver))
    done = service.get(task.id)
    assert done.target.kind == "session"
    assert done.target.session_path == target_path


def test_validation_rejects_bad_timing_and_target(tmp_path: Path) -> None:
    service = ScheduleService(tmp_path / "schedule.json")
    with pytest.raises(ScheduleError):
        service.create(title="坏", prompt="x", timing={"kind": "every", "every_seconds": 1})
    with pytest.raises(ScheduleError):
        service.create(
            title="坏",
            prompt="x",
            timing={"kind": "at", "at": "2020-01-01T00:00:00Z"},
        )
    with pytest.raises(ScheduleError):
        service.create(
            title="坏",
            prompt="x",
            timing={"kind": "after", "after_seconds": 1},
            target={"kind": "session"},
        )
    with pytest.raises(ScheduleError):
        service.create(
            title="坏",
            prompt="x",
            timing={"kind": "cron", "expression": "61 * * * *"},
        )
    with pytest.raises(ScheduleError):
        service.create(
            title="坏",
            prompt="x",
            timing={"kind": "after", "after_seconds": 1},
            target={"kind": "session", "session_id": ""},
        )


def test_target_session_id_roundtrip(tmp_path: Path) -> None:
    service = ScheduleService(tmp_path / "schedule.json")
    task = service.create(
        title="提醒",
        prompt="五分钟到了",
        timing={"kind": "after", "after_seconds": 300},
        target={"kind": "session", "session_id": "sess-1"},
    )
    assert task.target.session_id == "sess-1"
    assert task.target.session_path is None
    reloaded = ScheduleService(tmp_path / "schedule.json").get(task.id)
    assert reloaded.target.to_payload() == {"kind": "session", "session_id": "sess-1"}


def test_schedule_tools_bind_current_session_id(tmp_path: Path) -> None:
    service = ScheduleService(tmp_path / "schedule.json")
    context = ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id="sess-current")
    created = asyncio.run(
        ScheduleCreateTool(service).execute(
            "call-1",
            {
                "title": "提醒",
                "prompt": "五分钟到了",
                "timing": {"kind": "after", "after_seconds": 300},
                "target": {"kind": "session"},
            },
            context,
        )
    )
    assert created.is_error is False
    task = service.list()[0]
    assert task.target.session_id == "sess-current"
    assert task.target.session_path is None

    edited = asyncio.run(
        ScheduleEditTool(service).execute(
            "call-2",
            {
                "id": task.id,
                "action": "update",
                "target": {"kind": "session"},
            },
            ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id="sess-next"),
        )
    )
    assert edited.is_error is False
    assert service.get(task.id).target.session_id == "sess-next"

    no_session = asyncio.run(
        ScheduleCreateTool(service).execute(
            "call-3",
            {
                "title": "坏",
                "prompt": "x",
                "timing": {"kind": "after", "after_seconds": 300},
                "target": {"kind": "session"},
            },
            ToolContext(cwd=str(tmp_path), signal=ManualAbort()),
        )
    )
    assert no_session.is_error is True


def test_schedule_create_uses_current_session_id_on_first_run(tmp_path: Path) -> None:
    session_path = tmp_path / ".tao" / "sessions" / "20260101-000000.jsonl"
    service = ScheduleService(tmp_path / ".tao" / "schedule.json")
    call = ToolCall(
        id="call-1",
        name="schedule_create",
        arguments={
            "title": "提醒",
            "prompt": "五分钟到了",
            "timing": {"kind": "after", "after_seconds": 300},
            "target": {"kind": "session"},
        },
    )
    agent = GeneralAgent(
        profile=AgentProfile(name="kb", system="你是助手."),
        stream=FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="已设置")]
        ),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session=SessionStore(session_path, cwd=str(tmp_path)),
        permissions=Permissions(mode="allow"),
        schedule=service,
    )

    async def consume() -> None:
        async for _event in agent.run("五分钟后提醒我"):
            pass

    asyncio.run(consume())
    header = SessionStore(session_path, cwd=str(tmp_path)).header
    assert header is not None
    assert agent.session_id == header.id
    tasks = service.list()
    assert len(tasks) == 1
    assert tasks[0].target.kind == "session"
    assert tasks[0].target.session_id == header.id
    assert tasks[0].target.session_path is None


def test_cron_next_uses_local_weekday_and_time() -> None:
    local_tz = datetime.now().astimezone().tzinfo
    assert local_tz is not None
    base = datetime(2026, 1, 5, 8, 0, tzinfo=local_tz)  # 周一
    next_time = cron_next("*/15 9-17 * * 1-5", base)
    assert next_time is not None
    assert next_time.astimezone(local_tz) == datetime(2026, 1, 5, 9, 0, tzinfo=local_tz)


def _context(tmp_path: Path) -> ToolContext:
    return ToolContext(cwd=str(tmp_path), signal=ManualAbort())


def _payload(result: ToolResult) -> dict[str, JsonValue]:
    block = result.content[0]
    assert isinstance(block, TextContent)
    parsed: object = json.loads(block.text)
    assert isinstance(parsed, dict)
    return cast(dict[str, JsonValue], parsed)


def test_schedule_tools_create_list_view_edit(tmp_path: Path) -> None:
    service = ScheduleService(tmp_path / "schedule.json")
    context = _context(tmp_path)
    created = asyncio.run(
        ScheduleCreateTool(service).execute(
            "call-1",
            {
                "title": "每周检查",
                "prompt": "检查部署",
                "timing": {"kind": "every", "every_seconds": 3600},
            },
            context,
        )
    )
    assert created.is_error is False
    task_payload = cast(dict[str, JsonValue], _payload(created)["task"])
    assert task_payload["target"] == {"kind": "new_once"}
    task_id = cast(str, task_payload["id"])

    listed = asyncio.run(ScheduleListTool(service).execute("call-2", {}, context))
    assert task_id in json.dumps(_payload(listed), ensure_ascii=False)
    viewed = asyncio.run(ScheduleViewTool(service).execute("call-3", {"id": task_id}, context))
    assert viewed.is_error is False
    paused = asyncio.run(
        ScheduleEditTool(service).execute("call-4", {"id": task_id, "action": "pause"}, context)
    )
    assert paused.is_error is False
    assert service.get(task_id).status == "paused"
    deleted = asyncio.run(
        ScheduleEditTool(service).execute("call-5", {"id": task_id, "action": "delete"}, context)
    )
    assert deleted.is_error is False
    with pytest.raises(ScheduleError):
        service.get(task_id)


def test_cron_timezone_aliases_and_dst() -> None:
    fri = datetime(2026, 1, 2, 2, tzinfo=UTC)
    assert cron_next("@weekdays", fri, "Asia/Shanghai") == datetime(2026, 1, 5, 1, tzinfo=UTC)
    assert cron_next("@hourly", fri, "Asia/Kathmandu") == datetime(2026, 1, 2, 2, 15, tzinfo=UTC)
    assert cron_next("@daily", fri, "Asia/Shanghai") == datetime(2026, 1, 2, 16, tzinfo=UTC)
    gap = datetime(2026, 3, 8, 5, tzinfo=UTC)
    assert cron_next("30 2 * * *", gap, "America/New_York") == datetime(
        2026, 3, 9, 6, 30, tzinfo=UTC
    )
    fold = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert cron_next("30 1 * * *", fold, "America/New_York") == datetime(
        2026, 11, 2, 6, 30, tzinfo=UTC
    )
    with pytest.raises(ScheduleError):
        cron_next("@hourly", fri, "unknown/zone")


def test_paused_precheck_tools_and_history(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, tzinfo=UTC))
    outcomes = iter(["exit 1", None, None])
    calls: list[str] = []

    async def check(item: ScheduledTask) -> str | None:
        assert item.precheck is not None
        calls.append(item.precheck.command)
        return next(outcomes)

    async def deliver(item: ScheduledTask) -> str:
        calls.append(item.prompt)
        if len(calls) == 3:
            raise ConnectionError("sensitive")
        return "/tmp/session.jsonl"

    service = ScheduleService(tmp_path / "schedule.json", now=clock, run_precheck=check)
    context = _context(tmp_path)
    result = asyncio.run(
        ScheduleCreateTool(service).execute(
            "create",
            {
                "title": "巡检",
                "prompt": "查收",
                "paused": True,
                "timing": {"kind": "cron", "expression": "@weekdays", "timezone": "Asia/Shanghai"},
                "precheck": {"command": "test -f pending"},
            },
            context,
        )
    )
    assert not result.is_error
    [task] = service.list()
    assert task.precheck and task.precheck.timeout_seconds == 10
    assert task.status == "paused"
    clock.advance(3600)
    assert not asyncio.run(service.process_due(deliver))
    assert not calls
    assert service.resume(task.id).scheduled_at == "2026-01-02T01:00:00.000Z"
    clock.advance(86400)
    assert asyncio.run(service.process_due(deliver))
    skipped = service.get(task.id)
    assert skipped.last_delivery is None and skipped.target.kind == "new_once"
    assert skipped.scheduled_at == "2026-01-05T01:00:00.000Z"
    assert skipped.history[-1]["reason"] == "exit 1"
    assert not asyncio.run(service.process_due(deliver))
    clock.advance(3 * 86400)
    assert not asyncio.run(service.process_due(deliver))
    assert service.get(task.id).scheduled_at == skipped.scheduled_at
    assert asyncio.run(service.process_due(deliver))
    assert calls == ["test -f pending", "test -f pending", "查收", "test -f pending", "查收"]
    reloaded = ScheduleService(service.path).get(task.id)
    assert [row["status"] for row in reloaded.history] == [
        "skipped_precheck",
        "failed",
        "delivered",
    ]
    assert "sensitive" not in str(reloaded.history)
    assert reloaded.target.kind == "session"
    service.update(task.id, title="新标题")
    assert service.get(task.id).precheck == task.precheck
    edited = asyncio.run(
        ScheduleEditTool(service).execute(
            "edit", {"id": task.id, "action": "update", "precheck": None}, context
        )
    )
    assert not edited.is_error
    assert service.get(task.id).precheck is None


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        {},
        {"command": "  "},
        {"command": "x", "timeout_seconds": True},
        {"command": "x", "timeout_seconds": 301},
    ],
)
def test_invalid_precheck(tmp_path: Path, bad: JsonValue) -> None:
    service = ScheduleService(tmp_path / "schedule.json")
    with pytest.raises(ScheduleError):
        service.create(
            title="提醒", prompt="检查", timing={"kind": "after", "after_seconds": 1}, precheck=bad
        )
    assert not service.list()


def test_pause_while_precheck_running_does_not_consume_occurrence(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, tzinfo=UTC))
    other = ScheduleService(tmp_path / "schedule.json", now=clock)

    async def check(item: ScheduledTask) -> str | None:
        other.pause(item.id)
        return None

    async def deliver(item: ScheduledTask) -> str:
        pytest.fail("paused task delivered")

    service = ScheduleService(other.path, now=clock, run_precheck=check)
    task = service.create(
        title="巡检",
        prompt="查收",
        timing={"kind": "every", "every_seconds": 60},
        precheck={"command": "true"},
    )
    clock.advance(60)
    assert not asyncio.run(service.process_due(deliver))
    paused = service.get(task.id)
    assert paused.status == "paused"
    assert not paused.history
    assert paused.scheduled_at == task.scheduled_at


def test_precheck_exception_skips_and_history_is_bounded(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 1, 1, tzinfo=UTC))

    async def check(item: ScheduledTask) -> str | None:
        raise OSError("sensitive")

    async def deliver(item: ScheduledTask) -> str:
        pytest.fail("precheck failed")

    service = ScheduleService(tmp_path / "schedule.json", now=clock, run_precheck=check)
    task = service.create(
        title="巡检",
        prompt="查收",
        timing={"kind": "every", "every_seconds": 60},
        precheck={"command": "false"},
    )
    for _ in range(21):
        clock.advance(60)
        assert asyncio.run(service.process_due(deliver))
    history = service.get(task.id).history
    assert len(history) == 20
    assert history[0]["scheduled_at"] == "2026-01-01T00:02:00.000Z"
    assert "OSError" in str(history[-1]["reason"])
    assert "sensitive" not in str(history)
