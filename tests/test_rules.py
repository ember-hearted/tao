from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent.permissions import Permissions
from ai.message import JsonValue
from ai.path import PathContext
from ai.tool import ToolCategory


def check(
    root: Path, category: ToolCategory, name: str, args: dict[str, JsonValue], ask: bool
) -> None:
    confirm = AsyncMock(return_value=True)
    path = PathContext.from_cwd(str(root))
    policy = Permissions(mode="workspace-write", approvals={name: "allow"}, confirm=confirm)
    assert asyncio.run(policy.authorize(category, name, args, path)) is None
    if ask:
        confirm.assert_awaited_once_with(name, args)
        unattended = Permissions(mode="workspace-write")
        assert asyncio.run(unattended.authorize(category, name, args, path))
    else:
        confirm.assert_not_called()


@pytest.mark.parametrize(
    "category,name", [("read", "read"), ("read", "grep"), ("write", "write"), ("write", "edit")]
)
def test_paths(tmp_path: Path, category: ToolCategory, name: str) -> None:
    work = tmp_path / "work"
    work.mkdir()
    for local in ("x", "src/a.py", str(work / "notes"), (work / "notes").as_uri()):
        check(work, category, name, {"path": local}, False)
    for risky in (
        "../x",
        "@../x",
        tmp_path.as_uri(),
        ".env.local",
        ".git/config",
        ".tao/key",
        "~/.ssh/id_rsa",
    ):
        check(work, category, name, {"path": risky}, True)


def test_special_calls(tmp_path: Path) -> None:
    check(tmp_path, "read", "ls", {}, False)
    check(tmp_path, "exec", "remote.run", {}, True)
    check(tmp_path, "write", "publish", {}, True)
    check(tmp_path, "write", "write", {"temporary": True, "path": "demo.py"}, False)
    check(tmp_path, "write", "write", {"temporary": True, "path": "../demo.py"}, True)


def test_symlink(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    try:
        (work / "alias").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlink unavailable")
    check(work, "read", "read", {"path": "alias/note"}, True)
    check(work, "write", "edit", {"path": "alias/note"}, True)
    check(work, "exec", "bash", {"command": "cat alias/note"}, True)


@pytest.mark.parametrize(
    "command",
    ["pwd", "git status", "uv run pytest -q", "echo ok>note", "cat 'a b'", "mkdir -p src"],
)
def test_local_bash(tmp_path: Path, command: str) -> None:
    check(tmp_path, "exec", "bash", {"command": command}, False)


@pytest.mark.parametrize(
    "command",
    [
        "echo hi && pwd",
        "ls; cat ../x",
        "ls | wc",
        "cat .env",
        "cat .tao/config",
        "echo $TOKEN",
        "echo ok>../x",
        "cat /etc/passwd",
        "git push",
        "echo $(pwd)",
        "echo 'bad",
        "curl example.org",
        "rm -rf src",
        "ls\npwd",
        "bash -c pwd",
        "cat ~/.ssh/config",
        "cat 'C:/private/data'",
    ],
)
def test_risky_bash(tmp_path: Path, command: str) -> None:
    check(tmp_path, "exec", "bash", {"command": command}, True)
