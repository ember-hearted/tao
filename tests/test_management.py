"""超管模式的可观察行为。"""

import asyncio
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.agents import AgentRegistryError
from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.session import SessionStore
from agent.team import TeamBoardError
from ai.message import Message, SystemMessage, ToolCall, UserMessage
from ai.providers import ProviderError
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamFn, StreamRequest
from app.profiles.default import build_profile


def users(messages: list[Message]) -> list[str]:
    return [
        m.content for m in messages if isinstance(m, UserMessage) and isinstance(m.content, str)
    ]


def lead(
    root: Path, stream: FauxStream, child: StreamFn, context_window: int | None = None
) -> GeneralAgent:
    return GeneralAgent(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        stream=stream,
        context_window=context_window,
        stream_factory=lambda _p, _m: child,
        cwd=str(root),
        session=SessionStore(root / "lead.jsonl", cwd=str(root)),
    )


def test_task_identity_isolates_same_name_and_survives_resume(tmp_path: Path) -> None:
    async def scenario() -> None:
        child = FauxStream([FauxStep(text="ok") for _ in range(4)])
        agent = lead(tmp_path, FauxStream([]), child)
        agent.set_management(True)
        manager = agent.subagent_manager
        first = manager.dispatch("audit", "baseline")
        await agent.wait_for_idle()
        second = manager.dispatch("audit", "independent")
        third = manager.dispatch("audit", "overlap")
        await agent.wait_for_idle()
        assert len({first.name, second.name, third.name}) == 3
        assert users(manager.history(first.name)) == ["baseline"]
        assert users(manager.history(second.name)) == ["independent"]
        assert users(manager.history(third.name)) == ["overlap"]
        assert all(not row.active for row in manager.list_agents())
        await agent.close()
        reopened = lead(tmp_path, FauxStream([]), child)
        assert reopened.management
        restored = reopened.subagent_manager
        another = restored.dispatch("audit", "next")
        assert another.name not in {first.name, second.name, third.name}
        await reopened.wait_for_idle()
        assert users(restored.history(another.name)) == ["next"]
        assert users(restored.history(first.name)) == ["baseline"]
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
            and "Management mode" in str(m.content)
            and "replying to the user once" in str(m.content)
            for m in first.messages
        )
        # 派单后主代理立即结束本轮, 不在工具调用里等待子代理执行.
        assert not agent.is_streaming
        assert not any(s.startswith("source=subagent") for s in users(second.messages))
        assert agent.subagent_manager.running
        assert wakes == []
        release.set()
        await agent.wait_for_idle()
        assert wakes == [True]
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


def test_busy_network_does_not_block_new_worker_or_abort(tmp_path: Path) -> None:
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
                assert await manager.send_message(name=first.name, text=str(i)) == "steered"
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
            manager.dispatch(name, f"one-{name}")
        with pytest.raises(AgentRegistryError):
            manager.dispatch("a", "rejected")
        assert len(agent.team_board.list()) == 4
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
        assert users(child.requests[0].messages) == ["表单\nAcceptance criteria: 回车提交"]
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


def test_retry_resumes_only_original_task_after_model_cooldown(tmp_path: Path) -> None:
    calls: list[StreamRequest] = []

    def limited(request: StreamRequest) -> Iterator[StreamChunk]:
        calls.append(request)
        if len(calls) == 1:
            raise ProviderError("TPM", status=429, retry_after=120)
        yield from FauxStream([FauxStep(text="ok")])(request)

    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), limited)
        agent.set_management(True)
        wakes: list[int] = []
        agent.set_idle_results_hook(lambda: wakes.append(1))
        board = agent.team_board
        board.plan([{"id": "a", "subject": "验收"}, {"id": "b", "subject": "打包"}])
        first = agent.subagent_manager.dispatch("probe", task_id="a")
        await agent.wait_for_idle()
        assert wakes == []
        failed = board.list()[0]
        assert failed.failure and failed.failure.kind == "rate_limit"
        assert failed.failure.retry_at
        assert failed.attempts == 1
        await agent.close()
        agent = lead(tmp_path, FauxStream([]), limited)
        manager = agent.subagent_manager
        with pytest.raises(TeamBoardError):
            manager.dispatch("other", task_id="a")
        with pytest.raises(AgentRegistryError):
            manager.dispatch("other", task_id="b")
        assert len(calls) == 1 and len(manager.list_agents()) == 2
        with patch("time.time", return_value=failed.failure.retry_at / 1000 + 1):
            retry = manager.dispatch("changed", task_id="a")
            await agent.wait_for_idle()
        assert retry.name == first.name
        assert users(calls[-1].messages) == ["验收", "验收"]
        done = agent.team_board.list()[0]
        assert (done.id, done.attempts, done.failure, done.status) == ("a", 2, None, "completed")
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_same_task_compacts_long_tool_history_on_retry(tmp_path: Path) -> None:
    (tmp_path / "notes").write_text("x" * 14000)
    calls: list[StreamRequest] = []

    def child(request: StreamRequest) -> Iterator[StreamChunk]:
        calls.append(request)
        if len(calls) == 1:
            read = ToolCall(id="read", name="read", arguments={"path": "notes"})
            yield from FauxStream([FauxStep(tool_calls=(read,), stop_reason="toolUse")])(request)
        elif len(calls) == 2:
            raise RuntimeError("interrupted")
        else:
            yield from FauxStream([FauxStep(text="ok")])(request)

    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), child, context_window=2000)
        agent.set_management(True)
        manager = agent.subagent_manager
        first = manager.dispatch("review", "inspect")
        await agent.wait_for_idle()
        assert len(calls) == 2
        assert "x" * 1000 in str(calls[-1].messages)
        retry = manager.dispatch("other", task_id=first.task_id)
        assert retry.name == first.name
        await agent.wait_for_idle()
        assert "(previous conversation summary)" in str(calls[-1].messages)
        assert "x" * 1000 not in str(calls[-1].messages)
        assert users(calls[-1].messages)[-1] == "inspect"
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_execution_protects_trunk_and_continue_never_adds_tasks(tmp_path: Path) -> None:
    async def scenario() -> None:
        def plan(ident: str, **extra: str | int) -> ToolCall:
            return ToolCall(
                id=ident,
                name="team_plan",
                arguments={"tasks": [{"id": ident, "subject": ident, **extra}]},
            )

        calls = (
            plan("root", expected_revision=1),
            plan("another"),
            plan("child", parent_id="root"),
        )
        stream = FauxStream(
            [
                FauxStep(tool_calls=calls, stop_reason="toolUse"),
                FauxStep(text="ok"),
                FauxStep(tool_calls=(plan("again", parent_id="root"),), stop_reason="toolUse"),
                FauxStep(text="ok"),
            ]
        )
        agent = lead(tmp_path, stream, FauxStream([]))
        agent.set_management(True)
        agent.team_board.plan(
            [
                {"id": "root", "subject": "计划"},
                {"id": "leaf", "subject": "工作", "parent_id": "root"},
            ]
        )
        for prompt in ("追加检查", "继续"):
            async for _ in agent.run(prompt):
                pass
        assert [t.subject for t in agent.team_board.list()] == ["计划", "工作", "child"]
        assert "team_plan" not in {tool.name for tool in stream.requests[-1].tools}
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_cancel_one_task_keeps_sibling_running_and_releases_slot(tmp_path: Path) -> None:
    started = threading.Event()
    finish = threading.Event()

    def child(request: StreamRequest) -> Iterator[StreamChunk]:
        started.set()
        assert finish.wait(4)
        yield from FauxStream([FauxStep(text="done")])(request)

    async def scenario() -> None:
        agent = lead(tmp_path, FauxStream([]), child)
        agent.set_management(True)
        manager = agent.subagent_manager
        try:
            first = manager.dispatch("same", "first")
            other = manager.dispatch("same", "other")
            assert await asyncio.to_thread(started.wait, 1)
            await agent.task_action(first.task_id, 2, "cancel")
            assert manager.running == (other.name,)
            task = agent.team_board.list()[0]
            assert task.failure and task.failure.kind == "cancelled"
            assert "retry" in agent.task_actions(task)
            finish.set()
            await agent.wait_for_idle()
            assert agent.team_board.list()[1].status == "completed"
            assert not manager.running
            assert not any(row.active for row in manager.list_agents())
        finally:
            finish.set()
            await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))
