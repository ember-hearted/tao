from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.web.review import review_scope

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="Git not installed")


def git(path: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=path, check=True, env=env)


def commit(repo: Path) -> None:
    git(repo, "add", ".")
    git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "add")


def test_review_separates_commits_from_local_edits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    cwd = root / "app"
    cwd.mkdir(parents=True)
    git(root, "init", "-b", "main")
    assert review_scope(root, "branch")["error"]
    (root / ".gitignore").write_text("*.log\n")
    commit(root)
    git(root, "switch", "-c", "topic")
    path = cwd / "用户 list.txt"
    path.write_text("base\n")
    (root / "outside").write_text("not shown")
    commit(root)
    path.write_text("base\nlocal\nmore\n")
    (cwd / "extra").write_text("never return content")
    (cwd / "skip.log").touch()
    (root / "outside").write_text("modified")
    assert review_scope(cwd, "branch")["files"] == [
        {"path": path.name, "added": 1, "deleted": 0},
    ]
    assert review_scope(cwd, "worktree")["files"] == [
        {"path": path.name, "added": 2, "deleted": 0},
        {"path": "extra", "added": None, "deleted": None, "untracked": True},
    ]
