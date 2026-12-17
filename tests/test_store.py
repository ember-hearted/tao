import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from uuid import uuid4

import pytest

from tao.ai.types import Message, ToolCall
from tao.runtime.store import PostgresStore, Replace, SessionStore, Store

DSN = os.getenv("TAO_TEST_POSTGRES")


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(
                not DSN, reason="set TAO_TEST_POSTGRES to a disposable database"
            ),
        ),
    ]
)
def open_store(request, tmp_path):
    def create():
        if request.param == "postgres":
            return PostgresStore(DSN)
        return Store(tmp_path / "test.db")

    return create


@pytest.fixture
def store(open_store):
    s = open_store()
    assert isinstance(s, SessionStore)
    yield s
    s.close()


def message(content):
    return Message(role="user", content=content)


def test_name_and_branch(store, open_store):
    session = uuid4().hex
    assert store.session_info(session)["title_source"] == "session_id"
    store.append(session, "notice", {"result": "ignore"})
    start = store.append(session, "message", asdict(message("  hello\n   world")))
    named = store.set_session_info(session, "  私人对话 ")
    assert store.session_info(session)["title"] == "私人对话"
    with pytest.raises(ValueError):
        store.set_session_info(session, " ")
    store.set_session_info(session, None)
    assert store.session_info(session) == dict(
        id=session, name=None, title="hello world", title_source="first_user"
    )
    store.branch(session, named)
    with pytest.raises(KeyError):
        store.branch("another", start)
    second = open_store()
    try:
        assert second.session_info(session)["title_source"] == "manual"
        second.branch(session, start)
        assert store.session_info(session)["title"] == "hello world"
    finally:
        second.close()


def test_shadow_history_and_reopen(store, open_store):
    s = uuid4().hex
    keys = [
        store.append(s, "message", asdict(message(text)))
        for text in ("first", "second", "third")
    ]
    merged = store.replace(s, Replace(1, 2), message("old"))
    newest = store.replace(s, Replace(1, 2), message("new"))
    assert store.surface(s)[0].source_ids == (*keys[:2], merged)
    assert store.surface(s)[0].id == newest
    with pytest.raises(ValueError):
        store.replace(s, Replace(2, 3), message("partial"))
    assert store.leaf(s) == newest
    assert store.history(s)[0][2]["content"] == "first"
    copy = uuid4().hex
    store.fork(s, copy)
    with pytest.raises(ValueError):
        store.fork(s, copy)
    store.branch(s, keys[-1])
    assert len(store.messages(s)) == 3
    second = open_store()
    try:
        assert [m.content for _, m in second.messages(copy)] == ["new", "third"]
        second.branch(s, newest)
        second.append(s, "summary", {"text": "old", "keep": keys[1]})
        assert second.messages(s)[0][0] == newest
    finally:
        second.close()


def test_invalid_range_and_hole(store):
    s = uuid4().hex
    for interval in [(0, 1), (2, 1), (True, 1), (1, 1.5)]:
        with pytest.raises(ValueError):
            Replace(*interval)
    store.append(s, "message", asdict(message("a")))
    store.set_session_info(s, "title")
    store.append(s, "message", asdict(message("b")))
    with pytest.raises(ValueError):
        store.replace(s, Replace(1, 3), message("hole"))
    with pytest.raises(ValueError):
        store.replace(s, Replace(1, 1000), message("outside"))
    assert len(store.history(s)) == 3


def test_tool_pairs(store):
    s = uuid4().hex
    store.append(s, "message", asdict(message("a")))
    call = ToolCall(id="tc", name="tool", arguments={})
    key = store.append(
        s, "message", asdict(Message(role="assistant", content="", calls=(call,)))
    )
    with pytest.raises(ValueError):
        store.replace(s, Replace(2, 2), message("pending"))
    result = store.append(
        s,
        "message",
        asdict(Message(role="toolResult", tool_call_id="tc", content="ok")),
    )
    with pytest.raises(ValueError):
        store.replace(s, Replace(3, 3), message("split"))
    store.append(s, "summary", {"keep": result, "text": "history"})
    assert store.messages(s)[1][0] == key
    store.replace(s, Replace(2, 3), message("tool called"))
    assert store.messages(s)[-1][1].content == "tool called"


def test_serialized_appends(store, open_store):
    s = uuid4().hex

    def writer(i):
        connection = open_store()
        try:
            return connection.append(s, "message", asdict(message(str(i))))
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        keys = set(pool.map(writer, range(12)))
    assert {k for k, _ in store.messages(s)} == keys
