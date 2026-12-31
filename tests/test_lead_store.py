from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent.lead import LeadStore
from agent.session import JsonlBackend, SessionStore


def test_lead_election_and_handover(tmp_path: Path) -> None:
    backend = JsonlBackend(tmp_path)
    sessions = [SessionStore(cwd=str(tmp_path), backend=backend) for _ in range(2)]

    def elect(s: SessionStore) -> bool:
        try:
            LeadStore(tmp_path).command(s.ensure_id(), {"action": "promote", "path": str(s.path)})
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(elect, sessions))
    assert sum(results) == 1
    winner, other = sessions[results.index(True)], sessions[results.index(False)]
    store = LeadStore(tmp_path)
    assert store.leader_id == winner.ensure_id()
    with pytest.raises(ValueError):
        backend.set_archived(winner.path, True)
    store.command(winner.ensure_id(), {"action": "demote"})
    backend.set_archived(winner.path, True)
    assert elect(other)
    assert store.leader_id == other.ensure_id()


def test_task_dependency_recovery_and_stale_results(tmp_path: Path) -> None:
    store = LeadStore(tmp_path)
    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    store.command(actor, {"action": "promote", "path": str(session.path)})
    with pytest.raises(ValueError):
        store.command("stranger", {"action": "pause"})
    for key in ("build", "review"):
        store.command(
            actor,
            {
                "action": "assign",
                "task_id": key,
                "title": key,
                "deps": [] if key == "build" else ["build"],
            },
        )
    tasks = store.snapshot()["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict) and isinstance(tasks[1], dict)
    build, review = Path(str(tasks[0]["session_path"])), Path(str(tasks[1]["session_path"]))
    assert not store.claim("review", review)
    store.command(actor, {"action": "message", "task_id": "build", "text": "补充条件"})
    first = store.claim("build", build)
    assert first and "补充条件" in first.text
    store.finish(first, "429", error=True, cooldown=60)
    assert not store.claim("build", build)
    with pytest.raises(ValueError):
        store.command(actor, {"action": "assign", "task_id": "build", "title": "另一个目标"})
    store.command(actor, {"action": "cancel", "task_id": "build"})
    store.command(actor, {"action": "retry", "task_id": "build"})
    second = store.claim("build", build)
    assert second and first.session_id == second.session_id
    store.finish(first, "迟到的结果")
    assert not store.claim("review", review)
    store.finish(second, "构建通过")
    ready = store.claim("review", review)
    assert ready and "构建通过" in ready.text
    restarted = LeadStore(tmp_path)
    restarted.recover()
    after = restarted.snapshot()["tasks"]
    assert isinstance(after, list) and isinstance(after[1], dict)
    assert after[1]["status"] == "failed"
    assert not restarted.claim("review", review)
    assert restarted.has_mail()
    report = restarted.claim("", session.path)
    assert report and report.report and "构建通过" in report.text
    assert not restarted.has_mail()


def test_two_dispatchers_share_one_worker(tmp_path: Path) -> None:
    import asyncio

    from agent.lead import Delivery
    from app.lead import LeadService

    async def scenario() -> None:
        backend = JsonlBackend(tmp_path)
        session = SessionStore(cwd=str(tmp_path), backend=backend)
        actor = session.ensure_id()
        store = LeadStore(tmp_path)
        store.command(actor, {"action": "promote", "path": str(session.path)})
        store.command(actor, {"action": "assign", "task_id": "check", "title": "检查"})
        sent: list[Delivery] = []
        complete = asyncio.Event()

        async def deliver(item: Delivery) -> str:
            sent.append(item)
            if item.report:
                complete.set()
            await asyncio.sleep(0.04)
            return "已完成"

        services = [LeadService(backend, deliver) for _ in range(2)]
        for service in services:
            service.start()
        try:
            await asyncio.wait_for(complete.wait(), 3)
            assert [item.report for item in sent] == [False, True]
        finally:
            for service in services:
                await service.stop()

    asyncio.run(scenario())


def test_sql_leader_cannot_be_discarded(tmp_path: Path) -> None:
    from agent.sql_sessions import SQLiteBackend

    backend = SQLiteBackend(tmp_path / "sessions.db", directory=tmp_path)
    session = SessionStore(cwd=str(tmp_path), backend=backend)
    store = LeadStore(tmp_path, backend=backend)
    store.command(session.ensure_id(), {"action": "promote", "path": str(session.path)})
    with pytest.raises(ValueError):
        backend.set_archived(session.path, True)
    with pytest.raises(OSError):
        backend.discard(session.path)
    assert backend.exists(session.path)
    store.command(session.ensure_id(), {"action": "demote"})
    backend.set_archived(session.path, True)
    assert backend.is_archived(session.path)
