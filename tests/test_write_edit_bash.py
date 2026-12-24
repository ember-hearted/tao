"""A5 写类工具自检. write / edit / bash 的行为对齐 pi.

覆盖: 目录创建、成功文本、精确与渐进模糊替换、唯一性与重叠、BOM 与 CRLF、
退出码、尾部截断与完整输出文件、超时、中止、bash 进度回调与会话环境注入、
契约字段与结构化结果。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent.permissions import Permissions
from ai.message import JsonValue, TextContent
from ai.tool import ToolContext, ToolResult
from workspace.tools.bash import BashTool, _session_env, find_bash
from workspace.tools.edit import EditTool
from workspace.tools.registry import ToolRegistry
from workspace.tools.write import WriteTool

HAS_BASH = shutil.which("bash") is not None


class Abort:
    def __init__(self, aborted: bool = False) -> None:
        self.aborted = aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def run_tool(
    tool: object,
    cwd: str,
    *,
    aborted: bool = False,
    on_update: Callable[[ToolResult], None] | None = None,
    **args: JsonValue,
) -> ToolResult:
    context = ToolContext(cwd=cwd, signal=Abort(aborted), on_update=on_update)
    return asyncio.run(
        tool.execute("call-1", dict(args), context, on_update)  # type: ignore[attr-defined]
    )


class WriteEditTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_creates_parents_and_content(self) -> None:
        result = run_tool(WriteTool(), str(self.root), path="sub/a.txt", content="hello")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "Successfully wrote to sub/a.txt")
        self.assertEqual((self.root / "sub" / "a.txt").read_text(encoding="utf-8"), "hello")

    def test_write_replace_failure_keeps_original(self) -> None:
        path = self.root / "original.txt"
        path.write_bytes(b"old")
        with patch("os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            run_tool(WriteTool(), str(self.root), path=path.name, content="changed")
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_write_structured_content(self) -> None:
        result = run_tool(WriteTool(), str(self.root), path="a.txt", content="abc")
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertEqual(structured["bytes"], 3)
        self.assertTrue(str(structured["path"]).endswith("a.txt"))
        self.assertIn("duration_ms", structured)
        duration = result.duration_ms
        assert duration is not None
        self.assertGreaterEqual(duration, 0)

    def test_write_abort_raises(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            run_tool(WriteTool(), str(self.root), path="a.txt", content="x", aborted=True)
        self.assertEqual(str(caught.exception), "Operation aborted")

    def test_edit_single_replacement(self) -> None:
        (self.root / "a.txt").write_bytes(b"alpha\nbeta\n")
        result = run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "beta", "newText": "gamma"}],
        )
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "Successfully replaced 1 block(s) in a.txt.")
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "alpha\ngamma\n")
        details = result.details
        assert isinstance(details, dict)
        self.assertIn("-", str(details["diff"]))
        self.assertIn("+", str(details["diff"]))
        self.assertIn("---", str(details["patch"]))

    def test_edit_structured_content(self) -> None:
        (self.root / "a.txt").write_bytes(b"alpha\n")
        result = run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "alpha", "newText": "beta"}],
        )
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertEqual(structured["edits"], 1)
        self.assertTrue(str(structured["path"]).endswith("a.txt"))
        self.assertIn("duration_ms", structured)
        duration = result.duration_ms
        assert duration is not None
        self.assertGreaterEqual(duration, 0)

    def test_edit_fuzzy_trailing_whitespace(self) -> None:
        (self.root / "a.txt").write_bytes(b"hello  \nworld\n")
        result = run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "hello\nworld", "newText": "HELLO\nworld"}],
        )
        self.assertFalse(result.is_error)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"HELLO\nworld\n")

    def test_edit_fuzzy_quotes_dashes_spaces_and_fullwidth(self) -> None:
        cases = (
            ("a\u2018b\u2019\n", "a'b'", b"x\n"),
            ("left\u2014right\n", "left-right", b"x\n"),
            ("a\u00a0b\n", "a b", b"x\n"),
            ("caf\uff1a\n", "caf:", b"x\n"),
        )
        for index, (content, old_text, expected) in enumerate(cases):
            with self.subTest(index=index):
                path = self.root / f"f{index}.txt"
                path.write_bytes(content.encode("utf-8"))
                result = run_tool(
                    EditTool(),
                    str(self.root),
                    path=path.name,
                    edits=[{"oldText": old_text, "newText": "x"}],
                )
                self.assertFalse(result.is_error)
                self.assertEqual(path.read_bytes(), expected)

    def test_edit_duplicate_at_trailing_level(self) -> None:
        (self.root / "a.txt").write_bytes(b"a  \nb\na\t\nb\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "a \nb", "newText": "x"}],
            )
        self.assertIn("Found 2 occurrences", str(caught.exception))

    def test_edit_duplicate_at_full_normalization(self) -> None:
        (self.root / "a.txt").write_bytes("a\u2014b\na\u2013b\n".encode())
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "a-b", "newText": "x"}],
            )
        self.assertIn("Found 2 occurrences", str(caught.exception))

    def test_edit_not_found_after_all_levels(self) -> None:
        (self.root / "a.txt").write_bytes(b"alpha\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "zzz", "newText": "y"}],
            )
        self.assertIn("Could not find the exact text in a.txt", str(caught.exception))

    def test_edit_multiple_disjoint(self) -> None:
        (self.root / "a.txt").write_bytes(b"one\ntwo\nthree\n")
        result = run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[
                {"oldText": "one", "newText": "ONE"},
                {"oldText": "three", "newText": "THREE"},
            ],
        )
        self.assertFalse(result.is_error)
        self.assertIn("2 block(s)", result_text(result))
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "ONE\ntwo\nTHREE\n")

    def test_edit_missing_text(self) -> None:
        (self.root / "a.txt").write_bytes(b"alpha\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "z", "newText": "y"}],
            )
        self.assertIn("Could not find the exact text in a.txt", str(caught.exception))

    def test_edit_duplicate_text(self) -> None:
        (self.root / "a.txt").write_bytes(b"x\nx\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "x", "newText": "y"}],
            )
        self.assertIn("Found 2 occurrences", str(caught.exception))

    def test_edit_overlap(self) -> None:
        (self.root / "a.txt").write_bytes(b"abcdef\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[
                    {"oldText": "abc", "newText": "X"},
                    {"oldText": "cde", "newText": "Y"},
                ],
            )
        self.assertIn("overlap in a.txt", str(caught.exception))

    def test_edit_empty_edits(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            run_tool(EditTool(), str(self.root), path="a.txt", edits=[])
        self.assertEqual(
            str(caught.exception),
            "Edit tool input is invalid. edits must contain at least one replacement.",
        )

    def test_edit_empty_old_text(self) -> None:
        (self.root / "a.txt").write_bytes(b"a\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "", "newText": "y"}],
            )
        self.assertIn("oldText must not be empty in a.txt", str(caught.exception))

    def test_edit_no_change(self) -> None:
        (self.root / "a.txt").write_bytes(b"a\n")
        with self.assertRaises(RuntimeError) as caught:
            run_tool(
                EditTool(),
                str(self.root),
                path="a.txt",
                edits=[{"oldText": "a", "newText": "a"}],
            )
        self.assertIn("No changes made to a.txt", str(caught.exception))

    def test_edit_preserves_crlf(self) -> None:
        (self.root / "a.txt").write_bytes(b"a\r\nb\r\n")
        run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "b", "newText": "c"}],
        )
        self.assertEqual((self.root / "a.txt").read_bytes(), b"a\r\nc\r\n")

    def test_edit_accepts_crlf_in_old_text(self) -> None:
        (self.root / "a.txt").write_bytes(b"a\r\nb\r\n")
        run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "a\r\nb", "newText": "a\r\nB"}],
        )
        self.assertEqual((self.root / "a.txt").read_bytes(), b"a\r\nB\r\n")

    def test_edit_preserves_bom(self) -> None:
        (self.root / "a.txt").write_bytes("\ufeffhello".encode())
        run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "hello", "newText": "hi"}],
        )
        self.assertEqual((self.root / "a.txt").read_bytes(), "\ufeffhi".encode())

    def test_edit_keeps_untouched_mixed_line_endings(self) -> None:
        (self.root / "a.txt").write_bytes(b"a\r\nb\nc\r\n")
        run_tool(
            EditTool(),
            str(self.root),
            path="a.txt",
            edits=[{"oldText": "b", "newText": "B"}],
        )
        self.assertEqual((self.root / "a.txt").read_bytes(), b"a\r\nB\nc\r\n")

    def test_contract_fields(self) -> None:
        for tool in (WriteTool(), EditTool()):
            self.assertEqual(tool.execution_mode, "sequential")
            self.assertIsNotNone(tool.output_schema)
            self.assertTrue(tool.prompt_guidelines)
            args: JsonValue = {"path": "a.txt"}
            self.assertEqual(tool.prepare_arguments(args), args)

    def test_registry_rejects_inconsistent_category(self) -> None:
        tool = WriteTool()
        tool.read_only = True
        registry = ToolRegistry()
        with self.assertRaises(ValueError):
            registry.add(tool)


@unittest.skipUnless(HAS_BASH, "需要 bash 才能跑命令测试")
class BashTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_echo(self) -> None:
        result = run_tool(BashTool(), str(self.root), command="echo hi")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "hi\n")

    def test_non_zero_exit_is_error_result(self) -> None:
        result = run_tool(BashTool(), str(self.root), command="echo oops; exit 3")
        self.assertTrue(result.is_error)
        self.assertIn("Command exited with code 3", result_text(result))

    def test_no_output(self) -> None:
        result = run_tool(BashTool(), str(self.root), command="true")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "(no output)")

    def test_tail_truncation_saves_full_output(self) -> None:
        result = run_tool(BashTool(), str(self.root), command="seq 1 3000")
        self.assertFalse(result.is_error)
        text = result_text(result)
        self.assertIn("[Showing lines", text)
        self.assertIn("3000", text)
        details = result.details
        assert isinstance(details, dict)
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertTrue(structured["truncated"])
        self.assertNotEqual(structured["output"], Path(str(details["fullOutputPath"])).read_text())
        path = details.get("fullOutputPath")
        self.assertIsInstance(path, str)
        assert isinstance(path, str)
        self.assertTrue(Path(path).exists())
        Path(path).unlink()

    def test_structured_content(self) -> None:
        result = run_tool(BashTool(), str(self.root), command="echo hi")
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertEqual(structured["exit_code"], 0)
        self.assertEqual(structured["output"], "hi\n")
        self.assertFalse(structured["truncated"])
        self.assertIn("wall_time_seconds", structured)
        self.assertIn("duration_ms", structured)
        duration = result.duration_ms
        assert duration is not None
        self.assertGreaterEqual(duration, 0)

    def test_progress_updates_at_least_twice(self) -> None:
        updates: list[ToolResult] = []
        result = run_tool(
            BashTool(),
            str(self.root),
            command="for i in 1 2 3; do echo $i; sleep 0.12; done",
            on_update=updates.append,
        )
        self.assertFalse(result.is_error)
        self.assertGreaterEqual(len(updates), 2)
        partials = [result_text(update) for update in updates]
        self.assertTrue(any("1" in partial for partial in partials))
        self.assertIn("3", result_text(result))

    def test_temp_dir_is_per_workspace_and_created_only_on_demand(self) -> None:
        run_tool(BashTool(), str(self.root), command="true")
        self.assertFalse((self.root / "temp").exists())
        result = run_tool(
            BashTool(),
            str(self.root),
            command='mkdir -p "$TAO_TEMP_DIR" && echo probe > "$TAO_TEMP_DIR/probe.py"',
        )
        self.assertFalse(result.is_error)
        self.assertEqual((self.root / "temp" / "probe.py").read_text().strip(), "probe")
        self.assertFalse((self.root / "probe.py").exists())

    def test_session_env_injected(self) -> None:
        context = ToolContext(
            cwd=str(self.root),
            signal=Abort(),
            session_id="sess-1",
            provider="faux",
            model="faux-1",
        )
        result = asyncio.run(
            BashTool().execute(
                "call-1",
                {
                    "command": (
                        'echo "$TAO_SESSION_ID|$TAO_SESSION_PROVIDER|'
                        '$TAO_SESSION_MODEL"; '
                        'test -n "$TAO_WORKSPACE" && echo workspace-set'
                    )
                },
                context,
            )
        )
        text = result_text(result)
        self.assertIn("sess-1|faux|faux-1", text)
        self.assertIn("workspace-set", text)

    def test_session_env_absent_when_context_has_no_fields(self) -> None:
        env = _session_env(ToolContext(cwd=str(self.root), signal=Abort()))
        self.assertNotIn("TAO_SESSION_ID", env)
        self.assertNotIn("TAO_SESSION_PROVIDER", env)
        self.assertNotIn("TAO_SESSION_MODEL", env)

    def test_session_env_hygiene_keeps_session_variables(self) -> None:
        context = ToolContext(
            cwd=str(self.root),
            signal=Abort(),
            session_id="sess-1",
            provider="faux",
            model="faux-1",
        )
        env = _session_env(context)
        self.assertEqual(env["NO_COLOR"], "1")
        self.assertEqual(env["TERM"], "dumb")
        self.assertEqual(env["PAGER"], "cat")
        self.assertEqual(env["GIT_PAGER"], "cat")
        self.assertEqual(env["TAO_SESSION_ID"], "sess-1")
        self.assertEqual(env["TAO_SESSION_PROVIDER"], "faux")
        self.assertEqual(env["TAO_SESSION_MODEL"], "faux-1")
        self.assertEqual(env["TAO_WORKSPACE"], str(self.root))

    def test_timeout(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            run_tool(BashTool(), str(self.root), command="sleep 5", timeout=0.2)
        self.assertIn("Command timed out 0.2 seconds", str(caught.exception))

    def test_abort_before_run(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            run_tool(BashTool(), str(self.root), command="echo hi", aborted=True)
        self.assertEqual(str(caught.exception), "Operation aborted")

    def test_abort_from_event_loop_stops_before_side_effect(self) -> None:
        async def run() -> None:
            signal = Abort()
            context = ToolContext(cwd=str(self.root), signal=signal)
            asyncio.get_running_loop().call_later(0.05, setattr, signal, "aborted", True)
            with self.assertRaisesRegex(RuntimeError, "Command aborted"):
                await BashTool().execute("c", {"command": "sleep 0.4; echo late > late"}, context)
            await asyncio.sleep(0.5)
            self.assertFalse((self.root / "late").exists())

        asyncio.run(run())

    def test_default_deadline_and_capped_override(self) -> None:
        tool = BashTool(execution_timeout=0.1, max_execution_timeout=0.2)
        with self.assertRaisesRegex(RuntimeError, "Command timed out 0.1 seconds"):
            run_tool(tool, str(self.root), command="sleep 2")
        with self.assertRaisesRegex(RuntimeError, "Command timed out 0.2 seconds"):
            run_tool(tool, str(self.root), command="sleep 2", timeout=999)

    def test_abort_mid_run_kills_process(self) -> None:
        signal = Abort()
        context = ToolContext(cwd=str(self.root), signal=signal)
        timer = threading.Timer(0.1, lambda: setattr(signal, "aborted", True))
        timer.start()
        try:
            with self.assertRaises(RuntimeError) as caught:
                asyncio.run(BashTool().execute("call-1", {"command": "sleep 5"}, context))
        finally:
            timer.cancel()
        self.assertIn("Command aborted", str(caught.exception))

    def test_contract_fields(self) -> None:
        tool = BashTool()
        self.assertEqual(tool.execution_mode, "sequential")
        self.assertIsNotNone(tool.output_schema)
        self.assertTrue(tool.prompt_guidelines)
        args: JsonValue = {"command": "true", "timeout": 5}
        self.assertEqual(tool.prepare_arguments(args), args)

    def test_timeout_is_required_and_states_configured_cap(self) -> None:
        self.assertEqual(BashTool().parameters.required, ("command", "timeout"))
        tool = BashTool(execution_timeout=30, max_execution_timeout=45)
        timeout = tool.parameters.properties["timeout"]
        assert isinstance(timeout, dict)
        self.assertIn("45", str(timeout["description"]))

    def test_environment_passthrough(self) -> None:
        name = "TAO_B3_PASSTHROUGH"
        previous = os.environ.get(name)
        os.environ[name] = "kept"
        try:
            result = run_tool(BashTool(), str(self.root), command=f"echo ${name}")
        finally:
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        self.assertIn("kept", result_text(result))


class FindBashTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tao_bash_path_wins_when_file_exists(self) -> None:
        exe = self.root / "custom-bash"
        exe.write_text("")
        with (
            patch.dict(os.environ, {"TAO_BASH_PATH": str(exe)}),
            patch("workspace.tools.bash.shutil.which", return_value="/usr/bin/bash"),
        ):
            self.assertEqual(find_bash(), str(exe))

    def test_missing_tao_bash_path_falls_through_to_which(self) -> None:
        with (
            patch.dict(os.environ, {"TAO_BASH_PATH": str(self.root / "missing")}),
            patch("workspace.tools.bash.shutil.which", return_value="/usr/bin/bash"),
        ):
            self.assertEqual(find_bash(), "/usr/bin/bash")

    def test_windows_standard_location_after_which(self) -> None:
        exe = self.root / "bash.exe"
        exe.write_text("")
        with (
            patch.dict(os.environ, {"TAO_BASH_PATH": ""}),
            patch("workspace.tools.bash.shutil.which", return_value=None),
            patch("workspace.tools.bash.sys.platform", "win32"),
            patch(
                "workspace.tools.bash._WINDOWS_BASH_PATHS",
                (str(self.root / "missing"), str(exe)),
            ),
        ):
            self.assertEqual(find_bash(), str(exe))

    def test_git_sibling_location_under_cmd_and_bin(self) -> None:
        for folder in ("cmd", "bin"):
            with self.subTest(folder=folder):
                git_dir = self.root / folder / "Git" / folder
                git_dir.mkdir(parents=True, exist_ok=True)
                git = git_dir / "git.exe"
                git.write_text("")
                bash_exe = git_dir.parent / "bin" / "bash.exe"
                bash_exe.parent.mkdir(parents=True, exist_ok=True)
                bash_exe.write_text("")
                git_path = str(git)
                with (
                    patch.dict(os.environ, {"TAO_BASH_PATH": ""}),
                    patch("workspace.tools.bash.sys.platform", "win32"),
                    patch("workspace.tools.bash._WINDOWS_BASH_PATHS", ()),
                    patch("workspace.tools.bash.shutil.which") as which,
                ):

                    def lookup(name: str, path: str = git_path) -> str | None:
                        return path if name == "git" else None

                    which.side_effect = lookup
                    self.assertEqual(find_bash(), str(bash_exe))

    def test_non_windows_without_bash_returns_none(self) -> None:
        exe = self.root / "bash.exe"
        exe.write_text("")
        with (
            patch.dict(os.environ, {"TAO_BASH_PATH": ""}),
            patch("workspace.tools.bash.shutil.which", return_value=None),
            patch("workspace.tools.bash.sys.platform", "linux"),
            patch("workspace.tools.bash._WINDOWS_BASH_PATHS", (str(exe),)),
        ):
            self.assertIsNone(find_bash())


class PermissionTest(unittest.TestCase):
    def test_write_denied_in_read_only(self) -> None:
        self.assertIsNotNone(Permissions().denial("write"))
        self.assertIsNone(Permissions().denial("read"))

    def test_write_and_exec_allowed_in_allow(self) -> None:
        self.assertIsNone(Permissions(mode="allow").denial("write"))
        self.assertIsNone(Permissions(mode="allow").denial("exec"))
        self.assertIsNone(Permissions(mode="bypass").denial("write"))
        self.assertIsNone(Permissions(mode="bypass").denial("exec"))

    def test_exec_denied_in_read_only(self) -> None:
        self.assertIsNotNone(Permissions().denial("exec"))


if __name__ == "__main__":
    unittest.main()
