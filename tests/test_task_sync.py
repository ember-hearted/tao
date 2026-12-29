from __future__ import annotations

import json
import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from io import StringIO
from multiprocessing import get_context
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import pytest

from agent.session import JsonlBackend, SessionBackend, SessionStore, workspace_sessions_dir
from agent.sql_sessions import PostgresBackend, SQLiteBackend
from agent.task_store import task_path
from agent.team import TeamBoard, TeamBoardError, task_event
from ai.message import UserMessage
from ai.providers.faux import FauxStream
from ai.redis_relay import RedisRelay
from app.web import ServeOptions, WebRequestError
from app.web.server import build_app


def _backend(root: Path, kind: str) -> SessionBackend:
    folder = root / "sessions"
    if kind == "sqlite":
        return SQLiteBackend(root / "tasks.db", directory=folder)
    if kind == "postgres":
        return PostgresBackend(os.environ["TAO_TEST_PG"], directory=folder)
    return JsonlBackend(folder)


def _write(root: Path, path: Path, kind: str, planned: bool) -> int:
    store = SessionStore(path, cwd=str(root), backend=_backend(root, kind))
    board = TeamBoard(session=store, enabled=True)
    if not planned:
        _plan(board)
    for i in range(10):
        task = board.claim(task_id=f"step{i}", expected_revision=1, owner="agent").task
        board.complete(task_id=task.id, expected_revision=task.revision, owner="agent")
    assert sum(e.type == "team/task" for e in store.events()) == 22
    return board.revision


def _plan(board: TeamBoard) -> None:
    board.add(subject="root", task_id="root")
    board.plan([{"id": f"step{i}", "subject": str(i), "parent_id": "root"} for i in range(10)])


@pytest.mark.parametrize(
    ("kind", "planned"),
    [("jsonl", False), ("jsonl", True), ("sqlite", False), ("postgres", True), ("redis", False)],
)
def test_external_completion_reaches_web_and_client_without_polling(
    tmp_path: Path, kind: str, planned: bool
) -> None:
    if kind == "postgres" and not os.getenv("TAO_TEST_PG"):
        pytest.skip("TAO_TEST_PG not set")
    if kind == "redis" and not os.getenv("TAO_TEST_REDIS"):
        pytest.skip("TAO_TEST_REDIS not set")
    backend = _backend(tmp_path, kind)
    path = workspace_sessions_dir(backend.directory, tmp_path) / ("a" * 32 + ".jsonl")
    if planned:
        _plan(
            TeamBoard(session=SessionStore(path, cwd=str(tmp_path), backend=backend), enabled=True)
        )
    options = ServeOptions(
        cwd=str(tmp_path),
        session_path=str(path),
        session_backend=backend,
        provider="faux",
        model="faux-1",
        relay=RedisRelay(os.environ["TAO_TEST_REDIS"], prefix=uuid4().hex)
        if kind == "redis"
        else None,
    )
    with closing(build_app(options, stream=FauxStream([]), err=StringIO())) as app:
        before = app.client_request({"method": "snapshot"})
        cursor = app.events.latest_id
        with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
            revision = pool.submit(_write, tmp_path, path, kind, planned).result(timeout=20)
        deadline = monotonic() + 6
        while True:
            assert app.events.wait_for_events(cursor, max(0, deadline - monotonic()))
            events = app.events.events_since(cursor)
            if any(
                e.type == "tasks_changed" and e.data.get("revision") == revision for e in events
            ):
                break
            cursor = events[-1].id or 0
        after = app.client_request(
            {
                "method": "snapshot",
                "revision": before["revision"],
                "task_cursor": before["task_cursor"],
            }
        )
        tasks = after["tasks"]
        assert isinstance(tasks, list) and len(tasks) == 11
        assert all(isinstance(t, dict) and t["status"] == "completed" for t in tasks)
        assert (
            app.client_request(
                {
                    "method": "snapshot",
                    "revision": after["revision"],
                    "task_cursor": after["task_cursor"],
                }
            )["tasks"]
            is None
        )
        assert "tasks" not in app.overview(tasks=False)
        data = app.overview()
        assert data["session_id"] == "a" * 32
        assert data["task_revision"] == revision
        assert isinstance(data["tasks"], list) and len(data["tasks"]) == 11
        assert isinstance(data["task_history"], list) and len(data["task_history"]) == 31
        if kind == "jsonl":
            assert task_path(path).is_relative_to(tmp_path / "tasks" / "workspaces")
            assert json.loads(task_path(path).read_text())["revision"] == revision


def _claim(path: Path, owner: str) -> bool:
    board = TeamBoard(session=SessionStore(path, cwd=str(path.parent)), enabled=True)
    try:
        board.claim(task_id="item", owner=owner, expected_revision=1)
        return True
    except TeamBoardError as exc:
        assert exc.reason == "STALE_REVISION"
        return False


def test_only_one_process_can_claim(tmp_path: Path) -> None:
    path = tmp_path / "same.jsonl"
    session = SessionStore(path, cwd=str(tmp_path))
    board = TeamBoard(session=session, enabled=True)
    board.add(subject="claim", task_id="item")
    with ProcessPoolExecutor(2, mp_context=get_context("spawn")) as pool:
        wins = list(pool.map(_claim, [path, path], ["one", "two"]))
    assert sum(wins) == 1
    with pytest.raises(TeamBoardError, match="STALE_REVISION"):
        board.claim(task_id="item", owner="old", expected_revision=1)
    assert board.list()[0].owner in {"one", "two"}
    assert [e.seq for e in session.events()] == [1, 2]


def test_json_rebuild_after_crash_and_old_writer(tmp_path: Path) -> None:
    path = tmp_path / "old.jsonl"

    def open_board() -> TeamBoard:
        return TeamBoard(session=SessionStore(path, cwd=str(tmp_path)), enabled=True)

    board = open_board()
    _plan(board)
    snapshot = task_path(path)
    original = snapshot.read_bytes()
    snapshot.write_text("broken")
    assert open_board().history() == board.history()
    assert snapshot.read_bytes() == original
    with patch("agent.task_store.os.replace", side_effect=OSError("disk full")):
        board.claim(task_id="step0", owner="one", expected_revision=1)
    assert snapshot.read_bytes() == original
    recovered = open_board()
    assert recovered.list() == board.list()
    assert recovered.has_plan
    assert not SessionStore(path, cwd=str(tmp_path)).is_empty()
    updated = board.complete(task_id="step0", owner="one", expected_revision=2)
    snapshot.write_bytes(original)
    store = SessionStore(path, cwd=str(tmp_path))
    store.append_event(task_event(updated, "complete"))
    assert recovered.refresh()
    assert recovered.list() == board.list()
    assert not recovered.refresh()
    assert recovered.revision == store.events()[-1].seq


@pytest.mark.parametrize("kind", ["jsonl", "sqlite", "postgres"])
def test_parallel_workers_finish_without_losing_sibling_or_branch(
    tmp_path: Path, kind: str
) -> None:
    if kind == "postgres" and not os.getenv("TAO_TEST_PG"):
        pytest.skip("TAO_TEST_PG not set")
    path = tmp_path / "workers.jsonl"
    store = SessionStore(path, cwd=str(tmp_path), backend=_backend(tmp_path, kind))
    first = store.append_message(UserMessage(content="first", timestamp=1))
    store.append_message(UserMessage(content="second", timestamp=2))
    store.checkout(first.id)
    board = TeamBoard(session=store, enabled=True)
    board.plan([{"id": "a", "subject": "one"}, {"id": "b", "subject": "two"}])
    other = TeamBoard(
        session=SessionStore(path, cwd=str(tmp_path), backend=_backend(tmp_path, kind)),
        enabled=True,
    )
    a = board.claim(task_id="a", owner="alice", expected_revision=1).task
    b = other.claim(task_id="b", owner="bob", expected_revision=1).task
    with pytest.raises(TeamBoardError, match="WRONG_STATUS"):
        other.close_all()
    board.complete(task_id="a", owner="alice", expected_revision=a.revision)
    other.complete(task_id="b", owner="bob", expected_revision=b.revision)
    assert board.refresh()
    assert [t.status for t in board.list()] == ["completed", "completed"]
    assert store.leaf == first.id
    assert [e.seq for e in store.events()] == list(range(1, 8))
    with pytest.raises(OSError):
        store.backend.discard(path, protect_tasks=True)
    assert store.backend.exists(path)


def test_notification_failure_does_not_repeat_committed_changes(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "notify.jsonl", cwd=str(tmp_path))
    board = TeamBoard(session=session, enabled=True)

    def disconnected() -> None:
        raise ConnectionError("offline")

    board.on_change = disconnected
    task = board.add(task_id="committed", subject="once")
    assert len(session.events()) == 1
    assert board.list() == [task]
    assert TeamBoard(session=session).list() == [task]


def test_stale_close_cannot_retire_another_session(tmp_path: Path) -> None:
    path = tmp_path / "lead.jsonl"
    backend = JsonlBackend(tmp_path / "sessions")
    store = SessionStore(path, cwd=str(tmp_path), backend=backend)
    board = TeamBoard(session=store, enabled=True)
    board.add(task_id="item", subject="first")
    options = ServeOptions(
        cwd=str(tmp_path),
        session_path=str(path),
        session_backend=backend,
        provider="faux",
        model="faux-1",
    )
    with closing(build_app(options, stream=FauxStream([]), err=StringIO())) as app:
        initial = app.overview()
        close = {"session_id": initial["session_id"], "task_revision": initial["task_revision"]}
        with pytest.raises(WebRequestError):
            app.close_tasks({**close, "session_id": "other"})
        board.add(task_id="second", subject="new item")
        with pytest.raises(WebRequestError):
            app.close_tasks(close)
        rows = app.overview()["tasks"]
        assert isinstance(rows, list) and len(rows) == 2


@pytest.mark.parametrize("kind", ["jsonl", "sqlite", "postgres"])
def test_replaced_session_rejects_previous_writer_at_same_revision(
    tmp_path: Path, kind: str
) -> None:
    if kind == "postgres" and not os.getenv("TAO_TEST_PG"):
        pytest.skip("TAO_TEST_PG not set")
    backend = _backend(tmp_path, kind)
    path = tmp_path / "replaced.jsonl"
    old = TeamBoard(session=SessionStore(path, cwd=str(tmp_path), backend=backend), enabled=True)
    old.add(subject="old", task_id="same")
    backend.discard(path)
    current = TeamBoard(
        session=SessionStore(path, cwd=str(tmp_path), backend=backend), enabled=True
    )
    current.add(subject="new", task_id="same")
    assert current.revision == old.revision
    with pytest.raises(TeamBoardError, match="STALE_REVISION"):
        old.claim(task_id="same", owner="late", expected_revision=1)
    assert old.list() == current.list()
    assert not current.refresh()
    assert current.ready("same").subject == "new"
