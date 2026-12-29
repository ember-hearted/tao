"""PR 模式的可观察行为: 主分支开关, PR 列表与清理, 提示和工具开关。"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import app.pr as pr
from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.session import JsonlBackend, SessionStore
from ai.message import (
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers.faux import FauxStep, FauxStream
from app.agents import builtin_extensions_dir
from app.profiles.default import build_profile
from app.web import ServeOptions, WebApp, WebRequestError
from app.web.server import build_app

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="Git not installed")


def git(path: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(["git", *args], cwd=path, env=env, encoding="utf-8").strip()


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "file").write_text("base", encoding="utf-8")
    git(repo, "add", "file")
    git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "init")
    return repo


def system_text(messages: list[Message]) -> str:
    return "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))


def test_pr_mode_prompt_persists_and_disables(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = tmp_path / "lead.jsonl"
        stream = FauxStream([FauxStep(text="好"), FauxStep(text="继续")])
        agent = GeneralAgent(
            profile=build_profile(),
            provider="faux",
            model="faux-1",
            stream=stream,
            cwd=str(tmp_path),
            session=SessionStore(path, cwd=str(tmp_path)),
        )
        assert not agent.pr and agent.pr_available
        agent.set_pr(True)
        async for _ in agent.run("列出 PR"):
            pass
        prompt = system_text(stream.requests[0].messages)
        assert "PR mode" in prompt
        assert "Markdown unordered list" in prompt
        assert "ask_user" in prompt and "archive" in prompt and "Worktree" in prompt
        await agent.close()

        reopened = GeneralAgent(
            profile=build_profile(),
            provider="faux",
            model="faux-1",
            stream=FauxStream([FauxStep(text="关")]),
            cwd=str(tmp_path),
            session=SessionStore(path, cwd=str(tmp_path)),
        )
        assert reopened.pr
        reopened.set_pr(False)
        async for _ in reopened.run("关闭"):
            pass
        assert "PR mode" not in system_text(reopened.messages)
        await reopened.close()

        restricted = GeneralAgent(
            profile=build_profile(),
            permissions=Permissions(mode="read-only"),
            provider="faux",
            model="faux-1",
            stream=FauxStream([]),
            cwd=str(tmp_path),
            session=SessionStore(tmp_path / "ro.jsonl", cwd=str(tmp_path)),
        )
        assert not restricted.pr_available
        with pytest.raises(ValueError):
            restricted.set_pr(True)
        await restricted.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_web_pr_mode_requires_main_branch_and_restores_per_session(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    options = ServeOptions(
        provider="faux",
        model="faux",
        cwd=str(repo),
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    app = build_app(options, stream=FauxStream([]))
    try:
        initial = app.settings()
        assert initial["pr"] is False
        assert initial["pr_available"] is True
        with pytest.raises(WebRequestError):
            app.update_settings({"pr": "true"})
        assert app.update_settings({"pr": True})["pr"] is True
        path = app.session_path
        assert path is not None
        SessionStore(str(path), cwd=str(repo)).append_message(
            UserMessage(content="旧问题", timestamp=0)
        )
        app.new_session()
        assert app.settings()["pr"] is False
        app.open_session({"path": path})
        assert app.settings()["pr"] is True
        git(repo, "switch", "-c", "feature")
        assert app.settings()["pr_available"] is False
        with pytest.raises(WebRequestError, match="主分支"):
            app.update_settings({"pr": True})
        assert isinstance(app, WebApp)
    finally:
        app.close()


def fake_open_prs(_cwd: Path) -> list[dict[str, JsonValue]]:
    return [
        {
            "number": 12,
            "title": "加功能",
            "headRefName": "tao/abcd1234abcd",
            "url": "https://github.com/example/repo/pull/12",
        }
    ]


def test_pr_list_formats_markdown_and_links_worktree_and_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    tree = repo / ".worktree" / "abcd1234abcd"
    git(repo, "worktree", "add", "-b", "tao/abcd1234abcd", str(tree), "HEAD")
    backend = JsonlBackend(tmp_path / "sessions")
    dev = backend.directory / "20260101-000000-dev.jsonl"
    store = SessionStore(dev, cwd=str(tree), backend=backend)
    store.append_message(UserMessage(content="开发", timestamp=0))
    store.set_session_info("开发对话")
    monkeypatch.setattr(pr, "open_prs", fake_open_prs)
    text = pr.list_prs(repo, backend)
    line = text.splitlines()[0]
    assert line.startswith("- #12 加功能")
    assert "tao/abcd1234abcd" in line
    assert str(tree) in line
    assert "开发对话" in line


def test_pr_merge_runs_gh_only_on_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path)
    calls: list[list[str]] = []

    def fake_run(_cwd: Path, argv: list[str], _missing: str) -> tuple[int, str, str]:
        calls.append(list(argv))
        return 0, "Merged pull request #12\n", ""

    monkeypatch.setattr(pr, "_run", fake_run)
    assert "已合并 PR #12" in pr.merge_pr(repo, 12, "squash")
    assert calls == [["gh", "pr", "merge", "12", "--squash"]]
    git(repo, "switch", "-c", "feature")
    with pytest.raises(OSError, match="主分支"):
        pr.merge_pr(repo, 12)


def test_pr_cleanup_archives_session_and_removes_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    tree = repo / ".worktree" / "abcd1234abcd"
    git(repo, "worktree", "add", "-b", "tao/abcd1234abcd", str(tree), "HEAD")
    backend = JsonlBackend(tmp_path / "sessions")
    dev = backend.directory / "20260101-000000-dev.jsonl"
    store = SessionStore(dev, cwd=str(tree), backend=backend)
    store.append_message(UserMessage(content="开发", timestamp=0))
    store.set_session_info("开发对话")
    result = pr.cleanup_pr(
        repo,
        backend,
        number=12,
        branch="tao/abcd1234abcd",
        url="https://github.com/example/repo/pull/12",
        archive_session=True,
        remove_worktree=True,
    )
    assert "已归档对话" in result
    assert "已清理 Worktree" in result
    assert "已删除本地分支" in result
    assert "远端分支" not in result
    assert backend.is_archived(dev)
    assert not tree.exists()
    assert git(repo, "branch", "--list", "tao/abcd1234abcd") == ""


def test_pr_cleanup_deletes_remote_branch_without_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "origin", "main")
    author = ("-c", "user.name=test", "-c", "user.email=test@example.org")
    git(repo, "switch", "-c", "tao/abcd1234abcd")
    git(repo, *author, "commit", "--allow-empty", "-m", "开发")
    git(repo, "push", "origin", "tao/abcd1234abcd")
    git(repo, "switch", "main")
    git(repo, *author, "merge", "--no-ff", "tao/abcd1234abcd", "-m", "合并")
    result = pr.cleanup_pr(
        repo,
        None,
        number=12,
        branch="tao/abcd1234abcd",
        url="https://github.com/example/repo/pull/12",
        archive_session=False,
        remove_worktree=True,
    )
    assert "没有找到分支" in result
    assert "已删除本地分支" in result
    assert "已删除远端分支 `origin/tao/abcd1234abcd`" in result
    assert git(repo, "branch", "--list", "tao/abcd1234abcd") == ""
    assert git(origin, "branch", "--list", "tao/abcd1234abcd") == ""


def test_pr_cleanup_keeps_remote_branch_when_local_delete_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "origin", "main")
    author = ("-c", "user.name=test", "-c", "user.email=test@example.org")
    git(repo, "switch", "-c", "tao/abcd1234abcd")
    git(repo, *author, "commit", "--allow-empty", "-m", "开发")
    git(repo, "push", "origin", "tao/abcd1234abcd")
    git(repo, "switch", "main")
    result = pr.cleanup_pr(
        repo,
        None,
        number=12,
        branch="tao/abcd1234abcd",
        url="https://github.com/example/repo/pull/12",
        archive_session=False,
        remove_worktree=True,
    )
    assert "本地分支 `tao/abcd1234abcd` 未删除" in result
    assert "远端分支" not in result
    assert git(origin, "branch", "--list", "tao/abcd1234abcd") != ""


def test_pr_mode_shows_tools_and_tool_lists_prs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    tree = repo / ".worktree" / "abcd1234abcd"
    git(repo, "worktree", "add", "-b", "tao/abcd1234abcd", str(tree), "HEAD")
    backend = JsonlBackend(tmp_path / "sessions")
    dev = backend.directory / "20260101-000000-dev.jsonl"
    store = SessionStore(dev, cwd=str(tree), backend=backend)
    store.append_message(UserMessage(content="开发", timestamp=0))
    store.set_session_info("开发对话")
    monkeypatch.setattr(pr, "open_prs", fake_open_prs)

    async def scenario() -> None:
        stream = FauxStream(
            [
                FauxStep(text="普通"),
                FauxStep(
                    tool_calls=(ToolCall(id="call", name="pr_list", arguments={}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text="完成"),
            ]
        )
        agent = GeneralAgent(
            profile=build_profile(),
            permissions=Permissions(mode="allow"),
            provider="faux",
            model="faux-1",
            stream=stream,
            cwd=str(repo),
            session_backend=backend,
            extensions=[str(builtin_extensions_dir())],
        )
        async for _ in agent.run("普通"):
            pass
        first_tools = {tool.name for tool in stream.requests[0].tools}
        assert not {"pr_list", "pr_merge", "pr_cleanup"} & first_tools
        agent.set_pr(True)
        async for _ in agent.run("列出 PR"):
            pass
        second = stream.requests[1]
        assert {"pr_list", "pr_merge", "pr_cleanup"} <= {tool.name for tool in second.tools}
        assert "PR mode" in system_text(second.messages)
        result = [
            message
            for message in stream.requests[2].messages
            if isinstance(message, ToolResultMessage)
        ][-1]
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert "- #12 加功能" in block.text
        assert str(tree) in block.text and "开发对话" in block.text
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 8))
