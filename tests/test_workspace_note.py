import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent.agent import ManualAbort
from agent.general import GeneralAgent
from agent.lead import LeadStore
from agent.permissions import Permissions
from agent.session import JsonlBackend, SessionStore
from agent.workspace_note import NoteConflict, WorkspaceNote, WorkspaceNotes, WorkspaceNoteTool
from ai.message import JsonValue, ToolCall, ToolResultMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import ToolContext
from app.profiles.default import build_profile


def test_concurrent_note_updates_preserve_one_author(tmp_path: Path) -> None:
    def submit(text: str) -> WorkspaceNote | None:
        try:
            return WorkspaceNotes(tmp_path).save({"revision": 0, "status": "草稿", "text": text})
        except NoteConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        successes = [result for result in pool.map(submit, ["甲", "乙"]) if result]
    assert len(successes) == 1
    assert WorkspaceNotes(tmp_path).read() == successes[0]


def test_leader_reads_before_updating_shared_note(tmp_path: Path) -> None:
    notes = WorkspaceNotes(tmp_path)
    notes.save({"revision": 0, "status": "待办", "text": "保留接口"})
    args: dict[str, JsonValue] = {"revision": 1, "status": "已完成", "text": "已保留接口"}
    calls = [
        ToolCall(id="blind", name="workspace_note_update", arguments=args),
        ToolCall(id="read", name="workspace_note_read", arguments={}),
        ToolCall(id="merge", name="workspace_note_update", arguments=args),
    ]
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse") for call in calls]
        + [FauxStep(text="完成"), FauxStep(text="计划")]
    )

    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    store = LeadStore(tmp_path)
    actor = session.ensure_id()

    def agent(permissions: Permissions) -> GeneralAgent:
        return GeneralAgent(
            profile=build_profile(),
            session=session,
            stream=stream,
            model="faux-1",
            provider="faux",
            cwd=str(tmp_path),
            permissions=permissions,
        )

    leader = agent(Permissions(mode="workspace-write"))
    assert not {"workspace_note_read", "workspace_note_update"}.intersection(leader.tool_names)
    store.command(actor, {"action": "promote", "path": str(session.path)})
    reader = agent(Permissions(mode="read-only"))
    assert "workspace_note_read" in reader.tool_names
    assert "workspace_note_update" not in reader.tool_names

    async def run(prompt: str) -> None:
        async for _ in leader.run(prompt):
            pass

    asyncio.run(run("完成并更新便签"))
    results = [m for m in stream.requests[-1].messages if isinstance(m, ToolResultMessage)]
    assert [result.is_error for result in results] == [True, False, False]
    assert notes.read() == WorkspaceNote("已完成", "已保留接口", 2)
    asyncio.run(run("/plan 拟定后续计划"))
    planning_tools = {tool.name for tool in stream.requests[-1].tools}
    assert "workspace_note_read" in planning_tools
    assert "workspace_note_update" not in planning_tools
    store.command(actor, {"action": "demote"})
    leader.sync_lead()
    assert not {"workspace_note_read", "workspace_note_update"}.intersection(leader.tool_names)


def test_note_tools_follow_leader_permissions(tmp_path: Path) -> None:
    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    LeadStore(tmp_path).command(actor, {"action": "promote", "path": str(session.path)})
    profile = build_profile()
    for enabled, denied, expected in (
        (False, "", set[str]()),
        (True, "workspace_note_read", set[str]()),
        (True, "workspace_note_update", {"workspace_note_read"}),
    ):
        agent = GeneralAgent(
            profile=replace(
                profile,
                workspace_notes=enabled,
                approvals={**profile.approvals, denied: "deny"} if denied else profile.approvals,
            ),
            session=session,
            stream=FauxStream([]),
            model="faux-1",
            provider="faux",
            cwd=str(tmp_path),
        )
        assert {"workspace_note_read", "workspace_note_update"}.intersection(
            agent.tool_names
        ) == expected


def test_demoted_leader_cannot_commit_a_pending_note(tmp_path: Path) -> None:
    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    store = LeadStore(tmp_path)
    store.command(actor, {"action": "promote", "path": str(session.path)})
    context = ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id=actor)
    notes = WorkspaceNotes(tmp_path)
    reader = WorkspaceNoteTool(notes, read_only=True)
    writer = WorkspaceNoteTool(notes, read_only=False)
    assert not asyncio.run(reader.execute("read", {}, context)).is_error
    store.command(actor, {"action": "demote"})
    args: dict[str, JsonValue] = {"revision": 0, "status": "已完成", "text": ""}
    assert asyncio.run(writer.execute("late", args, context)).is_error
    assert notes.read() == WorkspaceNote()


def test_invalid_updates_preserve_last_note(tmp_path: Path) -> None:
    notes = WorkspaceNotes(tmp_path)
    saved = notes.save({"revision": 0, "status": "待办", "text": "检查配置"})
    with pytest.raises(NoteConflict):
        notes.save({"revision": 0, "status": "过期", "text": ""})
    with pytest.raises(ValueError):
        notes.save({"revision": True, "status": "", "text": ""})
    with pytest.raises(ValueError):
        notes.save({"revision": 1, "status": "待办", "text": "x" * 2001})
    assert notes.read() == saved


def test_workspace_note_summary(tmp_path: Path) -> None:
    notes = WorkspaceNotes(tmp_path)
    assert notes.summary() is None
    notes.save({"revision": 0, "status": "进行中", "text": "检查配置\r\n仅供团队参考"})
    assert notes.summary() == {"status": "进行中", "text": "检查配置"}
    notes.save({"revision": 1, "status": "已完成", "text": ""})
    assert notes.summary() == {"status": "已完成", "text": ""}
