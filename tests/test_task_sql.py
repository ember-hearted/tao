from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from agent.entry import Event, SessionHeader
from agent.sql_sessions import PostgresBackend, SQLiteBackend
from agent.task_store import TaskConflict, TaskSnapshot

type Database = SQLiteBackend | PostgresBackend


@pytest.fixture(params=["sqlite", "postgres"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Database:
    if request.param == "sqlite":
        return SQLiteBackend(tmp_path / "test.db", directory=tmp_path)
    if not (dsn := os.getenv("TAO_TEST_PG")):
        pytest.skip("TAO_TEST_PG not set")
    return PostgresBackend(dsn, directory=tmp_path)


HEADER = SessionHeader(id="shared", at="", cwd="repo")
TASK = Event(type="team/task", seq=None, at="", payload={}, id="task", parent_id=None)


def project(event: Event) -> TaskSnapshot:
    assert event.seq is not None
    return TaskSnapshot(HEADER.id, event.seq, event.payload)


def cached(session_id: str, events: list[Event]) -> TaskSnapshot:
    pytest.fail("a current task snapshot should load without replay")


def test_sql_task_cache_backfills_and_tracks_legacy_writers(db: Database) -> None:
    path = db.directory / "legacy.jsonl"
    assert db.load_tasks(path, cached) is None
    note = replace(TASK, type="other", payload={"note": "team/task", "output": "\x00"}, seq=1)
    first = replace(TASK, seq=2, payload={"status": "pending"})
    db.install(path, HEADER, [note, first])
    events = [first]

    def rebuild(session_id: str, rows: list[Event]) -> TaskSnapshot:
        assert session_id == HEADER.id
        assert rows == events
        return project(rows[-1])

    assert db.load_tasks(path, rebuild) == project(first)
    db.append(path, note)
    assert db.load_tasks(path, cached) == project(first)
    latest = db.append(path, replace(TASK, payload={"owner": "new"}))
    events.append(latest)
    with pytest.raises(TaskConflict):
        db.append_task(path, TASK, 2, project)
    assert db.load_tasks(path, rebuild) == db.load_tasks(path, cached) == project(latest)
    if isinstance(db, SQLiteBackend):
        with closing(sqlite3.connect(db.database)) as conn, conn:
            conn.execute("UPDATE tao_task_snapshots SET snapshot='broken'")
        assert db.load_tasks(path, rebuild) == db.load_tasks(path, cached) == project(latest)
    db.discard(path)
    db.ensure_header(path, HEADER)
    assert db.load_tasks(path, cached) is None


def test_sql_task_conflict_and_failed_projection_rollback(db: Database) -> None:
    path = db.directory / "shared.jsonl"
    db.ensure_header(path, HEADER)
    first = db.append_task(path, TASK, 0, project)
    assert first.seq == 1
    db.append(path, replace(TASK, type="other"))
    barrier = Barrier(2)

    def claim(worker: str) -> Event | None:
        barrier.wait(timeout=5)
        try:
            return db.append_task(path, replace(TASK, payload={"owner": worker}), 1, project)
        except TaskConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        (winner,) = [e for e in pool.map(claim, ["one", "two"]) if e]
    assert winner.seq == 3
    assert db.load_tasks(path, cached) == project(winner)

    def fail(event: Event) -> TaskSnapshot:
        raise OSError("projection failed")

    with pytest.raises(OSError, match="projection failed"):
        db.append_task(path, TASK, 3, fail)
    assert db.load_tasks(path, cached) == project(winner)
    assert db.append_task(path, TASK, 3, project).seq == 4
    assert len(db.lines(path)) == 5
