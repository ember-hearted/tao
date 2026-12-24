"""全局扩展目录与启动期扩展错误输出的行为自检.

conftest 把 ~/.tao/extensions 指到临时目录下的 .tao/extensions, 所以在
tmp_path / ".tao" / "extensions" 写文件就是写用户级扩展; 不创建这个目录
就代表用户没有全局扩展.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import os
import shutil
import subprocess
import textwrap
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast
from unittest import mock

import pytest

import app.agents as app_agents
from agent.entry import CustomEntry, MessageEntry, SessionEntry
from agent.general import GeneralAgent
from agent.profile import AgentProfile
from agent.session import SessionStore
from ai.message import JsonValue, TextContent, ToolCall, ToolResultMessage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import JsonSchemaObject, ToolCategory, ToolContext, ToolResult, ToolUpdate
from app.agents import build_general_agent, builtin_extensions_dir, merge_extension_dirs
from app.changeset import (
    CHANGESET_KIND,
    REVIEW_KIND,
    change_version,
    commit_subject,
    record_changeset,
    render_commit,
    render_pr_body,
    requirement_from,
)
from app.print_mode import PrintOptions, run_print
from app.profiles.default import build_profile
from app.repl import ReplOptions, run_repl
from app.settings import changeset_auto_config, save_defaults
from app.web import ServeOptions, WebApp
from app.web.server import run_web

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


class _FakeBash:
    """测试用 bash 工具: 记录命令并返回固定输出."""

    name = "bash"
    label = "bash"
    description = "测试用 bash 工具."
    parameters = JsonSchemaObject(properties={"command": {"type": "string"}})
    constrained_sampling = None
    read_only = False
    category: ToolCategory = "exec"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema = None
    prompt_snippet = None
    prompt_guidelines = None

    def __init__(self, output: str) -> None:
        self.output = output
        self.commands: list[str] = []

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        command = params.get("command")
        if isinstance(command, str):
            self.commands.append(command)
        return ToolResult(content=[TextContent(text=self.output)])


_PR_URL = "https://github.com/example/repo/pull/12"


def _make_feature_repo(root: Path) -> Path:
    repo = _make_repo(root)
    _git(repo, "checkout", "-b", "feature")
    (repo / "b.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-m",
        "feature",
    )
    return repo


def _pr_create_call(call_id: str = "call-pr") -> ToolCall:
    return ToolCall(id=call_id, name="bash", arguments={"command": "gh pr create --fill"})


def _auto_agent(
    repo: Path,
    session_path: Path,
    main_stream: FauxStream,
    child_streams: Sequence[FauxStream],
    *,
    session: SessionStore | None = None,
) -> GeneralAgent:
    profile = replace(build_profile(), tools=(_FakeBash(_PR_URL),))
    store = session if session is not None else SessionStore(session_path, cwd=str(repo))
    streams = iter(child_streams)

    def stream_factory(provider: str, model: str) -> FauxStream:
        del provider, model
        return next(streams)

    return build_general_agent(
        profile=profile,
        stream=main_stream,
        provider="faux",
        model="faux-1",
        cwd=str(repo),
        approval="bypass",
        extensions=[str(builtin_extensions_dir())],
        session=store,
        stream_factory=stream_factory,
    )


async def _drain_run(agent: GeneralAgent, prompt: str) -> None:
    async for _event in agent.run(prompt):
        pass
    await agent.wait_for_idle()


def _records_of(entries: Sequence[SessionEntry], kind: str) -> list[dict[str, JsonValue]]:
    return [
        cast("dict[str, JsonValue]", entry.data)
        for entry in entries
        if isinstance(entry, CustomEntry) and entry.custom_kind == kind
    ]


def _subagent_notices(entries: Sequence[SessionEntry]) -> list[str]:
    return [
        entry.message.content
        for entry in entries
        if isinstance(entry, MessageEntry)
        and isinstance(entry.message, UserMessage)
        and isinstance(entry.message.content, str)
        and entry.message.content.startswith("source=subagent")
    ]


@needs_git
def test_changeset_auto_spawns_background_reviewer_after_pr_create(tmp_path: Path) -> None:
    repo = _make_feature_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    assert changeset_auto_config() is True
    main_stream = FauxStream(
        [
            FauxStep(tool_calls=(_pr_create_call(),), stop_reason="toolUse"),
            FauxStep(text="PR 已创建."),
        ]
    )
    child_stream = FauxStream(
        [
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="call-record",
                        name="changeset_record",
                        arguments={"base": "branch", "title": "加说明文件"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="call-review",
                        name="review_record",
                        arguments={"base": "branch", "verdict": "accept", "reason": "符合需求"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(text="已完成生成与评审."),
        ]
    )
    second_stream = FauxStream([FauxStep(text="再来一次.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream, second_stream])

    async def scenario() -> str:
        async for _event in agent.run("给项目加一个说明文件"):
            pass
        await agent.wait_for_idle()
        again = await agent.subagent_manager.spawn_background("再跑一次")
        await agent.wait_for_idle()
        return again

    again = asyncio.run(scenario())

    assert again == "lead/reviewer-2"
    assert len(main_stream.requests) == 2
    assert isinstance(main_stream.requests[1].messages[-1], ToolResultMessage)
    task_message = child_stream.requests[0].messages[-1]
    assert isinstance(task_message, UserMessage)
    task = task_message.content
    assert isinstance(task, str)
    assert "PR created." in task and "base=branch" in task
    assert "changeset_evidence" in task and "changeset_record" in task
    assert "review_record" in task

    entries = SessionStore(session_path, cwd=str(repo)).branch()
    requirement = requirement_from(entries)
    assert requirement is not None
    assert _subagent_notices(entries) == []
    changesets = _records_of(entries, CHANGESET_KIND)
    reviews = _records_of(entries, REVIEW_KIND)
    assert len(changesets) == 1 and len(reviews) == 1
    expected_key = change_version(repo, "branch").key
    for record in (changesets[0], reviews[0]):
        version = cast("dict[str, JsonValue]", record["version"])
        assert version["key"] == expected_key
        assert record["requirement_source"] == requirement.source

    rows = {row.name: row for row in agent.subagent_manager.list_agents()}
    assert rows["lead/reviewer"].status == "completed"
    assert rows["lead/reviewer"].active is False
    assert rows["lead/reviewer-2"].status == "completed"
    assert rows["lead/reviewer-2"].active is False
    assert agent.subagent_manager.running == ()


@needs_git
def test_changeset_auto_off_does_not_spawn_or_record(tmp_path: Path) -> None:
    repo = _make_feature_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    assert changeset_auto_config() is False
    main_stream = FauxStream(
        [
            FauxStep(tool_calls=(_pr_create_call(),), stop_reason="toolUse"),
            FauxStep(text="PR 已创建."),
        ]
    )
    child_stream = FauxStream([FauxStep(text="不该跑.")])
    agent = _auto_agent(repo, session_path, main_stream, [child_stream])

    asyncio.run(_drain_run(agent, "给项目加一个说明文件"))

    assert len(main_stream.requests) == 2
    assert isinstance(main_stream.requests[1].messages[-1], ToolResultMessage)
    assert child_stream.requests == []
    assert agent.subagent_manager.running == ()
    assert [row for row in agent.subagent_manager.list_agents() if row.parent == "lead"] == []
    entries = SessionStore(session_path, cwd=str(repo)).branch()
    assert _records_of(entries, CHANGESET_KIND) == []
    assert _records_of(entries, REVIEW_KIND) == []


@needs_git
def test_changeset_auto_with_fresh_changeset_spawns_review_only(tmp_path: Path) -> None:
    repo = _make_feature_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    store = SessionStore(session_path, cwd=str(repo))
    store.append_message(UserMessage(content="给项目加一个说明文件", timestamp=1))
    requirement = requirement_from(store.branch())
    assert requirement is not None
    version = change_version(repo, "branch")
    record_changeset(
        store,
        {
            "version": version.to_dict(),
            "requirement_source": requirement.source,
            "title": "加说明文件",
        },
    )
    main_stream = FauxStream(
        [
            FauxStep(tool_calls=(_pr_create_call(),), stop_reason="toolUse"),
            FauxStep(text="PR 已创建."),
        ]
    )
    child_stream = FauxStream(
        [
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="call-review",
                        name="review_record",
                        arguments={"base": "branch", "verdict": "accept", "reason": "符合需求"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(text="独立评审完成."),
        ]
    )
    agent = _auto_agent(repo, session_path, main_stream, [child_stream], session=store)

    asyncio.run(_drain_run(agent, "继续"))

    assert len(main_stream.requests) == 2
    task_message = child_stream.requests[0].messages[-1]
    assert isinstance(task_message, UserMessage)
    task = task_message.content
    assert isinstance(task, str)
    assert "review_record" in task and "base=branch" in task
    assert "changeset_record" not in task

    entries = SessionStore(session_path, cwd=str(repo)).branch()
    assert len(_records_of(entries, CHANGESET_KIND)) == 1
    reviews = _records_of(entries, REVIEW_KIND)
    assert len(reviews) == 1
    review_version = cast("dict[str, JsonValue]", reviews[0]["version"])
    assert review_version["key"] == version.key
    assert _subagent_notices(entries) == []


@needs_git
def test_changeset_auto_pr_command_spawns_review_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_feature_repo(tmp_path / "repo")
    session_path = tmp_path / "session.jsonl"
    save_defaults(changeset_auto=True)
    store = SessionStore(session_path, cwd=str(repo))
    store.append_message(UserMessage(content="给项目加一个说明文件", timestamp=1))
    requirement = requirement_from(store.branch())
    assert requirement is not None
    version = change_version(repo, "branch")
    record_changeset(
        store,
        {
            "version": version.to_dict(),
            "requirement_source": requirement.source,
            "title": "加说明文件",
        },
    )
    child_stream = FauxStream(
        [
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="call-review",
                        name="review_record",
                        arguments={"base": "branch", "verdict": "accept", "reason": "符合需求"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(text="独立评审完成."),
        ]
    )
    agent = _auto_agent(repo, session_path, FauxStream([]), [child_stream], session=store)

    def fake_pr(cwd: Path, title: str, body: str) -> str:
        del cwd, title, body
        return "已创建 PR https://github.com/example/repo/pull/13"

    monkeypatch.setattr("app.changeset.publish_pr", fake_pr)
    assert agent.extensions is not None
    handler = agent.extensions.commands()["pr"].handler

    async def scenario() -> str:
        outcome = handler("branch")
        result = await outcome if inspect.isawaitable(outcome) else outcome
        await agent.wait_for_idle()
        return result or ""

    shown = asyncio.run(scenario())

    assert "已创建 PR https://github.com/example/repo/pull/13" in shown
    task_message = child_stream.requests[0].messages[-1]
    assert isinstance(task_message, UserMessage)
    task = task_message.content
    assert isinstance(task, str)
    assert "review_record" in task and "changeset_record" not in task
    entries = SessionStore(session_path, cwd=str(repo)).branch()
    reviews = _records_of(entries, REVIEW_KIND)
    assert len(reviews) == 1
    review_version = cast("dict[str, JsonValue]", reviews[0]["version"])
    assert review_version["key"] == version.key
    assert _subagent_notices(entries) == []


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
