from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from agent.session import JsonlBackend, SessionStore
from agent.sql_sessions import SQLiteBackend
from ai.message import JsonValue, ToolCall
from ai.providers.faux import FauxStep, FauxStream
from app.web import ServeOptions, WebApp, WebRequestError
from app.web.server import build_app

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="Git not installed")


def git(path: Path, *args: str) -> str:
    # pre-push 可携带外层仓库的 GIT_DIR 和索引。测试只能操作临时仓库。
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(["git", *args], cwd=path, env=env, encoding="utf-8").strip()


@pytest.fixture
def options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ServeOptions:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    repo = tmp_path / "my repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    return ServeOptions(
        provider="faux",
        model="faux",
        cwd=str(repo),
        approval="workspace-write",
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )


def commit(repo: Path) -> None:
    (repo / "file").write_text("base")
    git(repo, "add", "file")
    git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "init")


def status(app: WebApp) -> dict[str, JsonValue]:
    return cast(dict[str, JsonValue], app.overview()["git"])


def wait_turn(app: WebApp) -> None:
    deadline = time.monotonic() + 5
    while app.running:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_worktree_isolates_writes_and_survives_reopen(options: ServeOptions) -> None:
    repo = Path(options.cwd)
    commit(repo)
    (repo / "file").write_text("local")
    write = ToolCall(id="w", name="write", arguments={"path": "new.txt", "content": "ok"})
    stream = FauxStream(
        [FauxStep(tool_calls=(write,), stop_reason="toolUse"), FauxStep(text="done")]
    )
    app = build_app(options, stream=stream)
    try:
        assert status(app)["branch"] == "main"
        assert status(app)["can_create"] is True
        app.update_settings({"thinking": "medium"})
        session = str(status(app)["session"])
        app.chat("/help", worktree_session=session)
        assert status(app)["worktree"] is False
        app.chat("write", worktree_session=session)
        wait_turn(app)
        info = status(app)
        cwd = Path(str(info["cwd"]))
        assert info["worktree"] and not info["can_create"]
        assert cwd.is_relative_to(repo / ".worktree")
        assert ".worktree" not in git(repo, "status", "--porcelain")
        assert info["branch"] == git(cwd, "branch", "--show-current") != "main"
        assert (cwd / "file").read_text() == "base"
        assert (cwd / "new.txt").read_text() == "ok"
        assert not (repo / "new.txt").exists()
        assert (repo / "file").read_text() == "local"
        assert git(repo, "branch", "--show-current") == "main"
        assert app.runtime.thinking_level == "medium"
        assert cwd.as_posix() in app.runtime.prompt_text
        with pytest.raises(WebRequestError):
            app.chat("again", worktree_session=session)
        path = app.session_path
        assert path
        header = SessionStore(path, cwd=options.cwd).header
        assert header and Path(header.cwd) == cwd
        app.new_session()
        assert status(app)["branch"] == "main"
        assert status(app)["can_create"]
        app.open_session({"path": path})
        app.update_settings({"approval": "ask"})
        assert status(app)["cwd"] == str(cwd)
    finally:
        app.close()
    fallback_write = ToolCall(id="w2", name="write", arguments={"path": "new.txt", "content": "ok"})
    followup = FauxStream(
        [FauxStep(tool_calls=(fallback_write,), stop_reason="toolUse"), FauxStep(text="done")]
    )
    app = build_app(replace(options, session_path=path), stream=followup)
    try:
        assert status(app)["cwd"] == str(cwd)
        app.new_session()
        git(repo, "worktree", "remove", "--force", str(cwd))
        app.open_session({"path": path})
        info = status(app)
        assert info["cwd"] == str(repo)
        assert info["branch"] == "main"
        assert not info["worktree"]
        assert app.runtime.approval_mode == "ask"
        app.update_settings({"approval": "workspace-write"})
        app.chat("continue in workspace")
        wait_turn(app)
        assert (repo / "new.txt").read_text() == "ok"
    finally:
        app.close()


def test_worktree_subdirectory_and_modes(options: ServeOptions, tmp_path: Path) -> None:
    repo = Path(options.cwd)
    subdir = repo / "sub project"
    subdir.mkdir()
    commit(subdir)
    backend = SQLiteBackend(tmp_path / "sessions.db", directory=tmp_path / "sessions")
    stream = FauxStream([FauxStep(text="done")])
    app = build_app(replace(options, cwd=str(subdir), session_backend=backend), stream=stream)
    try:
        app.new_session()
        app.update_settings({"approval": "read-only"})
        info = status(app)
        assert not info["can_create"]
        with pytest.raises(WebRequestError):
            app.chat("test", worktree_session=str(info["session"]))
        app.update_settings({"approval": "workspace-write"})
        app.update_settings({"brief": True})
        session = str(status(app)["session"])
        with pytest.raises(WebRequestError):
            app.chat("/skill:missing", worktree_session=session)
        assert not stream.requests
        assert len(git(repo, "worktree", "list").splitlines()) == 1
        app.chat("test", worktree_session=session)
        wait_turn(app)
        cwd = Path(str(status(app)["cwd"]))
        assert cwd.name == subdir.name and cwd != subdir
        assert cwd.parent.parent == repo / ".worktree"
        assert (cwd / "file").read_text() == "base"
        assert app.settings()["brief"] is True
        assert cwd.as_posix() in app.runtime.prompt_text
        path = app.session_path
        app.update_settings({"default_approval": "read-only"})
        app.new_session()
        assert app.settings()["approval"] == "read-only"
        app.open_session({"path": path})
        assert app.settings()["approval"] == "workspace-write"
    finally:
        app.close()


def test_worktree_location_setting_switches_root(options: ServeOptions, tmp_path: Path) -> None:
    repo = Path(options.cwd)
    commit(repo)
    stream = FauxStream([FauxStep(text="one"), FauxStep(text="two")])
    app = build_app(options, stream=stream)
    try:
        assert app.settings()["worktree"] == "workspace"
        with pytest.raises(WebRequestError):
            app.update_settings({"worktree": "elsewhere"})
        session = str(status(app)["session"])
        app.chat("first", worktree_session=session)
        wait_turn(app)
        first = Path(str(status(app)["cwd"]))
        assert first.parent == repo / ".worktree"
        path = app.session_path
        assert path
        assert ".worktree" not in git(repo, "status", "--porcelain")
        app.new_session()
        app.update_settings({"worktree": "home"})
        assert app.settings()["worktree"] == "home"
        session = str(status(app)["session"])
        app.chat("second", worktree_session=session)
        wait_turn(app)
        second = Path(str(status(app)["cwd"]))
        assert second.parent == tmp_path / ".tao-worktrees"
        app.new_session()
        app.open_session({"path": path})
        assert status(app)["cwd"] == str(first)
    finally:
        app.close()


def test_failed_session_setup_rolls_back_and_can_retry(options: ServeOptions) -> None:
    repo = Path(options.cwd)
    commit(repo)
    stream = FauxStream([FauxStep(text="done")])
    app = build_app(options, stream=stream)
    try:
        app.update_settings({"thinking": "medium"})
        session = str(status(app)["session"])
        with (
            patch.object(app.session_backend, "append", side_effect=OSError("disk full")),
            pytest.raises(WebRequestError),
        ):
            app.chat("test", worktree_session=session)
        assert not stream.requests
        assert git(repo, "branch", "--list", "tao/*") == ""
        assert len(git(repo, "worktree", "list").splitlines()) == 1
        app.chat("test", worktree_session=session)
        wait_turn(app)
        assert status(app)["worktree"]
        assert app.runtime.thinking_level == "medium"
    finally:
        app.close()


def test_git_unavailable_does_not_block_normal_chat(
    options: ServeOptions, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = FauxStream([FauxStep(text="ok")])
    app = build_app(options, stream=stream)
    try:
        monkeypatch.setenv("PATH", "")
        info = status(app)
        assert info["branch"] is None and not info["can_create"]
        with pytest.raises(WebRequestError):
            app.chat("isolated", worktree_session=str(info["session"]))
        assert not stream.requests
        app.chat("normal")
        wait_turn(app)
        assert len(stream.requests) == 1
    finally:
        app.close()


def test_unborn_detached_and_stale_request(options: ServeOptions) -> None:
    repo = Path(options.cwd)
    stream = FauxStream([FauxStep(text="ok")])
    app = build_app(options, stream=stream)
    try:
        assert status(app)["branch"] == "main"
        assert not status(app)["can_create"]
        with pytest.raises(WebRequestError):
            app.chat("test", worktree_session=str(status(app)["session"]))
        commit(repo)
        git(repo, "switch", "--detach")
        assert git(repo, "rev-parse", "--short", "HEAD") in str(status(app)["branch"])
        assert status(app)["can_create"]
        with pytest.raises(WebRequestError):
            app.chat("test", worktree_session="other")
        assert not stream.requests
        app.chat("normal")
        wait_turn(app)
        assert not status(app)["can_create"]
        assert not status(app)["worktree"]
    finally:
        app.close()


def trust(repo: Path) -> None:
    folder = Path.home() / ".tao"
    folder.mkdir(exist_ok=True)
    (folder / "trusted-worktrees").write_text(str(repo.resolve()) + "\n", encoding="utf-8")


def test_workspace_files_and_hooks(options: ServeOptions) -> None:
    repo = Path(options.cwd)
    (repo / ".gitignore").write_text("/cache\n/.env\n/.ready\n/private\n", encoding="utf-8")
    (repo / "tao.toml").write_text(
        '[worktree]\nshared = ["cache", 5, "tracked", "../escape", ".git"]\n'
        'setup = ["git", "config", "--local", "test.setup", "yes"]\n'
        'cleanup = ["git", "config", "--local", "test.cleaned", "yes"]\n',
        encoding="utf-8",
    )
    (repo / ".worktreeinclude").write_text("# private\n.env\nfile\nprivate\n../escape\n")
    (repo / "cache").mkdir()
    (repo / ".env").write_text("local")
    git(repo, "add", "tao.toml", ".worktreeinclude", ".gitignore")
    commit(repo)
    (repo / "file").write_text("uncommitted")
    app = build_app(options, stream=FauxStream([FauxStep(text="one"), FauxStep(text="two")]))
    try:
        app.chat("one", worktree_session=str(status(app)["session"]))
        wait_turn(app)
        first = Path(str(status(app)["cwd"]))
        assert not (first / ".env").exists() and not (first / "cache").exists()
        assert "test.setup" not in git(repo, "config", "--local", "--list")
        trust(repo)
        app.new_session()
        app.chat("two", worktree_session=str(status(app)["session"]))
        wait_turn(app)
        tree = Path(str(status(app)["cwd"]))
        assert git(repo, "config", "--local", "test.setup") == "yes"
        assert (tree / "file").read_text() == "base"
        assert (tree / ".env").read_text() == "local"
        (tree / ".env").write_text("changed")
        assert (repo / ".env").read_text() == "local"
        assert (tree / "cache").samefile(repo / "cache")
        assert git(tree, "status", "--porcelain") == ""
        app.archive_session({"path": app.session_path}, archived=True)
        assert git(repo, "config", "--local", "test.cleaned") == "yes"
    finally:
        app.close()


def test_invalid_paths_and_setup_rollback(options: ServeOptions) -> None:
    from app.worktrees import create_worktree

    repo = Path(options.cwd)
    trust(repo)
    (repo / ".gitignore").write_text("private\n.env\ncache\n*.tmp\n")
    git(repo, "add", ".gitignore")
    commit(repo)
    (repo / ".env").write_text("secret")
    (repo / ".worktreeinclude").write_text(".env\nprivate\n../secret.tmp\n")
    (repo / "tao.toml").write_text('[worktree]\nsetup = ["git", "not-a-command"]\n')
    with pytest.raises(OSError, match="setup"):
        create_worktree(str(repo))
    assert len(git(repo, "worktree", "list").splitlines()) == 1
    assert git(repo, "branch", "--list", "tao/*") == ""
    plain = create_worktree(str(repo), configure=False)
    assert not (plain / ".env").exists()
    (repo / "tao.toml").write_text('[worktree]\nsetup = false\nshared = ["cache"]')
    outside = repo.parent / "secret.tmp"
    outside.write_text("private")
    (repo / "private").symlink_to(outside)
    (repo / "cache").symlink_to(repo.parent, target_is_directory=True)
    tree = create_worktree(str(repo))
    assert not (tree / "private").exists()
    assert not (tree / "cache").exists()
    assert not (tree.parent / "secret.tmp").exists()
    assert (tree / ".env").read_text() == "secret"
