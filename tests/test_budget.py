import pytest

from tao.ai.types import Chunk, Message, Request, Usage
from tao.app.cli import main
from tao.coding.tools import workspace
from tao.runtime.budget import Metered
from tao.runtime.context import prune, summarizer
from tao.runtime.store import Store


async def test_meter():
    async def success(r):
        yield Chunk(text="summary", usage=Usage(input=20, output=10), finish="stop")

    s = Store()
    measured = Metered(success, s.db, "a", 1000)
    assert await summarizer(measured)([Message(role="user", content="hi")]) == "summary"
    assert measured.spent == 30
    with pytest.raises(PermissionError):
        async for _ in measured(Request(messages=())):
            pass
    assert measured.spent == 30
    assert Metered(success, s.db, "b", 1000).spent == 0


async def test_estimated():
    async def fail(r):
        yield Chunk(text="partial")
        raise ValueError

    m = Metered(fail, Store().db, "a", 10000)
    with pytest.raises(ValueError):
        async for _ in m(Request(messages=())):
            pass
    assert m.spent >= 2048


def test_prune():
    m = Message(role="toolResult", content="long")
    r = Request(messages=(m, m))
    assert prune(r, 1, 2).messages[0] != m
    assert prune(r, 1, 2).messages[1] == m


def test_cli(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv", ["tao", "--db", ":memory:", "--provider", "echo", "hello"]
    )
    main()
    assert capsys.readouterr().out == "hello\n"


async def test_files(tmp_path):
    read, write, edit = workspace(tmp_path)
    await write.execute(dict(path="a/b", content="foo"), None)
    await edit.execute(dict(path="a/b", old="foo", new="new"), None)
    assert await read.execute(dict(path="a/b"), None) == "new"
    (tmp_path / "link").symlink_to(tmp_path.parent)
    with pytest.raises(PermissionError):
        await write.execute(dict(path="link/b", content="bad"), None)
