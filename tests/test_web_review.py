from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from app.web.review import review_pr, review_scope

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


class _FakeProcess:
    def __init__(self, out: bytes, err: bytes = b"", returncode: int = 0) -> None:
        self._out, self._err, self.returncode = out, err, returncode

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        return self._out, self._err

    def kill(self) -> None:
        pass

    def __enter__(self) -> _FakeProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        pass


def test_review_pr_reads_pr_body_and_file_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    payload = {
        "number": 12,
        "title": "标题",
        "body": "## Why\n目标",
        "state": "OPEN",
        "headRefName": "feat/x",
        "baseRefName": "main",
        "additions": 3,
        "deletions": 1,
        "files": [{"path": "src/a.py", "additions": 3, "deletions": 1}],
    }

    def fake_spawn(
        argv: Sequence[str], *, cwd: str | None = None, env: dict[str, str] | None = None
    ) -> _FakeProcess:
        calls.append(list(argv))
        return _FakeProcess(json.dumps(payload).encode())

    monkeypatch.setattr("app.web.review.spawn", fake_spawn)
    data = review_pr(Path("."), "https://github.com/example/tao/pull/12")
    assert calls[0][:4] == ["gh", "pr", "view", "https://github.com/example/tao/pull/12"]
    assert data == {
        "number": 12,
        "url": "https://github.com/example/tao/pull/12",
        "title": "标题",
        "body": "## Why\n目标",
        "state": "OPEN",
        "head": "feat/x",
        "base": "main",
        "additions": 3,
        "deletions": 1,
        "files": [{"path": "src/a.py", "added": 3, "deleted": 1}],
    }
    with pytest.raises(OSError):
        review_pr(Path("."), "https://example.com/example/tao/pull/12")
