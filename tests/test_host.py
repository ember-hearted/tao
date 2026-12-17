import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import jsonschema
import pytest

from tao.runtime.host import Host


@pytest.mark.parametrize(
    "data",
    [
        {},
        dict(at="2029-01-01"),
        dict(at="2000-01-01T00:00Z"),
        dict(at="2029-01-01T00:00Z", after_seconds=1),
        dict(after_seconds=0),
        dict(after_seconds=True),
        dict(after_seconds=2, every_seconds=15),
        dict(after_seconds=2, target="somebody"),
        dict(after_seconds=2, target="this_session"),
        dict(after_seconds=2, destination="other"),
    ],
)
def test_invalid(data):
    h = Host(clock=lambda: 1700000000)
    with pytest.raises(ValueError):
        h.schedule(title="demo", text="demo", **data)
    assert h.jobs() == []
    h.close()


@pytest.mark.parametrize("target", ["new", "new_once", "this_session"])
async def test_channel(tmp_path, target):
    path = tmp_path / "state.db"
    now = 1700000000
    h = Host(path, clock=lambda: now)
    session = "origin"
    tools = {t.name: t for t in h.tools(lambda: session)}
    for tool in tools.values():
        jsonschema.Draft202012Validator.check_schema(tool.parameters)
    at = datetime.fromtimestamp(now + 1, UTC).isoformat()
    job = await tools["schedule_create"].execute(
        dict(title="cron", text="work", at=at, every_seconds=60, target=target), None
    )
    session = "other"
    assert "session_id" not in job
    assert h.jobs() == [job]
    assert not h.dispatch_due()
    now += 10
    assert h.dispatch_due() == 1 and not h.dispatch_due()
    assert h.store.receipts()[0]["state"] == "pending"
    h.close()
    h = Host(path, clock=lambda: now)
    deliver = AsyncMock(return_value="ok")
    assert await h.consume(deliver)
    assert h.store.receipts()[0]["answer"] == "ok"
    now += 200
    assert await h.tick(deliver)
    first, second = [c.args for c in deliver.await_args_list]
    assert first[1].source == "schedule" and first[1].content == "work"
    assert first[1].source_id != second[1].source_id
    assert (first[0] == second[0]) == (target != "new")
    assert (first[0] == "origin") == (target == "this_session")
    assert h.store.cancel(job["id"])
    assert not h.jobs()
    h.close()


async def test_repeat_and_fencing(tmp_path):
    path = tmp_path / "jobs.db"
    h = Host(path, clock=lambda: 1)
    other = Host(path)
    h.schedule(title="demo", text="x", after_seconds=1, every_seconds=60)
    h.store.dispatch_due(2)
    stale = h.store.claim(2)
    assert other.store.claim(10) is None
    fresh = other.store.claim(302)
    h.store.settle(stale, 303)
    assert other.store.claim(304) is None
    other.store.settle(fresh, 320)
    assert h.store.dispatch_due(361) == 1
    assert h.store.dispatch_due(361) == 0
    assert h.store.claim(361).due == 62
    assert h.store.dispatch_due(362) == 1
    assert h.store.claim(362)
    h.close()
    other.close()


async def test_inbound_and_retry(tmp_path):
    now = 100
    im = AsyncMock()
    im.send.side_effect = [OSError, None]
    h = Host(tmp_path / "messages.db", clock=lambda: now, adapters={"local": im})
    h.bind("local", "bob", "a")
    with pytest.raises(ValueError):
        h.bind("local", "bob", "b")
    with pytest.raises(PermissionError):
        h.receive("local", "eve", "x", "msg")
    assert h.receive("local", "bob", "x", "msg")
    assert not h.receive("local", "bob", "x", "msg")
    deliver = AsyncMock(return_value="response")
    assert await h.tick(deliver)
    assert await h.tick(deliver)
    assert not await h.tick(deliver)
    now += 2
    assert await h.tick(deliver)
    assert im.send.await_count == 2
    assert im.send.await_args_list[0] == im.send.await_args_list[1]
    assert (
        deliver.await_args.args[0] == "a"
        and deliver.await_args.args[1].content == "msg"
    )
    assert [m["text"] for m in h.store.history("a")] == ["msg", "response"]
    assert not h.store.history("b")
    assert h.store.routes("a") == [dict(channel="local", peer="bob")]
    with pytest.raises(PermissionError):
        h.send("b", channel="local", peer="bob", text="x")
    h.send("a", channel="local", peer="bob", text="ok")
    assert await h.tick(deliver)
    assert im.send.await_args.args == ("bob", "ok")
    h.close()


async def test_serve_stops_after_failures():
    now = 0
    h = Host(clock=lambda: now)
    h.schedule(title="test", text="x", after_seconds=1)
    deliver = AsyncMock(side_effect=ValueError)
    now += 100
    assert await h.tick(deliver)
    now += 100
    assert not await h.tick(deliver)
    assert not h.jobs() and h.store.receipts()[0]["state"] == "failed"
    deliver.assert_awaited_once()
    h.schedule(title="test", text="x", after_seconds=1)
    now += 10
    ready = asyncio.Event()

    async def accept(session, text):
        ready.set()
        return "ok"

    task = asyncio.create_task(h.serve(accept))
    await asyncio.wait_for(ready.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    h.close()


async def test_queue_independent_of_model():
    now = 1
    host = Host(clock=lambda: now)
    host.schedule(
        title="standing", text="x", after_seconds=1, every_seconds=60, target="new_once"
    )
    now = 2
    assert host.dispatch_due() == 1
    now += 180
    assert host.dispatch_due() == 0
    await host.consume(AsyncMock(return_value="hello"))
    assert host.dispatch_due() == 1
    assert not host.dispatch_due()
    assert host.store.receipts()[-1]["answer"] == "hello"
    host.close()


async def test_no_session_lookup_for_default():
    h = Host()

    def unbound():
        raise AssertionError("unexpected session access")

    tools = {t.name: t for t in h.tools(unbound)}
    job = await tools["schedule_create"].execute(
        dict(title="sample", text="test", after_seconds=60), None
    )
    assert job["target"] == "new"
    assert await tools["schedule_list"].execute({}, None) == [job]
    assert await tools["schedule_cancel"].execute({"id": job["id"]}, None)
    h.close()


def test_previous_timer_keeps_original_destination(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
 CREATE TABLE deliveries(
    id TEXT PRIMARY KEY,session TEXT,due REAL,text TEXT,kind TEXT,title TEXT,
    shared INTEGER,period INTEGER,channel TEXT,peer TEXT,attempt INTEGER,
    token TEXT,ready REAL,state TEXT DEFAULT 'pending'
 );
 INSERT INTO deliveries VALUES ('legacy','existing',20,'hello','timer','old',1,0,'','',0,'',20,'pending');
 """)
    db.close()
    for _ in range(2):
        host = Host(path, clock=lambda: 10)
        assert len(host.jobs()) == 1 and host.jobs()[0]["target"] == "this_session"
        host.close()
    host = Host(path, clock=lambda: 21)
    assert host.dispatch_due() == 1
    assert host.store.receipts()[0]["destination"] == "existing"
    assert not host.dispatch_due()
    host.close()
