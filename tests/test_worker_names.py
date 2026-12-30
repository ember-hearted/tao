"""同一任务板的多个独立视图不能分配重名子代理。"""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.agents import AgentDescriptor, AgentRegistry, descriptor_event, descriptors_from_events
from agent.entry import Event
from agent.general import GeneralAgent
from agent.session import SessionStore
from agent.sql_sessions import SQLiteBackend
from agent.task_store import Project, TaskBackend
from ai.message import UserMessage
from ai.providers.faux import FauxStep, FauxStream
from app.profiles.default import build_profile
from tests.test_management import lead, users


@pytest.mark.parametrize("sqlite", [False, True])
@pytest.mark.parametrize("during_claim", [False, True])
def test_worker_reservation_survives_competing_claim(
    tmp_path: Path, sqlite: bool, during_claim: bool
) -> None:
    def view() -> GeneralAgent:
        backend = SQLiteBackend(tmp_path / "tasks.db", directory=tmp_path) if sqlite else None
        return GeneralAgent(
            profile=build_profile(),
            provider="faux",
            model="faux-1",
            stream=FauxStream([]),
            stream_factory=lambda _p, _m: FauxStream([FauxStep(text="ok")]),
            cwd=str(tmp_path),
            session=SessionStore(tmp_path / "lead.jsonl", cwd=str(tmp_path), backend=backend),
        )

    async def scenario() -> None:
        first = view()
        first.set_management(True)
        first.team_board.plan(
            [{"id": "one", "subject": "first"}, {"id": "two", "subject": "second"}]
        )
        second = view()
        observer = view()
        backend = second._require_session().backend
        assert isinstance(backend, TaskBackend)
        append = backend.append_task

        def competing_claim(path: Path, event: Event, revision: int, project: Project) -> Event:
            # 两个进程都已选名, 第一个抢先提交。
            if not first.subagent_manager.running:
                first.subagent_manager.dispatch("review", task_id="one")
            return append(path, event, revision, project)

        def during_setup() -> None:
            # 另一个进程已领取任务, 尚未创建子代理会话。
            if not second.subagent_manager.running:
                second.subagent_manager.dispatch("review", task_id="two")

        if during_claim:
            with patch.object(backend, "append_task", competing_claim):
                second.subagent_manager.dispatch("review", task_id="two")
        else:
            with patch.object(first.team_board, "on_change", during_setup):
                first.subagent_manager.dispatch("review", task_id="one")
        await asyncio.gather(first.wait_for_idle(), second.wait_for_idle())
        await first.close()
        await second.close()
        observer.team_board.refresh()
        one, two = observer.team_board.list()
        assert (one.owner, two.owner) == ("lead/review", "lead/review-2")
        observer.team_board.reopen(task_id="one", expected_revision=one.revision)
        retry = observer.subagent_manager.dispatch("other", task_id="one")
        assert retry.name == one.owner
        await observer.wait_for_idle()
        await observer.close()

        restored = view()
        manager = restored.subagent_manager
        assert users(manager.history("lead/review")) == ["first", "first"]
        assert users(manager.history("lead/review-2")) == ["second"]
        assert len(descriptors_from_events(restored._require_session().events())) == 2
        await restored.close()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_legacy_duplicate_workers_keep_distinct_histories(tmp_path: Path) -> None:
    parent = SessionStore(tmp_path / "lead.jsonl", cwd=str(tmp_path))
    for task_id, name in [("a", "review"), ("b", "review"), ("c", "review-2")]:
        child = SessionStore(parent.child_path(), cwd=str(tmp_path))
        child.append_message(UserMessage(content=task_id, timestamp=0))
        descriptor = AgentDescriptor(
            name=f"lead/{name}",
            parent="lead",
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            preset=None,
            session_path=str(child.path),
            task_id=task_id,
        )
        parent.append_event(descriptor_event(descriptor, "spawn"))
    before = parent.path.read_bytes()
    agent = lead(tmp_path, FauxStream([]), FauxStream([]))
    recovered = AgentRegistry().recover(parent.events())
    assert [d.name for d in recovered] == ["lead/review", "lead/review-3", "lead/review-2"]
    for worker in recovered:
        assert users(agent.subagent_manager.history(worker.name)) == [worker.task_id]
    assert parent.path.read_bytes() == before
    asyncio.run(agent.close())
