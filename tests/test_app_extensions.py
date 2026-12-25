"""全局扩展目录与启动期扩展错误输出的行为自检.

conftest 把 ~/.tao/extensions 指到临时目录下的 .tao/extensions, 所以在
tmp_path / ".tao" / "extensions" 写文件就是写用户级扩展; 不创建这个目录
就代表用户没有全局扩展.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import textwrap
from collections.abc import Sequence
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from typing import cast
from unittest import mock

import pytest

import app.agents as app_agents
from agent.ask_user import Interaction, Question
from agent.entry import CustomEntry, SessionEntry
from agent.general import GeneralAgent
from agent.profile import AgentProfile
from agent.session import SessionStore
from ai.message import JsonValue, TextContent, ToolCall, ToolResultMessage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from app.agents import build_general_agent, builtin_extensions_dir, merge_extension_dirs
from app.changeset import (
    CHANGESET_KIND,
    REVIEW_KIND,
    change_version,
    commit_subject,
    render_commit,
    render_pr_body,
    requirement_from,
)
from app.print_mode import PrintOptions, run_print
from app.profiles.default import build_profile
from app.repl import ReplOptions, run_repl
from app.settings import save_defaults
from app.web import ServeOptions, WebApp, WebServer
from app.web.server import build_app, run_web

needs_git = pytest.mark.skipif(not shutil.which("git"), reason="Git not installed")

TOOL_SOURCE = """
from ai.message import TextContent
from ai.tool import JsonSchemaObject, ToolResult


class ExtensionTool:
    name = "__NAME__"
    label = "__NAME__"
    description = "测试扩展工具."
    prompt_snippet = None
    prompt_guidelines = None
    constrained_sampling = None
    read_only = True
    category = "read"
    execution_mode = "parallel"
    output_schema = None
    parameters = JsonSchemaObject(properties={})

    def prepare_arguments(self, args):
        return dict(args) if isinstance(args, dict) else {}

    async def execute(self, tool_call_id, params, context, on_update=None):
        del tool_call_id, params, context, on_update
        return ToolResult(content=[TextContent(text="__REPLY__")])


def activate(api):
    api.register_tool(ExtensionTool())
"""

BAD_EXTENSION = """
from agent.extensions import ExtensionAPI


def activate(api: ExtensionAPI) -> None:
    raise RuntimeError("全局扩展坏了")
"""


def write_extension(directory: Path, name: str, source: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    return path


def write_tool_extension(directory: Path, name: str, tool: str, reply: str) -> Path:
    source = TOOL_SOURCE.replace("__NAME__", tool).replace("__REPLY__", reply)
    return write_extension(directory, name, source)


def tool_names(stream: FauxStream) -> set[str]:
    return {declaration.name for declaration in stream.requests[0].tools}


def tool_reply(stream: FauxStream) -> str:
    message = stream.requests[1].messages[-1]
    assert isinstance(message, ToolResultMessage)
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


def extension_error_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("[extension]")]


def scripted_input(lines: list[str]):
    pending = list(lines)

    def read(_prompt: str) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    return read


class _FakeWebServer:
    """替身服务: 只让 run_web 走完装配并返回."""

    def __init__(self, app: WebApp, *, host: str, port: int) -> None:
        self.app = app
        self.url = f"http://{host}:{port}"

    def __enter__(self) -> _FakeWebServer:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.app.close()

    def serve_forever(self) -> None:
        return None


def test_global_extension_registers_and_executes_through_print(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    write_tool_extension(global_dir, "extra.py", "extra", "extra-ok")
    call = ToolCall(id="c1", name="extra", arguments={})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="好了")]
    )
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="跑一下",
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert "extra" in tool_names(stream)
    assert tool_reply(stream) == "extra-ok"
    assert out.getvalue() == "\n好了\n"
    assert err.getvalue() == "[tool] extra\n[tool] extra ok\n"


def test_missing_global_dir_still_loads_builtin_extension(tmp_path: Path) -> None:
    assert not app_agents.global_extensions_dir().exists()
    agent = build_general_agent(
        profile=build_profile(),
        stream=FauxStream([]),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session=SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path)),
    )
    assert agent.extensions is not None
    assert agent.extensions.errors == []
    assert "changes" in agent.extensions.commands()


def test_builtin_extension_loads_without_user_dirs(tmp_path: Path) -> None:
    assert not app_agents.global_extensions_dir().exists()
    agent = build_general_agent(
        profile=build_profile(),
        stream=FauxStream([]),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
    )
    registry = agent.extensions
    assert registry is not None
    assert registry.errors == []
    assert "changes" in registry.commands()
    tools = registry.tools()
    assert {"changeset_evidence", "changeset_record"} <= set(tools)
    assert tools["changeset_evidence"].read_only is True
    assert tools["changeset_record"].category == "write"
    assert registry.quick_actions() == {}
    prompt = agent.prompt_text
    assert "changeset_evidence" in prompt
    assert "State user-visible outcomes first" in prompt
    assert "## Verification" in prompt
    assert "Changeset review" in prompt


def test_merge_extension_dirs_puts_builtin_then_cli_then_profile_then_global(
    tmp_path: Path,
) -> None:
    builtin = str(builtin_extensions_dir())
    cli = tmp_path / "cli"
    profile_dir = tmp_path / "profile"
    global_dir = tmp_path / ".tao" / "extensions"
    global_dir.mkdir(parents=True)
    profile = AgentProfile(name="demo", extensions=(profile_dir,))

    work = tmp_path / "work"
    work.mkdir()
    assert merge_extension_dirs([str(cli)], profile, cwd=str(work)) == (
        builtin,
        str(cli),
        str(profile_dir),
        str(global_dir),
    )


def test_merge_extension_dirs_dedupes_by_string(tmp_path: Path) -> None:
    builtin = str(builtin_extensions_dir())
    cli = tmp_path / "cli"
    profile_dir = tmp_path / "profile"
    global_dir = tmp_path / ".tao" / "extensions"
    global_dir.mkdir(parents=True)
    profile = AgentProfile(name="demo", extensions=(cli, profile_dir, global_dir))

    work = tmp_path / "work"
    work.mkdir()
    assert merge_extension_dirs([str(cli), str(cli), str(global_dir)], profile, cwd=str(work)) == (
        builtin,
        str(cli),
        str(global_dir),
        str(profile_dir),
    )


def test_merge_extension_dirs_skips_missing_global_dir(tmp_path: Path) -> None:
    builtin = str(builtin_extensions_dir())
    cli = tmp_path / "cli"
    profile_dir = tmp_path / "profile"
    profile = AgentProfile(name="demo", extensions=(profile_dir,))

    work = tmp_path / "work"
    work.mkdir()
    merged = merge_extension_dirs([str(cli)], profile, cwd=str(work))

    assert merged == (builtin, str(cli), str(profile_dir))


def test_broken_global_extension_is_reported_by_print(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    write_tool_extension(global_dir, "good.py", "extra", "extra-ok")
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    call = ToolCall(id="c1", name="extra", arguments={})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="好了")]
    )
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="跑一下",
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert "extra" in tool_names(stream)
    assert tool_reply(stream) == "extra-ok"
    errors = extension_error_lines(err.getvalue())
    assert len(errors) == 1
    assert str(bad_path) in errors[0]
    assert "RuntimeError" in errors[0]
    assert "全局扩展坏了" in errors[0]


def test_broken_global_extension_is_reported_by_repl(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    write_tool_extension(global_dir, "good.py", "extra", "extra-ok")
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    call = ToolCall(id="c1", name="extra", arguments={})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="好了")]
    )
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_repl(
            ReplOptions(
                provider="faux",
                model="faux-1",
                session_path=str(tmp_path / "session.jsonl"),
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            input_fn=scripted_input(["跑一下"]),
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert "好了\n" in out.getvalue()
    assert "[tool] extra ok\n" in err.getvalue()
    errors = extension_error_lines(err.getvalue())
    assert len(errors) == 1
    assert str(bad_path) in errors[0]
    assert "RuntimeError" in errors[0]
    assert "全局扩展坏了" in errors[0]


def test_broken_global_extension_is_reported_by_serve(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    out, err = io.StringIO(), io.StringIO()
    options = ServeOptions(
        provider="faux",
        model="faux-1",
        session_path=str(tmp_path / "session.jsonl"),
        cwd=str(tmp_path),
        port=0,
    )

    with mock.patch("app.web.server.WebServer", _FakeWebServer):
        code = run_web(options, stream=FauxStream([]), out=out, err=err)

    assert code == 0
    errors = extension_error_lines(err.getvalue())
    assert len(errors) == 1
    assert str(bad_path) in errors[0]
    assert "RuntimeError" in errors[0]
    assert "全局扩展坏了" in errors[0]


def _web_post(server: WebServer, path: str, body: dict[str, JsonValue]) -> dict[str, JsonValue]:
    conn = HTTPConnection("127.0.0.1", server.port, timeout=4)
    try:
        conn.request(
            "POST",
            "/api/" + path,
            json.dumps(body),
            {"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        data = json.loads(response.read())
        assert response.status == 200, data
        return cast(dict[str, JsonValue], data)
    finally:
        conn.close()


def test_web_reports_extension_errors_in_settings_and_session_rebuild(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    err = io.StringIO()
    options = ServeOptions(
        provider="faux",
        model="faux-1",
        session_path=str(tmp_path / "session.jsonl"),
        cwd=str(tmp_path),
        port=0,
    )
    app = build_app(options, stream=FauxStream([]), err=err)
    with WebServer(app) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            settings = _web_post(server, "settings", {})
            rows = settings["extension_errors"]
            assert isinstance(rows, list)
            assert len(rows) == 1
            row = rows[0]
            assert isinstance(row, dict)
            assert row["path"] == str(bad_path)
            error = row["error"]
            assert isinstance(error, str)
            assert "全局扩展坏了" in error
            before = len(extension_error_lines(err.getvalue()))
            assert before == 1
            _web_post(server, "sessions/new", {})
            lines = extension_error_lines(err.getvalue())
            assert len(lines) == before + 1
            assert str(bad_path) in lines[-1]
            assert "全局扩展坏了" in lines[-1]
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _git(path: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        ["git", *args], cwd=path, check=True, env=env, capture_output=True, text=True
    )
    return done.stdout.strip()


def _make_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-b", "main")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "base")
    return root


def _changes_output(repo: Path, session_path: Path) -> str:
    out, err = io.StringIO(), io.StringIO()
    input_fn = scripted_input(["/cmd changes", "/quit"])
    code = asyncio.run(
        run_repl(
            ReplOptions(
                provider="faux",
                model="faux-1",
                cwd=str(repo),
                session_path=str(session_path),
                approval="allow",
            ),
            stream=FauxStream([]),
            input_fn=input_fn,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()
    return out.getvalue()


@needs_git
def test_changeset_extension_records_evidence_and_changes_command_shows_stale(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    write_call = ToolCall(
        id="call-write",
        name="write",
        arguments={"path": "note.txt", "content": "hello\n"},
    )
    evidence_call = ToolCall(id="call-evidence", name="changeset_evidence", arguments={})
    record_call = ToolCall(
        id="call-record",
        name="changeset_record",
        arguments={
            "title": "加说明文件",
            "outcomes": [
                {
                    "name": "说明文件已写入",
                    "expected": "note.txt 存在",
                    "actual": "write 工具写入 note.txt",
                    "status": "pass",
                    "evidence": ["call-write"],
                }
            ],
            "implementation": {"summary": "写入说明文件", "steps": ["调用 write"]},
        },
    )
    stream = FauxStream(
        [
            FauxStep(tool_calls=(write_call,), stop_reason="toolUse"),
            FauxStep(tool_calls=(evidence_call,), stop_reason="toolUse"),
            FauxStep(tool_calls=(record_call,), stop_reason="toolUse"),
            FauxStep(text="变更说明已记录。"),
        ]
    )
    out, err = io.StringIO(), io.StringIO()
    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="给项目加一个说明文件",
                cwd=str(repo),
                session_path=str(session_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()
    assert "[tool] changeset_evidence ok" in err.getvalue()
    assert "[tool] changeset_record ok" in err.getvalue()

    store = SessionStore(session_path, cwd=str(repo))
    entries = store.branch()
    requirement = requirement_from(entries)
    assert requirement is not None
    assert requirement.text == "给项目加一个说明文件"
    stored = [
        entry.data
        for entry in entries
        if isinstance(entry, CustomEntry) and entry.custom_kind == CHANGESET_KIND
    ]
    assert len(stored) == 1
    record = cast("dict[str, JsonValue]", stored[0])
    assert cast("dict[str, JsonValue]", record["version"])["key"] == (
        change_version(repo, "worktree").key
    )
    assert record["requirement_source"] == requirement.source
    evidence = cast("list[dict[str, JsonValue]]", record["evidence"])
    assert [row["id"] for row in evidence] == ["call-write"]
    outcomes = cast("list[dict[str, JsonValue]]", record["outcomes"])
    assert outcomes[0]["status"] == "pass"
    assert outcomes[0]["evidence"] == ["call-write"]

    shown = _changes_output(repo, session_path)
    assert "需求" in shown and "给项目加一个说明文件" in shown
    assert "结果" in shown and "说明文件已写入" in shown
    assert "证据" in shown and "call-write" in shown
    assert "已过期" not in shown

    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    stale = _changes_output(repo, session_path)
    assert "已过期" in stale


def _command_output(repo: Path, session_path: Path, *lines: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    input_fn = scripted_input([*lines, "/quit"])
    code = asyncio.run(
        run_repl(
            ReplOptions(
                provider="faux",
                model="faux-1",
                cwd=str(repo),
                session_path=str(session_path),
                approval="allow",
            ),
            stream=FauxStream([]),
            input_fn=input_fn,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()
    return out.getvalue()


def _record_changeset_flow(repo: Path, session_path: Path) -> None:
    write_call = ToolCall(
        id="call-write",
        name="write",
        arguments={"path": "note.txt", "content": "hello\n"},
    )
    evidence_call = ToolCall(id="call-evidence", name="changeset_evidence", arguments={})
    record_call = ToolCall(
        id="call-record",
        name="changeset_record",
        arguments={
            "title": "加说明文件",
            "commit": {"type": "feat", "scope": "note", "subject": "加说明文件"},
            "outcomes": [
                {
                    "name": "说明文件已写入",
                    "expected": "note.txt 存在",
                    "actual": "write 工具写入 note.txt",
                    "status": "pass",
                    "evidence": ["call-write"],
                }
            ],
            "implementation": {"summary": "写入说明文件", "steps": ["调用 write"]},
        },
    )
    stream = FauxStream(
        [
            FauxStep(tool_calls=(write_call,), stop_reason="toolUse"),
            FauxStep(tool_calls=(evidence_call,), stop_reason="toolUse"),
            FauxStep(tool_calls=(record_call,), stop_reason="toolUse"),
            FauxStep(text="变更说明已记录。"),
        ]
    )
    out, err = io.StringIO(), io.StringIO()
    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="给项目加一个说明文件",
                cwd=str(repo),
                session_path=str(session_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()


@needs_git
def test_changeset_publish_commands_use_record_and_refuse_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    _record_changeset_flow(repo, session_path)

    store = SessionStore(session_path, cwd=str(repo))
    entries = store.branch()
    stored = [
        entry.data
        for entry in entries
        if isinstance(entry, CustomEntry) and entry.custom_kind == CHANGESET_KIND
    ]
    assert len(stored) == 1
    record = cast("dict[str, JsonValue]", stored[0])
    assert record["commit"] == {"type": "feat", "scope": "note", "subject": "加说明文件"}
    requirement = requirement_from(entries)
    assert requirement is not None

    expected_title = commit_subject(record)
    expected_body = render_pr_body(record, requirement)
    expected_commit = render_commit(record, requirement)
    assert expected_title == "feat(note): 加说明文件"

    published: list[tuple[str, Path, str, str]] = []

    def fake_pr(cwd: Path, title: str, body: str) -> str:
        published.append(("pr", cwd, title, body))
        return "已创建 PR https://github.com/example/tao/pull/99"

    def fake_mr(cwd: Path, title: str, body: str) -> str:
        published.append(("mr", cwd, title, body))
        return "已创建 MR https://gitlab.com/example/tao/-/merge_requests/5"

    monkeypatch.setattr("app.changeset.publish_pr", fake_pr)
    monkeypatch.setattr("app.changeset.publish_mr", fake_mr)

    shown = _command_output(repo, session_path, "/cmd commit", "/cmd pr", "/cmd mr")
    assert expected_commit in shown
    assert "已创建 PR https://github.com/example/tao/pull/99" in shown
    assert "已创建 MR https://gitlab.com/example/tao/-/merge_requests/5" in shown
    assert len(published) == 2
    assert published[0][0] == "pr"
    assert published[0][1].resolve() == repo.resolve()
    assert published[0][2] == expected_title
    assert published[0][3] == expected_body
    assert published[1][0] == "mr"
    assert published[1][1].resolve() == repo.resolve()
    assert published[1][2] == expected_title
    assert published[1][3] == expected_body

    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    stale = _command_output(repo, session_path, "/cmd commit", "/cmd pr", "/cmd mr")
    assert "过期" in stale
    assert expected_commit not in stale
    assert "已创建 PR" not in stale
    assert len(published) == 2

    missing = _command_output(
        repo, tmp_path / "empty-session.jsonl", "/cmd commit", "/cmd pr", "/cmd mr"
    )
    assert "生成变更说明" in missing
    assert len(published) == 2

    usage = _command_output(repo, session_path, "/cmd commit pr")
    assert "用法: /cmd commit [worktree|branch]" in usage


@needs_git
def test_review_record_and_review_command_show_contradiction_and_stale(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    _record_changeset_flow(repo, session_path)
    evidence_call = ToolCall(id="call-evidence", name="changeset_evidence", arguments={})
    review_call = ToolCall(
        id="call-review",
        name="review_record",
        arguments={
            "verdict": "revise",
            "reason": "实现与变更说明的复用结论矛盾",
            "findings": [
                {
                    "severity": "high",
                    "title": "并没有复用现有组件",
                    "detail": "变更说明称已复用现有组件, 实际新建了一个助手类",
                    "evidence": ["call-write"],
                }
            ],
        },
    )
    stream = FauxStream(
        [
            FauxStep(tool_calls=(evidence_call,), stop_reason="toolUse"),
            FauxStep(tool_calls=(review_call,), stop_reason="toolUse"),
            FauxStep(text="评审已记录。"),
        ]
    )
    out, err = io.StringIO(), io.StringIO()
    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="请独立评审这次改动",
                cwd=str(repo),
                session_path=str(session_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()
    assert "[tool] review_record ok" in err.getvalue()

    store = SessionStore(session_path, cwd=str(repo))
    entries = store.branch()
    reviews = [
        entry.data
        for entry in entries
        if isinstance(entry, CustomEntry) and entry.custom_kind == REVIEW_KIND
    ]
    changesets = [
        entry.data
        for entry in entries
        if isinstance(entry, CustomEntry) and entry.custom_kind == CHANGESET_KIND
    ]
    assert len(reviews) == 1 and len(changesets) == 1
    review = cast("dict[str, JsonValue]", reviews[0])
    changeset = cast("dict[str, JsonValue]", changesets[0])
    review_version = cast("dict[str, JsonValue]", review["version"])
    changeset_version = cast("dict[str, JsonValue]", changeset["version"])
    assert review_version["key"] == changeset_version["key"]
    assert review["requirement_source"] == changeset["requirement_source"]

    shown = _command_output(repo, session_path, "/cmd review")
    assert "结论" in shown and "要求修改" in shown
    assert "并没有复用现有组件" in shown
    assert "证据 call-write" in shown
    assert "冲突时以评审为准" in shown
    assert "已过期" not in shown

    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    stale = _command_output(repo, session_path, "/cmd review")
    assert "已过期" in stale

    missing = _command_output(repo, tmp_path / "empty-session.jsonl", "/cmd review")
    assert "独立评审" in missing
    usage = _command_output(repo, session_path, "/cmd review mr")
    assert "用法: /cmd review [worktree|branch]" in usage


@needs_git
def test_review_record_rejects_unknown_evidence_id(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    _record_changeset_flow(repo, session_path)
    bad_call = ToolCall(
        id="call-review-bad",
        name="review_record",
        arguments={
            "verdict": "accept",
            "findings": [{"severity": "low", "title": "无依据", "evidence": ["ghost-id"]}],
        },
    )
    stream = FauxStream(
        [FauxStep(tool_calls=(bad_call,), stop_reason="toolUse"), FauxStep(text="好")]
    )
    out, err = io.StringIO(), io.StringIO()
    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="请独立评审这次改动",
                cwd=str(repo),
                session_path=str(session_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()
    assert "[tool] review_record error" in err.getvalue()
    store = SessionStore(session_path, cwd=str(repo))
    assert not [
        entry
        for entry in store.branch()
        if isinstance(entry, CustomEntry) and entry.custom_kind == REVIEW_KIND
    ]


def test_cli_and_profile_extension_dirs_still_load(tmp_path: Path) -> None:
    assert not app_agents.global_extensions_dir().exists()
    cli_dir = tmp_path / "cli-extensions"
    profile_dir = tmp_path / "profile-extensions"
    write_tool_extension(cli_dir, "cli.py", "cli_tool", "cli-ok")
    write_tool_extension(profile_dir, "profile.py", "profile_tool", "profile-ok")
    profile = AgentProfile(name="demo", extensions=(profile_dir,))
    stream = FauxStream([FauxStep(text="好了")])
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                agent=profile,
                prompt="看工具",
                cwd=str(tmp_path),
                extensions=(str(cli_dir),),
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert {"cli_tool", "profile_tool"} <= tool_names(stream)
    assert err.getvalue() == ""


def _auto_agent(
    repo: Path,
    session_path: Path,
    main_stream: FauxStream,
    child_streams: list[FauxStream],
    interaction: object | None = None,
) -> GeneralAgent:
    streams = iter(child_streams)

    def stream_factory(provider: str, model: str) -> FauxStream:
        del provider, model
        return next(streams)

    return build_general_agent(
        profile=build_profile(),
        stream=main_stream,
        provider="faux",
        model="faux-1",
        cwd=str(repo),
        approval="bypass",
        extensions=[str(builtin_extensions_dir())],
        session=SessionStore(session_path, cwd=str(repo)),
        interaction=cast("Interaction", interaction),
        stream_factory=stream_factory,
    )


def _judge_step(intent: str, reason: str = "") -> FauxStep:
    payload = json.dumps({"intent": intent, "reason": reason}, ensure_ascii=False)
    return FauxStep(text=payload)


class _AnswerInteraction:
    """只回答提问的假交互通道; confirm 直接放行."""

    def __init__(self, answer: str | None) -> None:
        self.enabled = True
        self.answer = answer
        self.questions: list[Question] = []

    async def ask_user(self, question: Question) -> str | None:
        self.questions.append(question)
        return self.answer

    async def confirm(self, name: str, args: dict[str, JsonValue]) -> bool:
        del name, args
        return True


def _records_of(entries: Sequence[SessionEntry], kind: str) -> list[dict[str, JsonValue]]:
    return [
        cast("dict[str, JsonValue]", entry.data)
        for entry in entries
        if isinstance(entry, CustomEntry) and entry.custom_kind == kind
    ]


async def _drain_auto(agent: GeneralAgent, prompt: str) -> None:
    async for _event in agent.run(prompt):
        pass
    for _ in range(200):
        if not agent.subagent_manager.running:
            break
        await asyncio.sleep(0.01)


@needs_git
def test_changeset_auto_generates_after_turn_when_worktree_changed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    main_stream = FauxStream([FauxStep(text="改动完成."), _judge_step("change", "要求加文件")])
    child_stream = FauxStream(
        [
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="call-record",
                        name="changeset_record",
                        arguments={"base": "worktree", "title": "加说明文件"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="call-review",
                        name="review_record",
                        arguments={"base": "worktree", "verdict": "accept", "reason": "符合改动"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(text="变更评审已生成."),
        ]
    )
    agent = _auto_agent(repo, session_path, main_stream, [child_stream])

    asyncio.run(_drain_auto(agent, "给项目加一个说明文件"))

    judge = main_stream.requests[-1]
    assert judge.tools == []
    assert "给项目加一个说明文件" in str(judge.messages[-1].content)
    assert child_stream.requests
    task = child_stream.requests[0].messages[-1]
    assert isinstance(task, UserMessage)
    assert isinstance(task.content, str)
    assert "Changes completed." in task.content
    assert "base=worktree" in task.content and "changeset_record" in task.content
    assert "review_record" in task.content
    entries = SessionStore(session_path, cwd=str(repo)).branch()
    assert len(_records_of(entries, CHANGESET_KIND)) == 1
    assert len(_records_of(entries, REVIEW_KIND)) == 1
    children = [row for row in agent.subagent_manager.list_agents() if row.parent == "lead"]
    assert len(children) == 1, "后台生成不应再派生子代理"


@needs_git
def test_changeset_auto_off_skips_after_turn(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=False)
    main_stream = FauxStream([FauxStep(text="改动完成.")])
    child_stream = FauxStream([FauxStep(text="不该跑.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream])

    asyncio.run(_drain_auto(agent, "给项目加一个说明文件"))

    assert child_stream.requests == []
    assert [row for row in agent.subagent_manager.list_agents() if row.parent == "lead"] == []
    entries = SessionStore(session_path, cwd=str(repo)).branch()
    assert _records_of(entries, CHANGESET_KIND) == []
    assert _records_of(entries, REVIEW_KIND) == []


@needs_git
def test_changeset_auto_skips_discussion_turn(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    main_stream = FauxStream([FauxStep(text="这段是说明."), _judge_step("discuss", "只是询问")])
    child_stream = FauxStream([FauxStep(text="不该跑.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream])

    asyncio.run(_drain_auto(agent, "这个文件是做什么的?"))

    assert child_stream.requests == []
    assert [row for row in agent.subagent_manager.list_agents() if row.parent == "lead"] == []
    entries = SessionStore(session_path, cwd=str(repo)).branch()
    assert _records_of(entries, CHANGESET_KIND) == []
    assert _records_of(entries, REVIEW_KIND) == []


@needs_git
def test_changeset_auto_asks_user_when_intent_unclear(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    interaction = _AnswerInteraction("生成")
    main_stream = FauxStream([FauxStep(text="看完了."), _judge_step("unclear")])
    child_stream = FauxStream([FauxStep(text="变更评审已生成.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream], interaction)

    asyncio.run(_drain_auto(agent, "看一下"))

    assert len(interaction.questions) == 1
    question = interaction.questions[0]
    assert "变更说明与独立评审" in question.text
    assert question.options == ("生成", "不生成")
    assert question.recommended == "不生成"
    assert child_stream.requests, "用户选择生成后才派子代理"
    task = child_stream.requests[0].messages[-1]
    assert isinstance(task, UserMessage) and isinstance(task.content, str)
    assert "Changes completed." in task.content


@needs_git
def test_changeset_auto_skips_when_user_declines(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    interaction = _AnswerInteraction("不生成")
    main_stream = FauxStream([FauxStep(text="看完了."), _judge_step("unclear")])
    child_stream = FauxStream([FauxStep(text="不该跑.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream], interaction)

    asyncio.run(_drain_auto(agent, "看一下"))

    assert len(interaction.questions) == 1
    assert child_stream.requests == []
    assert [row for row in agent.subagent_manager.list_agents() if row.parent == "lead"] == []


@needs_git
def test_changeset_auto_without_ask_channel_skips_unclear(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    main_stream = FauxStream([FauxStep(text="看完了."), FauxStep(text="不是 JSON")])
    child_stream = FauxStream([FauxStep(text="不该跑.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream])

    asyncio.run(_drain_auto(agent, "看一下"))

    assert child_stream.requests == []
    assert [row for row in agent.subagent_manager.list_agents() if row.parent == "lead"] == []
    entries = SessionStore(session_path, cwd=str(repo)).branch()
    assert _records_of(entries, CHANGESET_KIND) == []


@needs_git
def test_changeset_unified_command_dispatches_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    _record_changeset_flow(repo, session_path)

    def fake_pr(cwd: Path, title: str, body: str) -> str:
        del cwd, title, body
        return "已创建 PR https://github.com/example/tao/pull/88"

    monkeypatch.setattr("app.changeset.publish_pr", fake_pr)
    old = _command_output(
        repo, session_path, "/cmd changes", "/cmd commit", "/cmd review", "/cmd pr"
    )
    new = _command_output(
        repo,
        session_path,
        "/cmd changeset changes",
        "/cmd changeset commit",
        "/cmd changeset review",
        "/cmd changeset pr",
    )
    assert new == old
    assert _command_output(
        repo, session_path, "/cmd changeset", "/cmd changeset show"
    ) == _command_output(repo, session_path, "/cmd changes", "/cmd changes")

    usage = _command_output(
        repo,
        session_path,
        "/cmd changeset nope",
        "/cmd changeset show branch extra",
        "/cmd changeset worktree extra",
    )
    assert usage.count("用法: /cmd changeset [show|commit|pr|mr|review] [worktree|branch]") == 3
    delegated = _command_output(
        repo,
        session_path,
        "/cmd changeset show nowhere",
        "/cmd changeset commit nowhere",
        "/cmd changeset review nowhere",
        "/cmd changeset pr nowhere",
        "/cmd changeset mr nowhere",
    )
    for action in ("show", "commit", "review", "pr", "mr"):
        assert f"用法: /cmd changeset {action} [worktree|branch]" in delegated
    aliases = _command_output(repo, session_path, "/cmd commit pr", "/cmd review mr")
    assert "用法: /cmd commit [worktree|branch]" in aliases
    assert "用法: /cmd review [worktree|branch]" in aliases
