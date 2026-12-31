import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.session import JsonlBackend
from agent.workspace_note import NoteConflict, WorkspaceNote, WorkspaceNotes
from ai.message import JsonValue, ToolCall, ToolResultMessage
from ai.providers.faux import FauxStep, FauxStream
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


def test_default_agent_reads_before_updating_shared_note(tmp_path: Path) -> None:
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
        + [FauxStep(text="完成")]
    )

    def agent(permissions: Permissions) -> GeneralAgent:
        return GeneralAgent(
            profile=build_profile(),
            session_backend=JsonlBackend(tmp_path),
            stream=stream,
            model="faux-1",
            provider="faux",
            cwd=str(tmp_path),
            permissions=permissions,
        )

    reader = agent(Permissions(mode="read-only"))
    assert "workspace_note_read" in reader.tool_names
    assert "workspace_note_update" not in reader.tool_names

    async def run() -> None:
        async for _ in agent(Permissions()).run("完成并更新便签"):
            pass

    asyncio.run(run())
    results = [m for m in stream.requests[-1].messages if isinstance(m, ToolResultMessage)]
    assert [result.is_error for result in results] == [True, False, False]
    assert notes.read() == WorkspaceNote("已完成", "已保留接口", 2)
