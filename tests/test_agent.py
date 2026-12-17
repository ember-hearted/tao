import asyncio

import pytest

from tao.agent.loop import Agent
from tao.ai.types import Chunk, Message, Tool, ToolCall
from tao.app.cli import echo
from tao.coding.tools import workspace
from tao.runtime.skills import Extension, skills
from tao.runtime.store import Store
from tao.runtime.team import Board, Team


async def sink(*args, **kwargs):
    pass


def call(name, args=None, index=0):
    return ToolCall(id=str(index), name=name, arguments=args or {})


def script(*steps):
    requests = []

    async def stream(r):
        requests.append(r)
        step = steps[len(requests) - 1]
        if isinstance(step, str):
            yield Chunk(text=step, finish="stop")
        else:
            yield Chunk(calls=step, finish="toolUse")

    return stream, requests


async def test_skill(tmp_path):
    path = tmp_path / "local"
    path.mkdir()
    (path / "SKILL.md").write_text(
        "---\nname: local\ndescription: Read\n---\nonly local"
    )
    (tmp_path / "demo").write_text("tao")
    p, req = script(
        [call("load_skill", {"name": "local"})], [call("read", {"path": "demo"})], "ok"
    )
    a = Agent(p, Store())
    skills(a, tmp_path, {"local": workspace(tmp_path)[:1]})
    assert await a.run("hi", sink) == "ok"
    assert len(req[0].tools) == 1 and len(req[1].tools) == 2
    assert req[-1].messages[-1].content == "tao"


@pytest.mark.parametrize(
    "name,args",
    [
        ("write", {"path": "a", "content": "hi"}),
        ("read", {"path": "../foo"}),
        ("read", {}),
        ("missing", {}),
    ],
)
async def test_deny(name, args, tmp_path):
    p, req = script([call(name, args)], "error")
    await Agent(p, Store(), tools=workspace(tmp_path)).run("go", sink)
    assert req[-1].messages[-1].is_error
    assert not (tmp_path / "a").exists()


async def test_branch(tmp_path):
    db = tmp_path / "t.db"
    s = Store(db)
    a = Agent(echo, s, "one")
    await a.run("first", sink)
    key = s.leaf("one")
    await a.run("second", sink)
    old = s.leaf("one")
    s.close()
    s = Store(db)
    s.branch("one", key)
    await Agent(echo, s, "one").run("other", sink)
    assert s.messages("one")[-1][1].content == "other"
    s.branch("one", old)
    assert s.messages("one")[-1][1].content == "second"
    with pytest.raises(KeyError):
        s.branch("two", old)


async def test_compact():
    a = Agent(echo, Store(), window=1200, max_tokens=100)
    for i in range(7):
        await a.run("问" * 100 + str(i), sink)
    rows = a.store.history(a.session)
    assert sum(k == "message" for _, k, _ in rows) == 14
    assert any(k == "summary" for _, k, _ in rows)
    assert len(a.store.messages(a.session)) < 14


async def test_limit():
    with pytest.raises(ValueError):
        await Agent(echo, Store(), window=250, max_tokens=50).run("文" * 300, sink)


@pytest.mark.parametrize("read_only,expected", [(True, 2), (False, 1)])
async def test_parallel(read_only, expected):
    active = peak = 0

    async def execute(args, update):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await update("partial")
        await asyncio.sleep(0)
        active -= 1

    async def permit(*args):
        return True

    t = Tool(
        name="x", read_only=read_only, parameters={}, description="", execute=execute
    )
    p, _ = script([call("x", index=i) for i in range(4)], "done")
    await Agent(p, Store(), tools=[t], parallel=2, authorize=permit).run("go", sink)
    assert peak == expected


async def test_cancel():
    ready = asyncio.Event()

    async def execute(*args):
        ready.set()
        await asyncio.Event().wait()

    t = Tool(name="x", read_only=True, parameters={}, description="", execute=execute)
    p, _ = script([call("x")])
    a = Agent(p, Store(), tools=[t])
    task = asyncio.create_task(a.run("test", sink))
    await asyncio.wait_for(ready.wait(), 1)
    a.abort()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert a.store.messages(a.session)[-1][1].is_error


async def test_queue():
    p, req = script("a", "b", "c")
    a = Agent(p, Store())
    a.steer("interrupt")
    a.follow_up("after")
    assert await a.run("first", sink) == "c"
    assert [r.messages[-1].content for r in req] == ["first", "interrupt", "after"]


async def test_team():
    s = Store()
    a = Agent(echo, s)
    a.save(Message(role="user", content="private"))
    team = Team(a, lambda key: Agent(echo, s, key))
    key = team.spawn("child")
    fork = team.spawn("copy", fork=True)
    await team.wait()
    assert len(s.messages(key)) == 2
    assert len(s.messages(fork)) == 3
    assert s.history(a.session)[-1][1] == "notice"


def test_board():
    board = Board(Store(), "a")
    one = board.create("a")
    two = board.create("b", [one])
    with pytest.raises(ValueError):
        board.transition(two, "owner", 0, "claimed")
    board.transition(one, "owner", 0, "claimed")
    with pytest.raises(ValueError):
        board.transition(one, "owner", 0, "done")
    with pytest.raises(PermissionError):
        board.transition(one, "other", 1, "done")
    board.transition(one, "owner", 1, "done")
    board.transition(two, "owner", 0, "claimed")
    assert board.tasks()[two].owner == "owner"


def test_atomic_extension():
    ext = Extension()
    ext.tools = workspace(".")
    ext.hooks = [("unknown", sink)]
    a = Agent(echo, Store())
    with pytest.raises(ValueError):
        ext.install(a)
    assert not a.tools
