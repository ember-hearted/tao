from __future__ import annotations

import os
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from types import SimpleNamespace

import pytest

from agent.session import JsonlBackend, SessionStore
from agent.sql_sessions import PostgresBackend, SQLiteBackend, task_channel_key
from agent.task_notify import database_event_triggers, watch_tasks
from agent.team import TeamBoard


def test_watch_session_replaced_or_appended(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "session.jsonl"
    other = path.with_name("other.jsonl")
    changed = Event()
    stop = watch_tasks(JsonlBackend(tmp_path), path, changed.set)
    try:
        other.write_text("hello")
        assert not changed.wait(0.1)
        other.replace(path)
        assert changed.wait(3)
        changed.clear()
        with path.open("a") as stream:
            stream.write("world")
        assert changed.wait(3)
    finally:
        stop()
    stop()
    changed.clear()
    path.unlink()
    assert not changed.wait(0.1)


def test_database_event_filter_ignores_empty_wal_and_side_files(tmp_path: Path) -> None:
    database = tmp_path / "test.db"
    wal = tmp_path / "test.db-wal"
    assert database_event_triggers((database,), database, wal)
    assert not database_event_triggers((tmp_path / "test.db-journal",), database, wal)
    assert not database_event_triggers((tmp_path / "test.db-shm",), database, wal)
    assert not database_event_triggers((wal,), database, wal)
    wal.write_bytes(b"")
    assert not database_event_triggers((wal,), database, wal)
    wal.write_bytes(b"x" * 32)
    assert not database_event_triggers((wal,), database, wal)
    wal.write_bytes(b"x" * 33)
    assert database_event_triggers((wal,), database, wal)
    assert database_event_triggers((wal,), database, None) is False


@pytest.mark.parametrize("wal", [False, True])
def test_watch_database_notices_updates(tmp_path: Path, wal: bool) -> None:
    backend = SQLiteBackend(tmp_path / "test.db", directory=tmp_path)
    path = tmp_path / "session.jsonl"
    backend.touch(path)
    with closing(sqlite3.connect(backend.database)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        changed = Event()
        stop = watch_tasks(backend, path, changed.set)
        try:
            # macOS 的 FSEvents 会回放启动前的事件, 先丢掉再等写入。
            changed.clear()
            db.execute("UPDATE tao_sessions SET updated=1")
            db.commit()
            assert changed.wait(3)
        finally:
            stop()


def test_listener_recovers_and_ignores_other_sessions(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    ready = Queue[bool]()
    notifications = Queue[str]()
    closed = Event()

    class Listener(PostgresBackend):
        def __init__(self) -> None:
            self.failed = False

        @contextmanager
        def listen_tasks(self) -> Generator[Listener]:
            if not self.failed:
                self.failed = True
                raise OSError("offline")
            try:
                yield self
            finally:
                closed.set()

        def execute(self, query: str) -> None:
            assert query == "LISTEN tao_tasks"

        def notifies(self, *, timeout: float) -> Generator[SimpleNamespace]:
            try:
                yield SimpleNamespace(payload=notifications.get(timeout=timeout))
            except Empty:
                return

    stop = watch_tasks(Listener(), path, lambda: ready.put(True))
    try:
        assert ready.get(timeout=3)
        notifications.put(task_channel_key(tmp_path / "another.jsonl"))
        with pytest.raises(Empty):
            ready.get(timeout=0.1)
        notifications.put(task_channel_key(path))
        assert ready.get(timeout=3)
    finally:
        stop()
    assert closed.wait(1)


def test_postgres_notifies_committed_tasks(tmp_path: Path) -> None:
    if not (dsn := os.getenv("TAO_TEST_PG")):
        pytest.skip("TAO_TEST_PG not set")
    backend = PostgresBackend(dsn, directory=tmp_path)
    path = tmp_path / "session.jsonl"
    board = TeamBoard(session=SessionStore(path, backend=backend, cwd=str(tmp_path)), enabled=True)
    changed = Event()
    stop = watch_tasks(backend, path, changed.set)
    try:
        assert changed.wait(5)
        changed.clear()
        board.add(subject="watch", task_id="first")
        assert changed.wait(5)
        recovered = TeamBoard(session=SessionStore(path, backend=backend, cwd=str(tmp_path)))
        assert [task.id for task in recovered.list()] == ["first"]
    finally:
        stop()
