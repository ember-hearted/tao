from __future__ import annotations

import asyncio
import gc
import shutil
import time
import weakref
from pathlib import Path

import pytest

from agent.agent import ManualAbort
from agent.general import GeneralAgent
from agent.jobs import JobManager, JobPolicy
from agent.permissions import Permissions
from ai.event import ToolExecutionEnd
from ai.message import JsonValue, TextContent, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import ToolContext, ToolResult, ToolUpdate, make_result
from app.profiles.default import build_profile
from app.settings import configure_tools
from workspace.tools import file_lock
from workspace.tools.bash import BashTool
from workspace.tools.write import WriteTool

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="需要 bash")


def fields(result: ToolResult) -> dict[str, JsonValue]:
    value = result.structured_content
    assert isinstance(value, dict)
    return value


def test_agent_reports_completion_to_next_request(tmp_path: Path) -> None:
    async def scenario() -> None:
        call = ToolCall(id="one", name="bash", arguments={"command": "sleep 0.3; echo hello"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="working"),
                FauxStep(text="done"),
            ]
        )
        profile = configure_tools(build_profile(), {"bash": {"yield_timeout": 0.03}})
        agent = GeneralAgent(
            profile=profile,
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            permissions=Permissions(mode="allow"),
        )
        try:
            assert {"job_output", "job_list", "job_kill"} <= set(agent.tool_names)
            results = [
                e.result async for e in agent.run("start") if isinstance(e, ToolExecutionEnd)
            ]
            assert fields(results[0])["status"] == "running"
            job_id = str(fields(results[0])["job_id"])
            async with asyncio.timeout(5):
                while agent.jobs.running:
                    await asyncio.sleep(0.02)
            async for _ in agent.run("check"):
                pass
            notices = [
                m.content
                for m in stream.requests[-1].messages
                if isinstance(m, UserMessage) and job_id in str(m.content)
            ]
            assert len(notices) == 1 and "completed" in str(notices[0])
            assert fields(await agent.jobs.output(job_id))["output"] == "hello\n"
        finally:
            await agent.close()

    asyncio.run(scenario())


def test_timeout_waiting_for_file_lock_never_commits(tmp_path: Path) -> None:
    path = tmp_path / "locked"
    path.write_bytes(b"original")

    async def scenario() -> None:
        manager = JobManager(JobPolicy(timeouts={"write": 0.05}))
        ctx = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        with file_lock.lock_path(str(path)), pytest.raises(TimeoutError):
            await manager.execute(WriteTool(), "write", {"path": "locked", "content": "late"}, ctx)

    asyncio.run(scenario())
    assert path.read_bytes() == b"original"


def test_close_during_execution_reaps_descendants(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = JobManager()
        ctx = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        result = await manager.execute(
            BashTool(),
            "id",
            {
                "command": "(sleep 0.5; echo late > late) & echo ready; wait",
                "run_in_background": True,
            },
            ctx,
        )
        key = str(fields(result)["job_id"])
        async with asyncio.timeout(4):
            while "ready" not in str((await manager.output(key)).content):
                await asyncio.sleep(0.01)
        await manager.close()
        await asyncio.sleep(0.6)
        assert not (tmp_path / "late").exists()
        assert not manager.running

    asyncio.run(scenario())


def test_auto_yield_then_collect_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = JobManager(JobPolicy(yield_timeout=0.05))
        context = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        started = await manager.execute(
            BashTool(), "id", {"command": "echo once >> count; sleep 0.3; echo done"}, context
        )
        assert fields(started)["status"] == "running"
        job_id = str(fields(started)["job_id"])
        assert job_id in str(started.content)
        assert fields(await manager.output(job_id, wait=0.01))["status"] == "running"
        result = await manager.output(job_id, wait=4)
        assert fields(result)["status"] == "completed"
        assert fields(result)["output"] == "done\n"
        assert (tmp_path / "count").read_text().splitlines() == ["once"]
        assert manager.notifications() == []
        await manager.close()

    asyncio.run(scenario())


def test_finished_job_releases_progress_but_keeps_final_output(tmp_path: Path) -> None:
    class Progress(str):
        pass

    class ReportingTool(BashTool):
        async def execute(
            self,
            tool_call_id: str,
            params: dict[str, JsonValue],
            context: ToolContext,
            on_update: ToolUpdate | None = None,
        ) -> ToolResult:
            assert on_update is not None
            text = Progress("working")
            refs.append(weakref.ref(text))
            on_update(make_result(text))
            return make_result("done")

    refs: list[weakref.ReferenceType[Progress]] = []

    async def scenario() -> None:
        manager = JobManager()
        context = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        started = await manager.execute(ReportingTool(), "id", {"run_in_background": True}, context)
        key = str(fields(started)["job_id"])
        async with asyncio.timeout(2):
            while manager.running:
                await asyncio.sleep(0)
        gc.collect()
        assert len(refs) == 1 and refs[0]() is None
        assert len(manager.notifications()) == 1
        for _ in range(2):
            result = await manager.output(key)
            assert fields(result)["status"] == "completed"
            assert result.content[-1] == TextContent(text="done")
        await manager.close()

    asyncio.run(scenario())


def test_abort_isolation_and_capacity(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = JobManager(JobPolicy(max_background_jobs=1))
        context = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        args: dict[str, JsonValue] = {
            "command": "echo start; sleep 2; echo orphan > orphan",
            "run_in_background": True,
        }
        result = await manager.execute(BashTool(), "id", args, context)
        job_id = str(fields(result)["job_id"])
        with pytest.raises(ValueError):
            await JobManager().output(job_id)
        with pytest.raises(RuntimeError):
            await manager.execute(BashTool(), "dup", args, context)
        for _ in range(50):
            if "start" in str((await manager.output(job_id)).content):
                break
            await asyncio.sleep(0.03)
        assert "start" in str((await manager.output(job_id)).content)
        assert fields(await manager.kill(job_id))["status"] == "cancelled"
        assert fields(await manager.kill(job_id))["status"] == "cancelled"
        assert not (tmp_path / "orphan").exists()
        await manager.close()
        await manager.close()

    asyncio.run(scenario())


def test_background_deadline_not_reset_and_notice_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = JobManager(JobPolicy(yield_timeout=0.01))
        context = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        reply = await manager.execute(
            BashTool(execution_timeout=0.15, max_execution_timeout=0.3),
            "id",
            {"command": "sleep 3"},
            context,
        )
        job_id = str(fields(reply)["job_id"])
        async with asyncio.timeout(3):
            while manager.running:
                await asyncio.sleep(0.02)
        [notice] = manager.notifications()
        assert job_id in str(notice.content) and "timed_out" in str(notice.content)
        assert manager.notifications() == []
        result = await manager.output(job_id)
        assert result.is_error and fields(result)["status"] == "timed_out"
        assert isinstance(result.content[0], TextContent)
        await manager.close()

    asyncio.run(scenario())


def test_soft_timeout_keeps_job_running_until_completion(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = JobManager(JobPolicy(yield_timeout=2))
        context = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        tool = BashTool(execution_timeout=0.2, max_execution_timeout=3)
        reply = await manager.execute(
            tool, "id", {"command": "sleep 0.5; echo done", "timeout": 0.2}, context
        )
        assert fields(reply)["status"] == "running"
        job_id = str(fields(reply)["job_id"])
        block = reply.content[0]
        assert isinstance(block, TextContent)
        text = block.text
        assert job_id in text and "job_output" in text and "time limit" in text
        result = await manager.output(job_id, wait=5)
        assert fields(result)["status"] == "completed"
        assert fields(result)["output"] == "done\n"
        await manager.close()

    asyncio.run(scenario())


def test_auto_background_disabled_waits_soft_then_detaches(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = JobManager(JobPolicy(yield_timeout=0.01, auto_background=False))
        context = ToolContext(cwd=str(tmp_path), signal=ManualAbort())
        tool = BashTool(execution_timeout=0.2, max_execution_timeout=3)
        started = time.monotonic()
        reply = await manager.execute(
            tool, "id", {"command": "sleep 0.5; echo done", "timeout": 0.2}, context
        )
        assert time.monotonic() - started >= 0.15
        assert fields(reply)["status"] == "running"
        job_id = str(fields(reply)["job_id"])
        block = reply.content[0]
        assert isinstance(block, TextContent)
        text = block.text
        assert job_id in text and "job_output" in text and "time limit" in text
        result = await manager.output(job_id, wait=5)
        assert fields(result)["status"] == "completed"
        assert fields(result)["output"] == "done\n"
        await manager.close()

    asyncio.run(scenario())
