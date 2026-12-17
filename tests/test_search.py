import json

import jsonschema
import pytest

from tao.tools.search import MAX_FILE, MAX_OUTPUT, search_tools


@pytest.fixture
def search(tmp_path):
    tools = {tool.name: tool for tool in search_tools(tmp_path)}
    assert set(tools) == {"ls", "find", "grep"}
    for tool in tools.values():
        assert tool.read_only and tool.category == "read" and tool.prompt_snippet
        jsonschema.Draft202012Validator.check_schema(tool.parameters)

    async def run(name, **kwargs):
        tool = tools[name]
        jsonschema.validate(kwargs, tool.parameters)
        result = await tool.execute(kwargs, None)
        assert set(result) == {"count", "truncated", "items"}
        assert result["count"] == len(result["items"])
        assert len(json.dumps(result, ensure_ascii=False).encode()) <= MAX_OUTPUT
        return result

    return run


async def test_nested_ignore(tmp_path, search):
    (tmp_path / ".gitignore").write_text("build/\n*.log\n/root.txt\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app/.gitignore").write_text("!visible.log\n/root.txt\n")
    for name in ["build", ".git", ".tao"]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "secret").write_text("secret")
    for name in ["root.txt", "app/root.txt", "app/visible.log", "app/debug.log"]:
        (tmp_path / name).write_text("secret")
    assert (await search("ls"))["items"] == [
        dict(path=".gitignore", kind="file"),
        dict(path="app", kind="directory"),
    ]
    assert (await search("find", pattern="*.log"))["items"] == [
        dict(path="app/visible.log", kind="file")
    ]
    assert (await search("grep", pattern="secret"))["items"] == [
        dict(path="app/visible.log", line=1, text="secret")
    ]
    for name in ["build", ".git", ".tao", "app/debug.log", "root.txt"]:
        with pytest.raises(PermissionError):
            await search("grep", path=name, pattern="secret")


async def test_grep(tmp_path, search):
    (tmp_path / "demo.txt").write_text("One\nTwo.你好\nThree")
    (tmp_path / "demo.bin").write_bytes(b"Two\x00")
    (tmp_path / "bad").write_bytes(b"Two\xff")
    assert (await search("grep", pattern="^two", ignore_case=True))["items"] == [
        dict(path="demo.txt", line=2, text="Two.你好")
    ]
    assert (await search("grep", path="demo.txt", pattern=".", literal=True))[
        "count"
    ] == 1
    assert not (await search("grep", pattern="Two", glob="*.md"))["items"]


async def test_boundaries(tmp_path, search):
    (tmp_path / "public").mkdir()
    (tmp_path / "public/file.txt").write_text("visible")
    (tmp_path / ".gitignore").symlink_to(tmp_path / "public/file.txt")
    (tmp_path / "out").symlink_to(tmp_path.parent)
    (tmp_path / "again").symlink_to(tmp_path)
    assert (await search("ls", path="public"))["items"] == [
        dict(path="public/file.txt", kind="file")
    ]
    assert (await search("find", pattern="*"))["count"] == 1
    for path in ["..", str(tmp_path.parent), "out", "again/public", "public/../out"]:
        with pytest.raises(PermissionError):
            await search("ls", path=path)


async def test_limit(tmp_path, search):
    (tmp_path / "one").touch()
    assert not (await search("ls", limit=1))["truncated"]
    (tmp_path / "two").touch()
    assert (await search("ls", limit=1))["truncated"]
    with pytest.raises(jsonschema.ValidationError):
        await search("ls", limit=0)
    with pytest.raises(jsonschema.ValidationError):
        await search("find", pattern="*", unknown=True)


async def test_bytes_and_context(tmp_path, search):
    (tmp_path / "long").write_text("中" * 1000 + "tail")
    result = await search("grep", pattern="tail")
    assert result["truncated"] and result["items"][0]["text"].endswith("tail")
    (tmp_path / "long").write_text(("文" * 400 + "\n") * 100)
    result = await search("grep", pattern="文")
    assert result["truncated"] and 0 < result["count"] < 100
    (tmp_path / "long").write_bytes(b"x" * (MAX_FILE + 1))
    assert (await search("grep", pattern="x"))["truncated"]
