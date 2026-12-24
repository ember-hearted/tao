from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent.session import JsonlBackend, SessionBackend, SessionStore
from agent.sql_sessions import PostgresBackend, SQLiteBackend
from agent.titles import title_from_entries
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
    session.set_session_info("改过的标题")
    reopened = SessionStore(path, backend=backend, cwd="repo")
    assert reopened.header == session.header
    assert reopened.messages() == session.messages()
    assert reopened.recover().events == session.events()
    title = title_from_entries(reopened.entries())
    assert title is not None and title.text == "改过的标题" and title.source == "info"
    assert not backend.exists(path.with_name("b.jsonl"))
    records = backend.lines(path)
    for _ in range(2):
        backend.set_archived(path, True)
        assert backend.exists(path) and backend.is_archived(path)
        assert [row[2] for row in backend.files()] == [fork.path]
        assert [row[2] for row in backend.files(archived=True)] == [path]
        assert len(backend.files(archived=None)) == 2
        assert backend.lines(path) == records
    for _ in range(2):
        backend.set_archived(path, False)
        assert not backend.is_archived(path)
        assert len(backend.files()) == 2
        assert not backend.files(archived=True)
        assert backend.lines(path) == records


def test_session_is_empty_ignores_metadata(backend: SessionBackend) -> None:
    path = backend.directory / "empty.jsonl"
    session = SessionStore(path, backend=backend, cwd="repo")
    assert session.is_empty()
    session.append_model_change("faux", "faux-1")
    assert SessionStore(path, backend=backend, cwd="repo").is_empty()
    session.append_custom("tao.management", True)
    assert SessionStore(path, backend=backend, cwd="repo").is_empty()
    session.set_session_info("只有标题")
    assert SessionStore(path, backend=backend, cwd="repo").is_empty()
    session.append_message(UserMessage(content="你好", timestamp=1))
    assert not SessionStore(path, backend=backend, cwd="repo").is_empty()


def test_discard_removes_session(backend: SessionBackend) -> None:
    path = backend.directory / "discard.jsonl"
    session = SessionStore(path, backend=backend, cwd="repo")
    session.append_message(UserMessage(content="one", timestamp=1))
    backend.set_archived(path, True)
    backend.discard(path)
    assert not backend.exists(path)
    assert backend.files(archived=None) == []
    assert backend.lines(path) == []
    backend.discard(path)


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
