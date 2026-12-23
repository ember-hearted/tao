"""工具、路径上下文、规则与沙箱解耦后的行为钉子."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from agent.agent import ManualAbort
from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.rules import RuleCall, RuleDecision, RulePipeline, WriteBoundaryRule
from ai.event import ToolExecutionEnd
from ai.message import JsonValue, ToolCall
from ai.path import PathContext
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import ToolContext, ToolResult
from app.agents import builtin_extensions_dir, merge_extension_dirs, project_extensions_dir
from app.profiles.default import build_profile
from workspace.sandbox import LocalSandbox, sandbox_from_flag
from workspace.tools.read import ReadTool
from workspace.tools.write import WriteTool


def _context(root: Path) -> ToolContext:
    path = PathContext.from_cwd(str(root))
    return ToolContext(cwd=path.root, signal=ManualAbort(), path=path)


def _text(result: ToolResult) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


def test_path_context_resolves_relative_to_session_root_not_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    (first / "note.txt").write_text("from-one")
    (second / "note.txt").write_text("from-two")
    monkeypatch.chdir(tmp_path)

    one = PathContext.from_cwd(str(first))
    two = PathContext.from_cwd(str(second))
    assert one.resolve("note.txt") == str((first / "note.txt").resolve())
    assert two.resolve("note.txt") == str((second / "note.txt").resolve())
    assert PathContext.from_cwd("one").root == str(first.resolve())

    read = ReadTool()
    left = asyncio.run(read.execute("1", {"path": "note.txt"}, _context(first)))
    right = asyncio.run(read.execute("2", {"path": "note.txt"}, _context(second)))
    assert "from-one" in _text(left)
    assert "from-two" in _text(right)
    assert os.getcwd() == str(tmp_path)


def test_read_tools_need_no_rules_inside_or_outside_cwd(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    inside = work / "inside.txt"
    outside = tmp_path / "outside.txt"
    hidden = work / ".tao"
    hidden.mkdir()
    secret = hidden / "models.json"
    inside.write_text("inside-ok")
    outside.write_text("outside-ok")
    secret.write_text("secret-ok")

    read = ReadTool()
    context = _context(work)
    assert "inside-ok" in _text(asyncio.run(read.execute("a", {"path": "inside.txt"}, context)))
    assert "outside-ok" in _text(asyncio.run(read.execute("b", {"path": str(outside)}, context)))
    relative_out = asyncio.run(read.execute("c", {"path": "../outside.txt"}, context))
    hidden = asyncio.run(read.execute("d", {"path": ".tao/models.json"}, context))
    assert "outside-ok" in _text(relative_out)
    assert "secret-ok" in _text(hidden)

    permissions = Permissions(mode="allow")
    path = PathContext.from_cwd(str(work))
    assert (
        asyncio.run(permissions.authorize("read", "read", {"path": str(outside)}, path=path))
        is None
    )


def test_write_tool_itself_does_not_enforce_workspace_boundary(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "leak.txt"
    result = asyncio.run(
        WriteTool().execute(
            "w",
            {"path": str(outside), "content": "escaped"},
            _context(work),
        )
    )
    assert not result.is_error
    assert outside.read_text() == "escaped"


def test_write_boundary_lives_in_the_rule_layer_and_can_be_swapped(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    path = PathContext.from_cwd(str(work))
    args: dict[str, JsonValue] = {"path": "../outside.txt", "content": "nope"}

    default = Permissions(mode="allow")
    denied = asyncio.run(default.authorize("write", "write", args, path=path))
    assert denied is not None and "拒绝写入" in denied

    open_rules = Permissions(mode="allow", rules=RulePipeline(()))
    assert asyncio.run(open_rules.authorize("write", "write", args, path=path)) is None

    class DenyAllWrites:
        def decide(self, call: RuleCall) -> tuple[RuleDecision, str | None]:
            if call.category == "write":
                return "deny", "custom-write-rule"
            return "allow", None

    custom = Permissions(mode="allow", rules=RulePipeline((DenyAllWrites(),)))
    write_args: dict[str, JsonValue] = {"path": "ok.txt"}
    assert (
        asyncio.run(custom.authorize("write", "write", write_args, path=path))
        == "custom-write-rule"
    )
    assert WriteBoundaryRule().decide(
        RuleCall(category="read", name="read", args={"path": "../x"}, path=path)
    ) == ("allow", None)


def test_agent_write_outside_cwd_is_denied_by_rules(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "outside.txt"
    stream = FauxStream(
        [
            FauxStep(
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write",
                        arguments={"path": str(outside), "content": "nope"},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(text="done"),
        ]
    )

    async def run() -> None:
        agent = GeneralAgent(
            profile=build_profile(),
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd=str(work),
            permissions=Permissions(mode="allow"),
        )
        try:
            results = [
                event.result
                async for event in agent.run("write outside")
                if isinstance(event, ToolExecutionEnd)
            ]
            assert len(results) == 1 and results[0].is_error
            assert not outside.exists()
        finally:
            await agent.close()

    asyncio.run(run())


def test_exec_boundary_is_enforced_by_approval_rules_not_bash_tool() -> None:
    asking = Permissions(mode="ask")
    denied = asyncio.run(asking.authorize("exec", "bash", {"command": "echo hi"}))
    assert denied is not None and "确认通道" in denied
    allowed = Permissions(mode="allow")
    assert asyncio.run(allowed.authorize("exec", "bash", {"command": "echo hi"})) is None
    readonly = Permissions(mode="read-only")
    assert asyncio.run(readonly.authorize("exec", "bash", {"command": "echo hi"}))


def test_sandbox_is_disabled_by_default_and_configurable(tmp_path: Path) -> None:
    closed = sandbox_from_flag(False, cwd=str(tmp_path))
    assert closed.enabled is False
    assert closed.mode == "off"
    path = PathContext.from_cwd(str(tmp_path))
    assert closed.check("write", "write", {"path": "../x"}, path) is None
    assert closed.wrap_argv(["bash", "-c", "true"], cwd=str(tmp_path)) == ["bash", "-c", "true"]

    opened = LocalSandbox(enabled=True, mode="workspace-write", path=path)
    assert opened.enabled is True
    denied = opened.check("write", "write", {"path": str(tmp_path.parent / "x")}, path)
    assert denied is not None
    assert opened.check("read", "read", {"path": str(tmp_path.parent / "x")}, path) is None


def test_dual_extension_dirs_load_global_then_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "project"
    home_ext = tmp_path / "home-ext"
    project_ext = work / ".tao" / "extensions"
    home_ext.mkdir(parents=True)
    project_ext.mkdir(parents=True)
    monkeypatch.setattr("app.agents.global_extensions_dir", lambda: home_ext)

    builtin = str(builtin_extensions_dir())
    merged = merge_extension_dirs([], build_profile(), cwd=str(work))
    assert merged == (builtin, str(home_ext), str(project_ext))
    assert project_extensions_dir(str(work)) == project_ext

    again = merge_extension_dirs([str(home_ext)], build_profile(), cwd=str(work))
    assert again == (builtin, str(home_ext), str(project_ext))
