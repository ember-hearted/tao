"""ls / find / grep 自检. 期望值按 pi 的 ls.ts / find.ts / grep.ts 行为推导.

重点: 输出形状(目录斜杠、file:line: 文本、context 行用 `-` 分隔)、limit 与
50KB 截断提示、.gitignore 与嵌套规则、中止信号、错误路径, 以及 literal /
ignoreCase / context / glob 这些分支. glob 编译与 .gitignore 规则另有直接单测.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent.jobs import JobManager, JobPolicy
from ai.message import JsonValue, TextContent
from ai.tool import AbortHandle, Tool, ToolContext, ToolResult
from workspace.tools.find import FindTool, compile_search_glob, relative_display_path
from workspace.tools.grep import GrepTool
from workspace.tools.ignore import (
    _glob_expression,
    compile_glob,
    is_ignored,
    iter_files,
    load_ignore_layer,
    parse_gitignore,
)
from workspace.tools.ls import LsTool
from workspace.tools.truncate import GREP_MAX_LINE_LENGTH, truncate_line


class Abort:
    def __init__(self, aborted: bool = False) -> None:
        self.aborted = aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


class AbortAfterFirstCheck:
    """第一次查 aborted 返回 False, 之后返回 True. 用来覆盖遍历中途的中止分支."""

    def __init__(self) -> None:
        self._checks = 0

    @property
    def aborted(self) -> bool:
        self._checks += 1
        return self._checks > 1

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def run_tool(
    tool: Tool,
    cwd: str,
    *,
    signal: AbortHandle | None = None,
    **args: JsonValue,
) -> ToolResult:
    context = ToolContext(cwd=cwd, signal=signal or Abort())
    return asyncio.run(tool.execute("call", dict(args), context))


def run_tool_args(tool: Tool, cwd: str, args: dict[str, JsonValue]) -> ToolResult:
    """参数表已经是字典时用这个, 免得 **kwargs 与 signal 形参在类型上打架."""
    context = ToolContext(cwd=cwd, signal=Abort())
    return asyncio.run(tool.execute("call", dict(args), context))


class TreeTest(unittest.TestCase):
    """每个用例一棵独立的临时目录树."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # macOS 的 TMPDIR 指向 /var, 解析成 /private/var 才能和工具的路径比较对齐.
        self.root = Path(self._tmp.name).resolve()

    def write(self, name: str, text: str) -> Path:
        return self.write_bytes(name, text.encode("utf-8"))

    def write_bytes(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # 用字节写, 避免 Windows 文本模式把 \n 换成 \r\n.
        path.write_bytes(data)
        return path

    def mkdir(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path


class GlobMatchTest(unittest.TestCase):
    """find/grep 共用的 glob 编译: 含斜杠锚定, 不含斜杠按名字任意深度."""

    def test_basename_pattern_matches_at_any_depth(self) -> None:
        matcher = compile_search_glob("*.py")
        self.assertIsNotNone(matcher.match("a.py"))
        self.assertIsNotNone(matcher.match("x/y/a.py"))
        self.assertIsNone(matcher.match("a.pyc"))

    def test_lowercase_pattern_ignores_case(self) -> None:
        # fd 的智能大小写: 全小写模式按忽略大小写匹配.
        matcher = compile_search_glob("*.txt")
        self.assertIsNotNone(matcher.match("UPPER.TXT"))
        self.assertIsNone(compile_search_glob("*.PY", ignore_case=False).match("a.py"))

    def test_path_pattern_is_anchored_at_search_root(self) -> None:
        matcher = compile_search_glob("src/**/*.ts")
        self.assertIsNotNone(matcher.match("src/a.ts"))
        self.assertIsNotNone(matcher.match("src/x/a.ts"))
        self.assertIsNone(matcher.match("pkg/src/a.ts"))
        self.assertIsNotNone(compile_search_glob("**/src/*.ts").match("pkg/src/a.ts"))

    def test_leading_dot_slash_is_dropped(self) -> None:
        self.assertIsNotNone(compile_search_glob("./src/*.py").match("src/a.py"))

    def test_question_mark_and_character_class(self) -> None:
        self.assertIsNotNone(compile_search_glob("?.md").match("a.md"))
        self.assertIsNone(compile_search_glob("?.md").match("ab.md"))
        matcher = compile_search_glob("[ab].txt")
        self.assertIsNotNone(matcher.match("a.txt"))
        self.assertIsNotNone(matcher.match("b.txt"))
        self.assertIsNone(matcher.match("c.txt"))

    def test_unclosed_character_class_is_literal(self) -> None:
        self.assertIsNotNone(compile_glob("[abc").match("[abc"))
        self.assertIsNone(compile_glob("[abc").match("abc"))

    def test_relative_display_path_uses_posix(self) -> None:
        self.assertEqual(relative_display_path(os.path.join("a", "b.txt"), os.getcwd()), "a/b.txt")


class IgnoreRulesTest(TreeTest):
    """`.gitignore` 解析的直接单测, 补齐遍历测试看不到的边角."""

    def test_escaped_markers_are_literal(self) -> None:
        rules = parse_gitignore("\\#literal\n\\!bang\n")
        self.assertEqual(len(rules), 2)
        self.assertFalse(rules[0].negated)
        self.assertIsNotNone(rules[0].regex.match("#literal"))
        self.assertFalse(rules[1].negated)
        self.assertIsNotNone(rules[1].regex.match("!bang"))

    def test_dir_only_rule_skips_files(self) -> None:
        self.write("a/.gitignore", "build/\n")
        self.mkdir("a/build")
        layer = load_ignore_layer(str(self.root / "a"))
        self.assertTrue(is_ignored(str(self.root / "a" / "build"), is_dir=True, layers=(layer,)))
        self.assertFalse(is_ignored(str(self.root / "a" / "build"), is_dir=False, layers=(layer,)))

    def test_negation_wins_over_earlier_rule(self) -> None:
        self.write(".gitignore", "*.log\n!keep.log\n")
        layer = load_ignore_layer(str(self.root))
        self.assertTrue(is_ignored(str(self.root / "a.log"), is_dir=False, layers=(layer,)))
        self.assertFalse(is_ignored(str(self.root / "keep.log"), is_dir=False, layers=(layer,)))

    def test_layer_outside_the_path_is_skipped(self) -> None:
        self.write("a/.gitignore", "*.txt\n")
        layer = load_ignore_layer(str(self.root / "a"))
        other = self.mkdir("b") / "x.txt"
        self.assertFalse(is_ignored(str(other), is_dir=False, layers=(layer,)))

    def test_missing_gitignore_is_an_empty_layer(self) -> None:
        layer = load_ignore_layer(str(self.root / "nope"))
        self.assertEqual(layer.rules, ())

    def test_unreadable_directory_yields_nothing(self) -> None:
        self.write("a.txt", "x")
        with mock.patch("workspace.tools.ignore.os.listdir", side_effect=OSError("denied")):
            self.assertEqual(list(iter_files(str(self.root))), [])

    def test_entries_that_are_not_files_are_skipped(self) -> None:
        self.write("a.txt", "x")
        with mock.patch("workspace.tools.ignore.os.path.isfile", return_value=False):
            self.assertEqual(list(iter_files(str(self.root))), [])

    def test_comments_blanks_and_empty_rules_are_dropped(self) -> None:
        self.assertEqual(parse_gitignore("# comment\n\n!\n/\n"), ())

    def test_anchored_rule_matches_only_at_layer_root(self) -> None:
        rules = parse_gitignore("/a.txt\n")
        self.assertEqual(len(rules), 1)
        self.assertIsNotNone(rules[0].regex.match("a.txt"))
        self.assertIsNone(rules[0].regex.match("sub/a.txt"))


class GlobEdgeCaseTest(unittest.TestCase):
    """glob 编译的边角: 字符类取反/范围、裸 `**`、前导斜杠、反斜杠转义."""

    def test_negated_and_ranged_character_classes(self) -> None:
        self.assertIsNone(compile_glob("[!a].txt").match("a.txt"))
        self.assertIsNotNone(compile_glob("[!a].txt").match("b.txt"))
        self.assertIsNone(compile_glob("[^a].txt").match("a.txt"))
        self.assertIsNotNone(compile_glob("[a-c].txt").match("b.txt"))
        self.assertIsNotNone(compile_glob("[]abc]").match("b"))

    def test_double_star_without_slash_matches_across_directories(self) -> None:
        self.assertIsNotNone(compile_glob("a**").match("abc"))
        self.assertIsNotNone(compile_glob("**").match("x/y"))

    def test_leading_slash_is_anchored(self) -> None:
        self.assertIsNotNone(compile_glob("/src/*.py").match("src/a.py"))
        self.assertIsNone(compile_glob("/src/*.py").match("pkg/src/a.py"))

    def test_backslash_escapes_a_glob_character(self) -> None:
        # Windows 上 compile_glob 先把 \ 当路径分隔符, 这里直接测内部编译.
        self.assertIsNotNone(re.match(_glob_expression("a\\*b"), "a*b"))


class LsToolTest(TreeTest):
    def test_sorted_entries_with_directory_suffix(self) -> None:
        self.write("a.txt", "a")
        self.write(".dot", "d")
        self.mkdir("b")
        result = run_tool(LsTool(), str(self.root))
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "\n".join([".dot", "a.txt", "b/"]))
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertEqual(structured["entries"], 3)
        self.assertFalse(structured["truncated"])

    def test_default_path_is_cwd(self) -> None:
        self.write("only.txt", "x")
        result = run_tool(LsTool(), str(self.root))
        self.assertEqual(result_text(result), "only.txt")

    def test_empty_directory(self) -> None:
        result = run_tool(LsTool(), str(self.root))
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "(empty directory)")

    def test_limit_notice(self) -> None:
        for index in range(1, 6):
            self.write(f"a{index}.txt", "x")
        result = run_tool(LsTool(), str(self.root), limit=2)
        self.assertEqual(
            result_text(result),
            "a1.txt\na2.txt\n\n[2 entries limit reached. Use limit=4 for more]",
        )
        details = result.details
        assert isinstance(details, dict)
        self.assertEqual(details["entryLimitReached"], 2)

    def test_limit_zero_lists_one_entry(self) -> None:
        self.write("a.txt", "x")
        self.write("b.txt", "x")
        result = run_tool(LsTool(), str(self.root), limit=0)
        self.assertTrue(result_text(result).startswith("a.txt\n\n[1 entries limit reached"))

    def test_missing_path(self) -> None:
        result = run_tool(LsTool(), str(self.root), path="nope")
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), f"Path not found: {self.root / 'nope'}")

    def test_not_a_directory(self) -> None:
        self.write("a.txt", "x")
        result = run_tool(LsTool(), str(self.root), path="a.txt")
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), f"Not a directory: {self.root / 'a.txt'}")

    def test_abort_before_listing(self) -> None:
        self.write("a.txt", "x")
        result = run_tool(LsTool(), str(self.root), signal=Abort(aborted=True))
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_abort_during_listing(self) -> None:
        self.write("a.txt", "x")
        self.write("b.txt", "x")
        result = run_tool(LsTool(), str(self.root), signal=AbortAfterFirstCheck())
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_bad_limit_type(self) -> None:
        result = run_tool(LsTool(), str(self.root), limit="many")
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "limit 必须是数字")
        self.assertEqual(
            result_text(run_tool(LsTool(), str(self.root), limit=True)),
            "limit 必须是数字",
        )
        self.assertEqual(
            result_text(run_tool(LsTool(), str(self.root), limit=float("inf"))),
            "limit 必须是有限数字",
        )

    def test_bad_path_type(self) -> None:
        result = run_tool(LsTool(), str(self.root), path=5)
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "path 必须是字符串")

    def test_unreadable_directory(self) -> None:
        with mock.patch("workspace.tools.ls.os.listdir", side_effect=PermissionError("denied")):
            result = run_tool(LsTool(), str(self.root))
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Cannot read directory: denied")

    def test_directory_stat_failure_reports_missing_path(self) -> None:
        # exists 之后、stat 之前目录被删掉的竞态: 仍按路径不存在报.
        with (
            mock.patch("workspace.tools.ls.path_exists", return_value=True),
            mock.patch("workspace.tools.ls.os.stat", side_effect=OSError("boom")),
        ):
            result = run_tool(LsTool(), str(self.root))
        self.assertTrue(result.is_error)
        self.assertTrue(result_text(result).startswith("Path not found: "))

    def test_entry_stat_failure_is_skipped(self) -> None:
        self.write("a.txt", "x")
        self.write("b.txt", "x")
        real_stat = os.stat

        def fake_stat(path: object, *, follow_symlinks: bool = True) -> os.stat_result:
            del follow_symlinks
            if str(path).endswith("b.txt"):
                raise OSError("stat failed")
            return real_stat(str(path))

        with mock.patch("workspace.tools.ls.os.stat", side_effect=fake_stat):
            result = run_tool(LsTool(), str(self.root))
        self.assertEqual(result_text(result), "a.txt")

    def test_byte_limit_notice(self) -> None:
        # 300 个 175 字的名字, 拼起来超过 50KB 的字节上限.
        for index in range(300):
            self.write(f"{index:04d}" + "y" * 171, "")
        result = run_tool(LsTool(), str(self.root))
        self.assertIn("50.0KB limit reached", result_text(result))
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertTrue(structured["truncated"])

    def test_contract_fields(self) -> None:
        tool = LsTool()
        self.assertEqual(tool.name, "ls")
        self.assertEqual(tool.label, "ls")
        self.assertTrue(tool.read_only)
        self.assertEqual(tool.category, "read")
        self.assertEqual(tool.execution_mode, "parallel")
        self.assertEqual(tool.prompt_snippet, "List directory contents")
        self.assertIsNone(tool.prompt_guidelines)
        self.assertIsNotNone(tool.output_schema)
        self.assertEqual(tool.parameters.required, ())
        self.assertEqual(tool.prepare_arguments({"path": "."}), {"path": "."})
        with self.assertRaises(ValueError):
            tool.prepare_arguments("nope")


class FindToolTest(TreeTest):
    def test_basename_pattern_matches_any_depth(self) -> None:
        self.write("a.txt", "x")
        self.write("nested/c.txt", "x")
        self.write("nested/skip.md", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.txt")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "\n".join(["a.txt", "nested/c.txt"]))

    def test_path_pattern_is_anchored_at_search_dir(self) -> None:
        self.write("src/a.ts", "x")
        self.write("pkg/src/b.ts", "x")
        anchored = run_tool(FindTool(), str(self.root), pattern="src/*.ts")
        self.assertEqual(result_text(anchored), "src/a.ts")
        both = run_tool(FindTool(), str(self.root), pattern="**/src/*.ts")
        self.assertEqual(result_text(both), "\n".join(["pkg/src/b.ts", "src/a.ts"]))

    def test_leading_dot_slash(self) -> None:
        self.write("src/a.py", "x")
        result = run_tool(FindTool(), str(self.root), pattern="./src/*.py")
        self.assertEqual(result_text(result), "src/a.py")

    def test_results_are_relative_to_cwd(self) -> None:
        self.write("nested/c.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.txt", path="nested")
        self.assertEqual(result_text(result), "nested/c.txt")

    def test_double_star_matches_nested(self) -> None:
        self.write("a/deep/x.py", "x")
        result = run_tool(FindTool(), str(self.root), pattern="**/*.py")
        self.assertEqual(result_text(result), "a/deep/x.py")

    def test_smart_case_matches_uppercase(self) -> None:
        self.write("UPPER.TXT", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.txt")
        self.assertEqual(result_text(result), "UPPER.TXT")

    def test_gitignore_hides_files(self) -> None:
        self.write(".gitignore", "*.log\n")
        self.write("x.log", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.log")
        self.assertEqual(result_text(result), "No files found matching pattern")

    def test_negation_keeps_file(self) -> None:
        self.write(".gitignore", "*.log\n!keep.log\n")
        self.write("a.log", "x")
        self.write("keep.log", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.log")
        self.assertEqual(result_text(result), "keep.log")

    def test_directory_only_rule_does_not_hide_files(self) -> None:
        self.write(".gitignore", "build/\n")
        self.write("build/keep.txt", "x")
        self.write("build.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.txt")
        self.assertEqual(result_text(result), "build.txt")

    def test_nested_gitignore_scoped_to_its_subtree(self) -> None:
        self.write("a/.gitignore", "ignored.txt\n")
        self.write("a/ignored.txt", "x")
        self.write("a/kept.txt", "x")
        self.write("b/ignored.txt", "x")
        self.write("b/kept.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="**/*.txt")
        self.assertEqual(
            result_text(result),
            "\n".join(["a/kept.txt", "b/ignored.txt", "b/kept.txt"]),
        )

    def test_deeper_nested_gitignore(self) -> None:
        self.write("a/.gitignore", "ignored.txt\n")
        self.write("a/deep/.gitignore", "secret.txt\n")
        self.write("a/ignored.txt", "x")
        self.write("a/kept.txt", "x")
        self.write("a/deep/ignored.txt", "x")
        self.write("a/deep/secret.txt", "x")
        self.write("a/deep/kept.txt", "x")
        self.write("b/ignored.txt", "x")
        self.write("b/kept.txt", "x")
        self.write("root.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="**/*.txt")
        self.assertEqual(
            result_text(result),
            "\n".join(
                [
                    "a/deep/kept.txt",
                    "a/kept.txt",
                    "b/ignored.txt",
                    "b/kept.txt",
                    "root.txt",
                ]
            ),
        )

    def test_git_directory_is_always_skipped(self) -> None:
        self.write(".git/objects/obj.py", "x")
        self.write("src/x.py", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.py")
        self.assertEqual(result_text(result), "src/x.py")

    def test_limit_notice(self) -> None:
        for index in range(1, 4):
            self.write(f"a{index}.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.txt", limit=2)
        self.assertEqual(
            result_text(result),
            "a1.txt\na2.txt\n\n[2 results limit reached. Use limit=4 for more, or refine pattern]",
        )
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertEqual(structured["matches"], 2)

    def test_no_match_message(self) -> None:
        self.write("a.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*.py")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "No files found matching pattern")

    def test_missing_path(self) -> None:
        result = run_tool(FindTool(), str(self.root), pattern="*", path="nope")
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), f"Path not found: {self.root / 'nope'}")

    def test_not_a_directory(self) -> None:
        self.write("a.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*", path="a.txt")
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), f"Not a directory: {self.root / 'a.txt'}")

    def test_abort_during_walk(self) -> None:
        self.write("a.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*", signal=AbortAfterFirstCheck())
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_abort_before_walk(self) -> None:
        self.write("a.txt", "x")
        result = run_tool(FindTool(), str(self.root), pattern="*", signal=Abort(aborted=True))
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_invalid_glob_is_a_result_not_an_exception(self) -> None:
        # 非法的字符类区间会撞正则编译错误, 必须收成结构化错误结果而不是抛给循环.
        result = run_tool(FindTool(), str(self.root), pattern="[z-a]")
        self.assertTrue(result.is_error)
        self.assertTrue(result_text(result).startswith("Invalid pattern: "))

    def test_non_finite_limit(self) -> None:
        result = run_tool(FindTool(), str(self.root), pattern="*", limit=float("inf"))
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "limit 必须是有限数字")

    def test_byte_limit_notice(self) -> None:
        # 450 个 118 字的名字, 拼起来超过 50KB 的字节上限.
        for index in range(450):
            self.write(f"{index:04d}" + "x" * 110 + ".txt", "")
        result = run_tool(FindTool(), str(self.root), pattern="*.txt")
        self.assertIn("50.0KB limit reached", result_text(result))
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertTrue(structured["truncated"])

    def test_bad_arguments(self) -> None:
        self.assertEqual(
            result_text(run_tool(FindTool(), str(self.root), pattern="")),
            "pattern 必须是非空字符串",
        )
        self.assertEqual(
            result_text(run_tool(FindTool(), str(self.root), pattern=5)),
            "pattern 必须是非空字符串",
        )
        self.assertEqual(
            result_text(run_tool(FindTool(), str(self.root), pattern="*", path=5)),
            "path 必须是字符串",
        )
        self.assertEqual(
            result_text(run_tool(FindTool(), str(self.root), pattern="*", limit="x")),
            "limit 必须是数字",
        )

    def test_cross_drive_relative_path_falls_back_to_absolute(self) -> None:
        with mock.patch("workspace.tools.find.os.path.relpath", side_effect=ValueError("盘符不同")):
            self.assertEqual(relative_display_path("D:/x/a.txt", "C:/y"), "D:/x/a.txt")

    def test_contract_fields(self) -> None:
        tool = FindTool()
        self.assertEqual(tool.name, "find")
        self.assertTrue(tool.read_only)
        self.assertEqual(tool.category, "read")
        self.assertEqual(tool.execution_mode, "parallel")
        self.assertEqual(tool.prompt_snippet, "Find files by glob pattern (respects .gitignore)")
        self.assertIsNone(tool.prompt_guidelines)
        self.assertIsNotNone(tool.output_schema)
        self.assertEqual(tool.parameters.required, ("pattern",))
        self.assertEqual(tool.prepare_arguments({"pattern": "*"}), {"pattern": "*"})
        with self.assertRaises(ValueError):
            tool.prepare_arguments([])


class GrepToolTest(TreeTest):
    def test_match_line_format(self) -> None:
        self.write("a.txt", "alpha\nbeta\ngamma\n")
        result = run_tool(GrepTool(), str(self.root), pattern="beta")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "a.txt:2: beta")

    def test_anchors_match_inner_lines(self) -> None:
        self.write("a.txt", "alpha\nbeta\ngamma\n")
        start = run_tool(GrepTool(), str(self.root), pattern="^beta")
        self.assertEqual(result_text(start), "a.txt:2: beta")
        end = run_tool(GrepTool(), str(self.root), pattern="beta$")
        self.assertEqual(result_text(end), "a.txt:2: beta")

    def test_crlf_line_still_matches_end_anchor(self) -> None:
        self.write_bytes("a.txt", b"alpha\r\nbeta\r\n")
        result = run_tool(GrepTool(), str(self.root), pattern="beta$")
        self.assertEqual(result_text(result), "a.txt:2: beta")

    def test_backslash_a_matches_each_line(self) -> None:
        self.write("a.txt", "alpha\nbeta\n")
        result = run_tool(GrepTool(), str(self.root), pattern=r"\Abeta")
        self.assertEqual(result_text(result), "a.txt:2: beta")

    def test_nested_path_is_relative_to_cwd(self) -> None:
        self.write("nested/c.txt", "alpha\nbeta\nhit here\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit")
        self.assertEqual(result_text(result), "nested/c.txt:3: hit here")

    def test_file_search_uses_basename(self) -> None:
        self.write("nested/c.txt", "alpha\nbeta\nhit here\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", path="nested/c.txt")
        self.assertEqual(result_text(result), "c.txt:3: hit here")

    def test_literal_branch(self) -> None:
        self.write("f.txt", "axb\na.b\n")
        literal = run_tool(GrepTool(), str(self.root), pattern="a.b", literal=True)
        self.assertEqual(result_text(literal), "f.txt:2: a.b")
        regex = run_tool(GrepTool(), str(self.root), pattern="a.b")
        self.assertEqual(result_text(regex), "f.txt:1: axb\nf.txt:2: a.b")

    def test_ignore_case_branch(self) -> None:
        self.write("f.txt", "Alpha\n")
        default = run_tool(GrepTool(), str(self.root), pattern="alpha")
        self.assertEqual(result_text(default), "No matches found")
        result = run_tool(GrepTool(), str(self.root), pattern="alpha", ignoreCase=True)
        self.assertEqual(result_text(result), "f.txt:1: Alpha")

    def test_context_lines_use_dash_delimiters(self) -> None:
        self.write("f.txt", "one\ntwo\nhit\nfour\nfive\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", context=1)
        self.assertEqual(
            result_text(result),
            "\n".join(["f.txt-2- two", "f.txt:3: hit", "f.txt-4- four"]),
        )

    def test_context_windows_merge_and_mark_matches(self) -> None:
        self.write("f.txt", "hit1\nx\nhit2\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", context=1)
        self.assertEqual(
            result_text(result),
            "\n".join(["f.txt:1: hit1", "f.txt-2- x", "f.txt:3: hit2"]),
        )

    def test_context_at_file_end(self) -> None:
        self.write("f.txt", "a\nb\nhit")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", context=1)
        self.assertEqual(result_text(result), "\n".join(["f.txt-2- b", "f.txt:3: hit"]))

    def test_limit_notice(self) -> None:
        self.write("a.txt", "hit\nhit\nhit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", limit=2)
        self.assertEqual(
            result_text(result),
            "a.txt:1: hit\na.txt:2: hit\n\n"
            "[2 matches limit reached. Use limit=4 for more, or refine pattern]",
        )
        details = result.details
        assert isinstance(details, dict)
        self.assertEqual(details["matchLimitReached"], 2)

    def test_limit_across_files(self) -> None:
        self.write("a.txt", "hit\n")
        self.write("b.txt", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", limit=1)
        self.assertEqual(
            result_text(result),
            "a.txt:1: hit\n\n[1 matches limit reached. Use limit=2 for more, or refine pattern]",
        )

    def test_exactly_at_limit_has_no_notice(self) -> None:
        self.write("a.txt", "hit\nhit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", limit=2)
        self.assertEqual(result_text(result), "a.txt:1: hit\na.txt:2: hit")

    def test_no_match_message(self) -> None:
        self.write("a.txt", "nothing here\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "No matches found")

    def test_gitignore_is_respected(self) -> None:
        self.write(".gitignore", "*.log\n")
        self.write("a.log", "hit\n")
        self.write("b.txt", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit")
        self.assertEqual(result_text(result), "b.txt:1: hit")

    def test_glob_filter(self) -> None:
        self.write("a.py", "hit\n")
        self.write("b.ts", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", glob="*.py")
        self.assertEqual(result_text(result), "a.py:1: hit")

    def test_binary_file_is_skipped(self) -> None:
        self.write_bytes("b.bin", b"hit\x00more\n")
        self.write("a.txt", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit")
        self.assertEqual(result_text(result), "a.txt:1: hit")
        self.assertEqual(
            result_text(run_tool(GrepTool(), str(self.root), pattern="hit", path="b.bin")),
            "No matches found",
        )

    def test_invalid_regex(self) -> None:
        self.write("a.txt", "x\n")
        result = run_tool(GrepTool(), str(self.root), pattern="(")
        self.assertTrue(result.is_error)
        self.assertTrue(result_text(result).startswith("Invalid pattern: "))

    def test_invalid_glob_is_a_result_not_an_exception(self) -> None:
        self.write("a.txt", "x\n")
        result = run_tool(GrepTool(), str(self.root), pattern="x", glob="[z-a]")
        self.assertTrue(result.is_error)
        self.assertTrue(result_text(result).startswith("Invalid pattern: "))

    def test_missing_path(self) -> None:
        result = run_tool(GrepTool(), str(self.root), pattern="x", path="nope")
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), f"Path not found: {self.root / 'nope'}")

    def test_progress_during_blocked_read(self) -> None:
        self.write("a.ts", "hit\n")
        self.write("b.ts", "miss\n")
        release = threading.Event()
        read = Path.read_bytes

        def blocked(path: Path) -> bytes:
            if path.name == "b.ts":
                release.wait(5)
            return read(path)

        async def scenario() -> None:
            loop = asyncio.get_running_loop()
            updates: list[str] = []

            def update(result: ToolResult) -> None:
                self.assertIs(asyncio.get_running_loop(), loop)
                text = result_text(result)
                updates.append(text)
                if "命中 1 行" in text:
                    release.set()

            ctx = ToolContext(cwd=str(self.root), signal=Abort(), on_update=update)
            result = await GrepTool().execute("id", {"pattern": "hit"}, ctx)
            self.assertTrue(release.is_set())
            self.assertTrue(any("已读取 1 个文本文件, 命中 1 行" in text for text in updates))
            self.assertEqual(result_text(result), "a.ts:1: hit")
            count = len(updates)
            await asyncio.sleep(0.03)
            self.assertEqual(len(updates), count)

        with (
            mock.patch.object(Path, "read_bytes", blocked),
            mock.patch("workspace.tools.grep._PROGRESS_INTERVAL", 0.01),
        ):
            asyncio.run(scenario())

    def test_configured_grep_timeout_explains_incomplete_results(self) -> None:
        self.write("a.ts", "hit")
        release = threading.Event()

        async def scenario() -> None:
            ctx = ToolContext(cwd=str(self.root), signal=Abort())
            manager = JobManager(JobPolicy(timeouts={"grep": 0.01}))
            try:
                with self.assertRaisesRegex(TimeoutError, r"0\.01 秒.*结果不完整.*path.*glob"):
                    await manager.execute(GrepTool(), "id", {"pattern": "hit"}, ctx)
            finally:
                release.set()

        with mock.patch.object(Path, "read_bytes", side_effect=lambda: release.wait(5) and b"hit"):
            asyncio.run(scenario())

    def test_prefetch_keeps_order_ignore_context_and_limit(self) -> None:
        self.write(".gitignore", "*.tmp.ts\n!keep.tmp.ts\n")
        self.write("a.ts", "miss")
        self.write("b.tmp.ts", "hit")
        self.write("c.js", "hit")
        self.write("d.ts", "before\nhit\nafter")
        self.write("keep.tmp.ts", "hit")
        self.write("z.ts", "hit")
        with mock.patch("workspace.tools.grep._SLOW_READ_SECONDS", 0):
            result = run_tool(
                GrepTool(), str(self.root), pattern="hit", glob="*.ts", context=1, limit=2
            )
        self.assertEqual(
            result_text(result).split("\n\n")[0],
            "d.ts-1- before\nd.ts:2: hit\nd.ts-3- after\nkeep.tmp.ts:1: hit",
        )
        self.assertIn("2 matches limit reached", result_text(result))

    def test_abort_during_search(self) -> None:
        self.write("a.txt", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", signal=AbortAfterFirstCheck())
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_abort_before_search(self) -> None:
        self.write("a.txt", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", signal=Abort(aborted=True))
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_limit_notice_after_quiet_file(self) -> None:
        # 到 limit 后先扫过没有命中的文件, 再遇到一条命中才敢报截断.
        self.write("a.txt", "hit\n")
        self.write("b.txt", "nothing\n")
        self.write("c.txt", "hit\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", limit=1)
        self.assertEqual(
            result_text(result),
            "a.txt:1: hit\n\n[1 matches limit reached. Use limit=2 for more, or refine pattern]",
        )

    def test_unreadable_file_is_skipped(self) -> None:
        self.write("a.txt", "hit\n")
        with mock.patch(
            "workspace.tools.grep.Path.read_bytes", side_effect=PermissionError("denied")
        ):
            result = run_tool(GrepTool(), str(self.root), pattern="hit")
        self.assertEqual(result_text(result), "No matches found")

    def test_path_neither_file_nor_directory(self) -> None:
        with (
            mock.patch("workspace.tools.grep.os.path.exists", return_value=True),
            mock.patch("workspace.tools.grep.os.path.isdir", return_value=False),
            mock.patch("workspace.tools.grep.os.path.isfile", return_value=False),
        ):
            result = run_tool(GrepTool(), str(self.root), pattern="x", path="device")
        self.assertTrue(result.is_error)
        self.assertTrue(result_text(result).startswith("Not a file or directory: "))

    def test_long_lines_are_truncated(self) -> None:
        self.write("a.txt", "hit" + "x" * 600 + "\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit")
        text = result_text(result)
        self.assertIn("... [truncated]", text)
        self.assertIn(
            f"Some lines truncated to {GREP_MAX_LINE_LENGTH} chars. "
            "Use read tool to see full lines",
            text,
        )
        line = text.split("\n\n[")[0]
        expected_length = len("a.txt:1: ") + GREP_MAX_LINE_LENGTH + len("... [truncated]")
        self.assertEqual(len(line), expected_length)

    def test_byte_limit_notice(self) -> None:
        self.write("big.txt", "\n".join("hit" + "x" * 300 for _ in range(200)) + "\n")
        result = run_tool(GrepTool(), str(self.root), pattern="hit", limit=200)
        text = result_text(result)
        self.assertIn("50.0KB limit reached", text)
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertTrue(structured["truncated"])

    def test_bad_arguments(self) -> None:
        cases: tuple[tuple[dict[str, JsonValue], str], ...] = (
            ({"pattern": ""}, "pattern 必须是非空字符串"),
            ({"pattern": 5}, "pattern 必须是非空字符串"),
            ({"pattern": "x", "path": 5}, "path 必须是字符串"),
            ({"pattern": "x", "glob": 5}, "glob 必须是字符串"),
            ({"pattern": "x", "ignoreCase": "yes"}, "ignoreCase 必须是布尔值"),
            ({"pattern": "x", "literal": 1}, "literal 必须是布尔值"),
            ({"pattern": "x", "context": "1"}, "context 必须是数字"),
            ({"pattern": "x", "limit": "x"}, "limit 必须是数字"),
            ({"pattern": "x", "limit": float("inf")}, "limit 必须是有限数字"),
            ({"pattern": "x", "context": float("inf")}, "context 必须是有限数字"),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                result = run_tool_args(GrepTool(), str(self.root), args)
                self.assertTrue(result.is_error)
                self.assertEqual(result_text(result), expected)

    def test_contract_fields(self) -> None:
        tool = GrepTool()
        self.assertEqual(tool.name, "grep")
        self.assertTrue(tool.read_only)
        self.assertEqual(tool.category, "read")
        self.assertEqual(tool.execution_mode, "parallel")
        self.assertEqual(
            tool.prompt_snippet,
            "Search file contents (respects .gitignore)",
        )
        self.assertIsNone(tool.prompt_guidelines)
        self.assertIsNotNone(tool.output_schema)
        self.assertEqual(tool.parameters.required, ("pattern",))
        self.assertEqual(tool.prepare_arguments({"pattern": "x"}), {"pattern": "x"})
        with self.assertRaises(ValueError):
            tool.prepare_arguments("nope")


class TruncateLineTest(unittest.TestCase):
    def test_short_line_untouched(self) -> None:
        self.assertEqual(truncate_line("abc"), ("abc", False))

    def test_long_line_gets_suffix(self) -> None:
        text, truncated = truncate_line("a" * 600)
        self.assertTrue(truncated)
        self.assertEqual(text, "a" * GREP_MAX_LINE_LENGTH + "... [truncated]")


if __name__ == "__main__":
    unittest.main()
