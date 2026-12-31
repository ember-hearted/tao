from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent.permissions import Permissions
from ai.message import JsonValue
from ai.path import PathContext
from ai.tool import ToolCategory


def check(
    root: Path, category: ToolCategory, name: str, args: dict[str, JsonValue], allowed: bool
) -> None:
    confirm = AsyncMock(return_value=True)
    path = PathContext.from_cwd(str(root))
    policy = Permissions(mode="workspace-write", confirm=confirm)
    denied = asyncio.run(policy.authorize(category, name, args, path))
    confirm.assert_not_called()
    if allowed:
        assert denied is None
        return
    assert denied
    unattended = Permissions(mode="workspace-write")
    assert asyncio.run(unattended.authorize(category, name, args, path))


@pytest.mark.parametrize(
    "category,name", [("read", "read"), ("read", "grep"), ("write", "write"), ("write", "edit")]
)
def test_paths(tmp_path: Path, category: ToolCategory, name: str) -> None:
    work = tmp_path / "work"
    work.mkdir()
    for local in (
        "x",
        "src/a.py",
        str(work / "notes"),
        (work / "notes").as_uri(),
        ".env.local",
        ".git/config",
        ".tao/key",
    ):
        check(work, category, name, {"path": local}, True)
    outside = ("../x", "@../x", tmp_path.as_uri(), "~/.ssh/id_rsa")
    for risky in outside:
        check(work, category, name, {"path": risky}, category == "read")


def test_special_calls(tmp_path: Path) -> None:
    check(tmp_path, "read", "ls", {}, True)
    check(tmp_path, "exec", "remote.run", {}, False)
    check(tmp_path, "write", "publish", {}, False)
    check(tmp_path, "write", "team_plan", {}, True)
    check(tmp_path, "write", "team_task_complete", {}, True)
    check(tmp_path, "write", "team_task_unknown", {}, False)
    check(tmp_path, "write", "workspace_note_update", {}, True)
    check(tmp_path, "write", "lead_assign", {}, True)
    check(tmp_path, "write", "lead_unknown", {}, False)
    check(tmp_path, "write", "write", {"temporary": True, "path": "demo.py"}, True)
    check(tmp_path, "write", "write", {"temporary": True, "path": "sub/demo.py"}, True)
    check(tmp_path, "write", "write", {"temporary": True, "path": "../../demo.py"}, False)


def test_symlink(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    try:
        (work / "alias").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlink unavailable")
    check(work, "read", "read", {"path": "alias/note"}, True)
    check(work, "write", "edit", {"path": "alias/note"}, False)
    check(work, "exec", "bash", {"command": "cat alias/note"}, True)
    check(work, "exec", "bash", {"command": "rm alias/note"}, False)


@pytest.mark.parametrize(
    "command",
    [
        "pwd",
        "git status",
        "uv run pytest -q",
        "echo ok>note",
        "cat 'a b'",
        "mkdir -p src",
        "git add a.txt",
        "npm test",
        "python -m pytest",
        "ls | wc -l",
        "ls; cat ../x",
        "cat /etc/passwd",
        "cat ~/.ssh/config",
        "rm -rf src",
        "echo hi && pwd",
        "cat .env",
        "cat .tao/config",
    ],
)
def test_workspace_bash(tmp_path: Path, command: str) -> None:
    check(tmp_path, "exec", "bash", {"command": command}, True)


def test_windows_drive_read_is_native_only_on_windows(tmp_path: Path) -> None:
    check(tmp_path, "exec", "bash", {"command": "cat 'C:/private/data'"}, os.name == "nt")


@pytest.mark.parametrize(
    "command",
    [
        "echo ok>../x",
        "echo $TOKEN",
        "git push",
        "echo $(pwd)",
        "echo 'bad",
        "curl example.org",
        "rm -rf ../x",
        "rm -rf /",
        "ls\npwd",
        "bash -c pwd",
        pytest.param(
            "cat 'C:/private/data'",
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Windows 上 C:/ 是本地绝对路径, workspace-write 允许工作区外读取",
            ),
        ),
        "rm 'C:/private/data'",
    ],
)
def test_outside_or_unknown_bash(tmp_path: Path, command: str) -> None:
    check(tmp_path, "exec", "bash", {"command": command}, False)


@pytest.mark.skipif(os.name != "nt", reason="只在 Windows 上 C:/ 是本地绝对路径")
def test_windows_outside_read_bash_is_allowed(tmp_path: Path) -> None:
    check(tmp_path, "exec", "bash", {"command": "cat 'C:/private/data'"}, True)
