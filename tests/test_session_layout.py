"""会话按工作区存放: 入口目录一致与旧平铺会话搬迁."""

from __future__ import annotations

import asyncio
import io
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from typing import cast

from agent.session import JsonlBackend, SessionStore, workspace_key, workspace_sessions_dir
from ai.message import JsonValue, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from app.print_mode import PrintOptions, run_print
from app.session_layout import adopt_legacy_sessions, scope_session_backend
from app.tui import _LocalClient
from app.web import ServeOptions
from app.web.server import build_app


def test_scope_backend_points_at_the_workspace_directory(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    repo = tmp_path / "repo"
    repo.mkdir()
    backend = JsonlBackend(root)
    scoped, sessions_root = scope_session_backend(backend, repo)
    assert sessions_root == root
    assert scoped.directory == workspace_sessions_dir(root, repo)
    assert backend.directory == root


def test_legacy_web_session_follows_workspace_case_alias(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    repo = tmp_path.resolve() / "ProjectB"
    repo.mkdir()
    web_path = repo.with_name("projectb")
    web_path.mkdir(exist_ok=True)
    directory = root / "workspaces" / workspace_key(web_path)
    directory.mkdir(parents=True)
    (directory / "path.txt").write_text(str(web_path), encoding="utf-8")
    legacy = directory / "20260101-050000.jsonl"
    SessionStore(legacy, cwd=str(web_path)).append_message(
        UserMessage(content="旧 Web", timestamp=0)
    )
    (root / "workspaces" / workspace_key(repo)).mkdir(exist_ok=True)

    backend = JsonlBackend(root)
    direct, _ = scope_session_backend(backend, repo)
    names = [name for _, name, _, _ in direct.files()]
    if repo.samefile(web_path):
        assert names == [legacy.name]
    else:
        assert names == []
        original, _ = scope_session_backend(backend, web_path)
        assert [name for _, name, _, _ in original.files()] == [legacy.name]


def test_legacy_flat_session_moves_to_its_cwd_workspace(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = root / "20260101-000000.jsonl"
    store = SessionStore(legacy, cwd=str(repo))
    store.append_message(UserMessage(content="旧问题", timestamp=0))
    backend = JsonlBackend(root)
    backend.set_archived(legacy, True)

    adopt_legacy_sessions(backend)

    moved = workspace_sessions_dir(root, repo) / legacy.name
    assert not legacy.exists()
    assert moved.is_file()
    assert backend.is_archived(moved)


def test_legacy_worktree_session_moves_to_repo_workspace(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    repo = tmp_path / "repo"
    tree = repo / ".worktree" / "abcdef123456"
    tree.mkdir(parents=True)
    legacy = root / "20260101-010000.jsonl"
    SessionStore(legacy, cwd=str(tree)).append_message(UserMessage(content="工作树里", timestamp=0))

    adopt_legacy_sessions(JsonlBackend(root))

    assert (workspace_sessions_dir(root, repo) / legacy.name).is_file()
    assert not legacy.exists()


def test_legacy_relative_cwd_uses_recorded_project_context(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = root / "20260101-020000.jsonl"
    reminder = (
        '<system-reminder kind="project-context" hash="abc">\n'
        f'<project_instructions path="{repo / "AGENTS.md"}">\n# 规则\n</project_instructions>\n'
        "</system-reminder>"
    )
    SessionStore(legacy, cwd=".").append_message(UserMessage(content=reminder, timestamp=0))

    adopt_legacy_sessions(JsonlBackend(root))

    assert (workspace_sessions_dir(root, repo) / legacy.name).is_file()
    assert not legacy.exists()


def test_legacy_session_without_owner_stays_in_root(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    legacy = root / "20260101-030000.jsonl"
    SessionStore(legacy, cwd=".").append_message(UserMessage(content="不知道属于谁", timestamp=0))

    adopt_legacy_sessions(JsonlBackend(root))

    assert legacy.is_file()


def test_legacy_move_keeps_existing_destination(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = root / "20260101-040000.jsonl"
    SessionStore(legacy, cwd=str(repo)).append_message(UserMessage(content="旧", timestamp=0))
    destination = workspace_sessions_dir(root, repo) / legacy.name
    destination.parent.mkdir(parents=True)
    destination.write_text("新", encoding="utf-8")

    adopt_legacy_sessions(JsonlBackend(root))

    assert legacy.is_file()
    assert destination.read_text(encoding="utf-8") == "新"


def test_two_tuis_and_web_share_only_the_launch_directory(tmp_path: Path) -> None:
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    options = ServeOptions(
        provider="faux",
        model="faux-1",
        cwd=str(first),
        new_session=True,
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    with ExitStack() as stack:

        def terminal(cwd: Path) -> _LocalClient:
            app = build_app(
                replace(options, cwd=str(cwd)), stream=FauxStream([FauxStep(text="收到")])
            )
            return _LocalClient(stack.enter_context(closing(app)))

        a, b = terminal(first), terminal(second)
        for client, text in ((a, "目录一"), (b, "目录二")):
            turn = client.start(client.snapshot().session_id, text)
            assert list(client.events(turn))[-1].type == "done"
        assert [m["text"] for m in a.snapshot().messages] == ["目录一", "收到"]
        assert [m["text"] for m in b.snapshot().messages] == ["目录二", "收到"]
        web = stack.enter_context(
            closing(
                build_app(
                    replace(options, new_session=False, continue_latest=True), stream=FauxStream([])
                )
            )
        )
        assert [m["text"] for m in cast(list[dict[str, JsonValue]], web.history()["messages"])] == [
            "目录一",
            "收到",
        ]
        assert len(cast(list[JsonValue], web.sessions()["sessions"])) == 1


def test_run_and_serve_share_the_same_workspace_directory(tmp_path: Path) -> None:
    root = tmp_path / ".tao" / "sessions"
    repo = tmp_path / "repo"
    repo.mkdir()
    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="你好",
                cwd=str(repo),
                session_backend=JsonlBackend(root),
            ),
            stream=FauxStream([FauxStep(text="好")]),
            out=io.StringIO(),
            err=io.StringIO(),
        )
    )
    assert code == 0
    files = sorted(workspace_sessions_dir(root, repo).glob("*.jsonl"))
    assert len(files) == 1
    app = build_app(
        ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(repo),
            session_backend=JsonlBackend(root),
        ),
        stream=FauxStream([]),
    )
    try:
        rows = cast(list[JsonValue], app.sessions()["sessions"])
        assert any(isinstance(row, dict) and row["name"] == files[0].name for row in rows)
    finally:
        app.close()
