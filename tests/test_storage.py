from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent.session import JsonlBackend, SessionBackend, SessionStore
from agent.sql_sessions import PostgresBackend, SQLiteBackend
from ai.message import UserMessage


@pytest.fixture(params=["jsonl", "sqlite", "postgres"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> SessionBackend:
    if request.param == "sqlite":
        return SQLiteBackend(tmp_path / "test.db", directory=tmp_path)
    if request.param == "postgres":
        if not (dsn := os.getenv("TAO_TEST_PG")):
            pytest.skip("TAO_TEST_PG not set")
        return PostgresBackend(dsn, directory=tmp_path)
    return JsonlBackend(tmp_path)


def test_session_backend(backend: SessionBackend) -> None:
    path = backend.directory / "a.jsonl"
    session = SessionStore(path, backend=backend, cwd="repo")
    first = session.append_message(UserMessage(content="one", timestamp=1))
    session.append_message(UserMessage(content="two", timestamp=2))
    fork = session.fork(first.id)
    assert len(SessionStore(fork.path, backend=backend, cwd="repo").messages()) == 1
    assert len(backend.files()) == 2
    renamed = path.with_name("b.jsonl")
    backend.rename(path, renamed)
    reopened = SessionStore(renamed, backend=backend, cwd="repo")
    assert reopened.header == session.header
    assert reopened.messages() == session.messages()
    assert reopened.recover().events == session.events()
    assert not backend.exists(path)
    backend.delete(renamed)
    assert not backend.exists(renamed)


def test_concurrent_append(backend: SessionBackend) -> None:
    path = backend.directory / "concurrent.jsonl"

    def append(i: int) -> None:
        SessionStore(path, backend=backend, cwd="repo").append_message(
            UserMessage(content=str(i), timestamp=i)
        )

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(append, range(12)))
    assert [e.seq for e in SessionStore(path, cwd="repo", backend=backend).events()] == list(
        range(1, 13)
    )
