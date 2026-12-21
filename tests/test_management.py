"""超管模式的可观察行为。"""

import asyncio
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from agent.agents import AgentRegistryError
from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.session import SessionStore
from agent.team import TeamBoardError
from ai.message import Message, SystemMessage, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamFn, StreamRequest
from app.profiles.default import build_profile


def users(messages: list[Message]) -> list[str]:
    return [
        m.content for m in messages if isinstance(m, UserMessage) and isinstance(m.content, str)
    ]


def lead(root: Path, stream: FauxStream, child: StreamFn) -> GeneralAgent:
    return GeneralAgent(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        stream=stream,
        stream_factory=lambda _p, _m: child,
        cwd=str(root),
        session=SessionStore(root / "lead.jsonl", cwd=str(root)),
    )


def test_dispatch_queue_fork_and_resume(tmp_path: Path) -> None:
    async def scenario() -> None:
        child = FauxStream([FauxStep(text="ok") for _ in range(10)])
        agent = lead(tmp_path, FauxStream([]), child)
        agent.set_management(True)
        manager = agent.subagent_manager
        first = manager.dispatch("audit", "baseline")
        await agent.wait_for_idle()
        manager.dispatch("audit", "running")
        for i in range(3):
            assert manager.dispatch("audit", f"queued-{i}").position == i + 1
        branch = manager.dispatch("audit", "overflow")
        assert branch.name != first.name
        assert branch.forked_from == first.name
        await agent.wait_for_idle()
        assert users(manager.history(first.name)) == [
            "baseline",
            "running",
            "queued-0",
            "queued-1",
            "queued-2",
        ]
        assert users(manager.history(branch.name)) == ["baseline", "overflow"]
        assert len(agent.team_board.list(status="completed")) == 6
        assert len([s for s in users(agent.messages) if s.startswith("source=subagent")]) == 6
        await agent.close()
        reopened = lead(tmp_path, FauxStream([]), child)
        assert reopened.management
        restored = reopened.subagent_manager
        assert len(restored.list_agents()) == 3
        assert restored.dispatch("audit", "next").name == first.name
        await reopened.wait_for_idle()
        assert users(restored.history(first.name))[-2:] == ["queued-2", "next"]
        assert users(restored.history(branch.name)) == ["baseline", "overflow"]
        await reopened.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_dispatch_returns_immediately_and_results_wake_idle_manager(tmp_path: Path) -> None:
    async def scenario() -> None:
        release = threading.Event()

        def child_stream(request: StreamRequest) -> Iterator[StreamChunk]:
            if users(request.messages) == ["piece-0"]:
                assert release.wait(3)
            yield from FauxStream([FauxStep(text="evidence-a")])(request)

        calls = tuple(
            ToolCall(
                id=f"c{i}", name="dispatch_task", arguments={"name": "ui", "task": f"piece-{i}"}
            )
            for i in range(2)
        )
        stream = FauxStream(
            [
                FauxStep(tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="已派发"),
                FauxStep(text="汇总"),
                FauxStep(text="普通"),
            ]
        )
        agent = lead(tmp_path, stream, child_stream)
        wakes: list[bool] = []
        agent.set_idle_results_hook(lambda: wakes.append(True))
        agent.set_management(True)
        async for _ in agent.run("验收两个功能"):
            pass
        first, second = stream.requests
        assert {tool.name for tool in first.tools} == {
            "dispatch_task",
            "list_agents",
            "team_task_list",
            "team_plan",
        }
        assert any(
            isinstance(m, SystemMessage)
            and "超管模式" in str(m.content)
            and "再向用户回复一次" in str(m.content)
            for m in first.messages
        )
        # 派单后主代理立即结束本轮, 不在工具调用里等待子代理执行.
        assert not agent.is_streaming
        assert not any(s.startswith("source=subagent") for s in users(second.messages))
        assert agent.subagent_manager.running
        assert wakes == []
        release.set()
        await agent.wait_for_idle()
        assert wakes
        assert [
            s.splitlines()[-1] for s in users(agent.messages) if s.startswith("source=subagent")
        ] == ["evidence-a", "evidence-a"]
        async for _ in agent.run(None):
            pass
        final = stream.requests[-1]
        assert [
            s.splitlines()[-1] for s in users(final.messages) if s.startswith("source=subagent")
        ] == ["evidence-a", "evidence-a"]
        agent.set_management(False)
        async for _ in agent.run("退出超管"):
            pass
        assert "dispatch_task" not in {tool.name for tool in stream.requests[-1].tools}
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_management_keeps_child_permissions_and_disabled_profiles(tmp_path: Path) -> None:
    async def scenario() -> None:
        request = ToolCall(id="write", name="write", arguments={"path": "no", "content": "x"})
        child = FauxStream(
            [FauxStep(tool_calls=(request,), stop_reason="toolUse"), FauxStep(text="denied")]
        )
        agent = lead(tmp_path, FauxStream([]), child)
        agent.set_management(True)
        agent.subagent_manager.dispatch("edit", "try write")
        await agent.wait_for_idle()
        assert not (tmp_path / "no").exists()
        assert "需要人工审批" in str(child.requests[-1].messages)
        await agent.close()
        for profile, policy in (
            (build_profile(), Permissions(mode="read-only")),
            (replace(build_profile(), team=False), Permissions()),
            (replace(build_profile(), subagents=False), Permissions()),
            (replace(build_profile(), approvals={"subagent": "deny"}), Permissions(mode="allow")),
        ):
            restricted = GeneralAgent(
                profile=profile,
                permissions=policy,
                stream=FauxStream([]),
                provider="faux",
                model="faux-1",
                cwd=str(tmp_path),
                session=SessionStore(tmp_path / "lead.jsonl", cwd=str(tmp_path)),
            )
            assert not restricted.management
            with pytest.raises(ValueError):
                restricted.set_management(True)
            await restricted.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_busy_network_does_not_block_fork_or_abort(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()

    def child(request: StreamRequest) -> Iterator[StreamChunk]:
        if users(request.messages)[-1] == "blocked":
            started.set()
            assert release.wait(3)
        yield from FauxStream([FauxStep(text="done")])(request)

    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), child)
        agent.set_management(True)
        manager = agent.subagent_manager
        try:
            first = manager.dispatch("audit", "blocked")
            assert await asyncio.to_thread(started.wait, 1)
            for i in range(3):
                assert await manager.send_message(name=first.name, text=str(i)) == "queued"
            overflow = manager.dispatch("audit", "independent")
            (result,) = await manager.wait_agent(names=[overflow.name], timeout=1)
            assert result.status == "completed" and first.name in manager.running
            assert users(manager.history(overflow.name)) == ["independent"]
            await agent.abort()
            assert not manager.running
            assert not agent.team_board.list(status="in_progress")
            assert not any(text in {"0", "1", "2"} for text in users(manager.history(first.name)))
        finally:
            release.set()
            await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_busy_limit_and_abort(tmp_path: Path) -> None:
    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), FauxStream([]))
        agent.set_management(True)
        manager = agent.subagent_manager
        for name in ("a", "b", "c", "d"):
            manager.dispatch(name, "one")
        for i in range(3):
            manager.dispatch("a", str(i))
        with pytest.raises(AgentRegistryError):
            manager.dispatch("a", "rejected")
        await agent.abort()
        await agent.wait_for_idle()
        assert not manager.running
        assert not agent.team_board.list(status="in_progress")
        assert all(row.queued == 0 for row in manager.list_agents())
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_plan_round_is_restricted_then_dispatch_reuses_leaf(tmp_path: Path) -> None:
    async def scenario() -> None:
        child = FauxStream([FauxStep(text="用例通过")])
        dispatch = ToolCall(
            id="early", name="dispatch_task", arguments={"name": "ui", "task_id": "step"}
        )
        plan = ToolCall(
            id="plan",
            name="team_plan",
            arguments={
                "tasks": [
                    {"id": "goal", "subject": "登录"},
                    {
                        "id": "step",
                        "subject": "表单",
                        "parent_id": "goal",
                        "acceptance": "回车提交",
                    },
                ]
            },
        )
        stream = FauxStream(
            [
                FauxStep(tool_calls=(plan, dispatch), stop_reason="toolUse"),
                FauxStep(text="待确认"),
                FauxStep(tool_calls=(replace(dispatch, id="go"),), stop_reason="toolUse"),
                FauxStep(text="已派发"),
            ]
        )
        agent = lead(tmp_path, stream, child)
        agent.set_management(True)
        async for _ in agent.run("/plan 添加登录"):
            pass
        assert len(stream.requests) == 2
        for request in stream.requests:
            names = {tool.name for tool in request.tools}
            assert {"team_plan", "team_task_list", "read"} <= names
            assert not names.intersection(
                {"dispatch_task", "write", "bash", "edit", "subagent", "team_task_claim"}
            )
        assert not child.requests
        assert [t.status for t in agent.team_board.list()] == ["pending", "pending"]
        async for _ in agent.run("按计划执行"):
            pass
        await agent.wait_for_idle()
        assert users(child.requests[0].messages) == ["表单\n验收标准: 回车提交"]
        assert not agent.team_board.queued
        await agent.close()
        resumed = lead(tmp_path, FauxStream([]), child)
        assert [t.id for t in resumed.team_board.list(status="completed")] == ["goal", "step"]
        assert resumed.team_board.list()[1].result == "用例通过"
        await resumed.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_planned_dispatch_reserves_before_child_starts(tmp_path: Path) -> None:
    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), FauxStream([FauxStep(text="ok")]))
        agent.set_management(True)
        board = agent.team_board
        board.plan(
            [{"id": "a", "subject": "第一步"}, {"id": "b", "subject": "第二步", "deps": ["a"]}]
        )
        manager = agent.subagent_manager
        assert manager.dispatch("worker", task_id="a").task_id == "a"
        assert board.queued == {"a": "lead/worker"}
        with pytest.raises(TeamBoardError):
            manager.dispatch("other", task_id="a")
        with pytest.raises(TeamBoardError):
            manager.dispatch("other", task_id="b")
        with pytest.raises(TeamBoardError):
            board.plan([{"id": "a", "expected_revision": 1, "remove": True}])
        await agent.wait_for_idle()
        assert board.ready("b").subject == "第二步"
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_limit_does_not_spawn_duplicate_tasks_on_continue(tmp_path: Path) -> None:
    def limited(request: StreamRequest) -> Iterator[StreamChunk]:
        raise RuntimeError("HTTP 429: TPM exceeded")

    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), limited)
        agent.set_management(True)
        manager = agent.subagent_manager
        board = agent.team_board
        board.plan(
            [
                {"id": "goal", "subject": "发布"},
                {"id": "s5", "subject": "验收", "parent_id": "goal"},
            ]
        )
        manager.dispatch("probe", task_id="s5")
        await agent.wait_for_idle()
        for name in ("review", "retry"):
            with pytest.raises(AgentRegistryError):
                manager.dispatch(name, task="验收")
        assert [task.id for task in board.list()] == ["goal", "s5"]
        assert [a.name for a in manager.list_agents() if a.parent] == ["lead/probe"]
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))
