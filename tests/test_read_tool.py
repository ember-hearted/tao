"""read 工具自检. 期望值按 pi 的 read.ts 行为推导.

重点: 输出不带行号; 截断按行或字节先到者; 结果末尾带续读提示;
第一行单独超限时给 bash 兜底; 图片走内容块; 流式与整文件两条路径结果一致;
契约字段 structured_content 与执行方式。
"""

from __future__ import annotations

import asyncio
import os
import unittest
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from ai.message import ImageContent, JsonValue, TextContent
from ai.tool import ToolContext, ToolResult
from workspace.tools.read import (
    MAX_IMAGE_BYTES,
    ReadOperations,
    ReadTool,
    _select_from_buffer,
    _select_from_stream,
    _ToolFailure,
)
from workspace.tools.truncate import DEFAULT_MAX_BYTES


class Abort:
    def __init__(self, aborted: bool = False) -> None:
        self.aborted = aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def result_images(result: ToolResult) -> list[ImageContent]:
    return [block for block in result.content if isinstance(block, ImageContent)]


def run_tool(
    tool: ReadTool,
    cwd: str,
    *,
    aborted: bool = False,
    **args: JsonValue,
) -> ToolResult:
    context = ToolContext(cwd=cwd, signal=Abort(aborted))
    return asyncio.run(tool.execute("call-read", dict(args), context))


class ReadToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = ReadTool()
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        # 用字节写, 避免 Windows 文本模式把 \n 换成 \r\n.
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_plain_text_has_no_line_numbers(self) -> None:
        self.write("a.txt", "alpha\nbeta\ngamma\n")
        result = run_tool(self.tool, str(self.root), path="a.txt")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "alpha\nbeta\ngamma\n")
        self.assertNotIn("\t", result_text(result))
        self.assertIsNone(result.details)

    def test_reject_invalid_window(self) -> None:
        (self.root / "a.txt").write_bytes(b"line")
        for name in ("limit", "offset"):
            for value in (0, -1, 1.5):
                result = (
                    run_tool(self.tool, str(self.root), path="a.txt", offset=value)
                    if name == "offset"
                    else run_tool(self.tool, str(self.root), path="a.txt", limit=value)
                )
                self.assertTrue(result.is_error)

    def test_user_limit_appends_continue_notice(self) -> None:
        self.write("b.txt", "\n".join(f"line{i}" for i in range(1, 11)) + "\n")
        result = run_tool(self.tool, str(self.root), path="b.txt", offset=3, limit=2)
        text = result_text(result)
        self.assertFalse(result.is_error)
        self.assertTrue(text.startswith("line3\nline4"))
        self.assertIn("[7 more lines in file. Use offset=5 to continue.]", text)

    def test_line_truncation_appends_notice(self) -> None:
        self.write("big.txt", "\n".join(f"row{i}" for i in range(1, 2501)) + "\n")
        result = run_tool(self.tool, str(self.root), path="big.txt")
        text = result_text(result)
        self.assertFalse(result.is_error)
        lines = text.split("\n")
        self.assertIn("[Showing lines 1-2000 of 2501. Use offset=2001 to continue.]", text)
        self.assertEqual(text.count("\n"), 2001)
        self.assertEqual(lines[0], "row1")
        self.assertIsNotNone(result.details)

    def test_byte_truncation_wins_over_lines(self) -> None:
        self.write("wide.txt", "\n".join("x" * 1000 for _ in range(60)) + "\n")
        result = run_tool(self.tool, str(self.root), path="wide.txt")
        text = result_text(result)
        self.assertFalse(result.is_error)
        self.assertIn("(50.0KB limit)", text)
        body = text.split("\n\n[Showing")[0]
        self.assertEqual(len(body.split("\n")), 51)
        self.assertIn("Use offset=52 to continue.", text)

    def test_first_line_too_long_gives_bash_hint(self) -> None:
        self.write("one.txt", "y" * (DEFAULT_MAX_BYTES + 100))
        result = run_tool(self.tool, str(self.root), path="one.txt")
        text = result_text(result)
        self.assertFalse(result.is_error)
        self.assertIn("[Line 1 is 50.1KB, exceeds 50.0KB limit. Use bash:", text)
        self.assertIn("head -c 51200]", text)
        self.assertEqual(text.count("\n"), 0)

    def test_offset_beyond_end(self) -> None:
        self.write("c.txt", "only\n")
        result = run_tool(self.tool, str(self.root), path="c.txt", offset=10)
        self.assertTrue(result.is_error)
        self.assertEqual(
            result_text(result),
            "Offset 10 is beyond end of file (2 lines total)",
        )

    def test_missing_file(self) -> None:
        result = run_tool(self.tool, str(self.root), path="nope.txt")
        self.assertTrue(result.is_error)
        self.assertIn("读不了", result_text(result))

    def test_directory_fails(self) -> None:
        (self.root / "sub").mkdir()
        result = run_tool(self.tool, str(self.root), path="sub")
        self.assertTrue(result.is_error)

    def test_at_prefix_is_stripped(self) -> None:
        self.write("d.txt", "ok\n")
        result = run_tool(self.tool, str(self.root), path="@d.txt")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "ok\n")

    def test_abort_before_read(self) -> None:
        self.write("e.txt", "x\n")
        result = run_tool(self.tool, str(self.root), path="e.txt", aborted=True)
        self.assertTrue(result.is_error)
        self.assertEqual(result_text(result), "Operation aborted")

    def test_empty_file(self) -> None:
        self.write("empty.txt", "")
        result = run_tool(self.tool, str(self.root), path="empty.txt")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "")

    def test_image_returns_content_block(self) -> None:
        path = self.root / "pic.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        result = run_tool(self.tool, str(self.root), path="pic.png")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "Read image file [image/png]")
        images = result_images(result)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].mime_type, "image/png")
        self.assertTrue(images[0].data)

    def test_image_over_limit_is_not_attached(self) -> None:
        path = self.root / "huge.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_IMAGE_BYTES + 1))
        result = run_tool(self.tool, str(self.root), path="huge.png")
        self.assertFalse(result.is_error)
        self.assertEqual(result_images(result), [])
        self.assertIn("未附加", result_text(result))

    def test_structured_content_and_contract_fields(self) -> None:
        self.write("s.txt", "one\ntwo\n")
        result = run_tool(self.tool, str(self.root), path="s.txt")
        structured = result.structured_content
        assert isinstance(structured, dict)
        self.assertEqual(structured["line_count"], 3)
        self.assertFalse(structured["truncated"])
        self.assertIn("duration_ms", structured)
        duration = result.duration_ms
        assert duration is not None
        self.assertGreaterEqual(duration, 0)
        self.assertTrue(str(structured["path"]).endswith("s.txt"))
        self.assertEqual(self.tool.execution_mode, "parallel")
        self.assertTrue(self.tool.prompt_guidelines)
        self.assertIsNotNone(self.tool.output_schema)
        self.assertEqual(self.tool.prepare_arguments({"path": "s.txt"}), {"path": "s.txt"})

    def test_stream_and_buffer_agree(self) -> None:
        content = "\n".join(f"l{i}" for i in range(1, 201)) + "\n"
        self.write("both.txt", content)
        data = content.encode("utf-8")
        for offset, limit in ((None, None), (5, 10), (190, 100), (1, 0)):
            start = 0.0 if offset is None else max(0.0, offset - 1)
            streamed = _select_from_stream(
                iter([data[i : i + 7] for i in range(0, len(data), 7)]),
                start,
                limit,
                Abort(),
            )
            buffered = _select_from_buffer(data, start, limit)
            self.assertEqual(streamed.truncation.content, buffered.truncation.content)
            self.assertEqual(streamed.total_file_lines, buffered.total_file_lines)

    def test_abort_inside_stream(self) -> None:
        with self.assertRaises(_ToolFailure):
            _select_from_stream(
                iter([b"a\n"]),
                0.0,
                None,
                Abort(aborted=True),
            )

    def test_custom_operations_replace_io(self) -> None:
        calls: list[str] = []

        def read_file(path: str) -> bytes:
            calls.append(path)
            return b"remote\n"

        ops = ReadOperations(read_file=read_file, access=lambda path: None)
        tool = ReadTool(operations=ops)
        result = run_tool(tool, str(self.root), path="remote.txt")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "remote\n")
        self.assertEqual(len(calls), 1)


class TruncateTest(unittest.TestCase):
    def test_no_truncation(self) -> None:
        from workspace.tools.truncate import truncate_head

        result = truncate_head("a\nb\nc\n")
        self.assertFalse(result.truncated)
        self.assertEqual(result.total_lines, 3)
        self.assertEqual(result.content, "a\nb\nc\n")

    def test_line_limit(self) -> None:
        from workspace.tools.truncate import truncate_head

        result = truncate_head("\n".join(["x"] * 5), max_lines=2)
        self.assertTrue(result.truncated)
        self.assertEqual(result.truncated_by, "lines")
        self.assertEqual(result.output_lines, 2)
        self.assertEqual(result.content, "x\nx")

    def test_byte_limit_and_first_line(self) -> None:
        from workspace.tools.truncate import truncate_head

        result = truncate_head("x" * 100, max_bytes=50)
        self.assertTrue(result.first_line_exceeds_limit)
        self.assertEqual(result.content, "")
        self.assertEqual(result.truncated_by, "bytes")

    def test_multibyte_bytes_counted(self) -> None:
        from workspace.tools.truncate import truncate_head

        result = truncate_head("中" * 100, max_bytes=250)
        self.assertEqual(result.total_bytes, 300)
        self.assertTrue(result.first_line_exceeds_limit)

    def test_tail_bytes_utf8_boundary(self) -> None:
        from workspace.tools.truncate import _tail_bytes

        self.assertEqual(_tail_bytes("中", 5), "中")
        self.assertEqual(_tail_bytes("中", 2), "")
        self.assertEqual(_tail_bytes("a中", 3), "中")

    def test_tail_truncation_line_partial(self) -> None:
        from workspace.tools.truncate import truncate_tail

        result = truncate_tail("a\n" + "x" * 100, max_lines=10, max_bytes=60)
        self.assertTrue(result.truncated)
        self.assertEqual(result.truncated_by, "bytes")
        self.assertTrue(result.last_line_partial)
        self.assertEqual(result.output_lines, 1)

    def test_tail_truncation_kept_bytes_boundary(self) -> None:
        from workspace.tools.truncate import truncate_tail

        result = truncate_tail("x" * 100 + "\nshort", max_lines=10, max_bytes=60)
        self.assertTrue(result.truncated)
        self.assertEqual(result.truncated_by, "bytes")
        self.assertEqual(result.content, "short")
        self.assertFalse(result.last_line_partial)

    def test_empty_content(self) -> None:
        from workspace.tools.truncate import truncate_head, truncate_tail

        head = truncate_head("")
        tail = truncate_tail("")
        self.assertFalse(head.truncated)
        self.assertEqual(head.content, "")
        self.assertFalse(tail.truncated)
        self.assertEqual(tail.content, "")

    def test_exactly_at_limit(self) -> None:
        from workspace.tools.truncate import truncate_head, truncate_tail

        head = truncate_head("a\nb\n", max_lines=2, max_bytes=4)
        tail = truncate_tail("a\nb\n", max_lines=2, max_bytes=4)
        self.assertFalse(head.truncated)
        self.assertFalse(tail.truncated)
        self.assertEqual(head.content, "a\nb\n")
        self.assertEqual(tail.content, "a\nb\n")

    def test_format_size(self) -> None:
        from workspace.tools.truncate import format_size

        self.assertEqual(format_size(12), "12B")
        self.assertEqual(format_size(51200), "50.0KB")
        self.assertEqual(format_size(2 * 1024 * 1024), "2.0MB")


class PathsTest(unittest.TestCase):
    def test_at_prefix_and_unicode_space(self) -> None:
        from workspace.tools.paths import resolve_to_cwd

        resolved = resolve_to_cwd("@a\u00a0b.txt", "C:/base")
        self.assertTrue(resolved.endswith("a b.txt"))
        self.assertNotIn("@", resolved)

    def test_tilde_expansion(self) -> None:
        from workspace.tools.paths import normalize_path

        resolved = normalize_path("~/x", home_dir="C:/home/me")
        self.assertTrue(resolved.endswith("x"))
        self.assertIn("me", resolved)

    def test_windows_shell_path(self) -> None:
        from workspace.tools.paths import normalize_windows_shell_path

        self.assertEqual(normalize_windows_shell_path("/c/src/a.py"), "C:\\src\\a.py")

    def test_file_url(self) -> None:
        from workspace.tools.paths import normalize_path

        self.assertTrue(normalize_path("file:///C:/x/a%20b.txt").endswith("a b.txt"))

    def test_windows_shell_path_non_match(self) -> None:
        from workspace.tools.paths import normalize_windows_shell_path

        self.assertEqual(normalize_windows_shell_path("/not-a-drive"), "/not-a-drive")

    def test_tilde_root(self) -> None:
        from workspace.tools.paths import normalize_path

        self.assertEqual(normalize_path("~", home_dir="C:/home/me"), "C:/home/me")

    def test_resolve_absolute_path(self) -> None:
        from workspace.tools.paths import resolve_path

        resolved = resolve_path("C:/abs/x.txt", "C:/base")
        if os.name == "nt":
            self.assertEqual(resolved, os.path.normpath("C:/abs/x.txt"))
        else:
            # 盘符路径在 POSIX 上不是绝对路径, 会接到 base 后面.
            self.assertEqual(resolved, os.path.normpath("C:/base/C:/abs/x.txt"))

    def test_expand_path_file_url(self) -> None:
        from workspace.tools.paths import expand_path

        self.assertTrue(expand_path("file:///C:/x/a%20b.txt").endswith("a b.txt"))

    def test_resolve_dotdot_relative(self) -> None:
        from workspace.tools.paths import resolve_to_cwd

        resolved = resolve_to_cwd("a/../b.txt", "C:/base")
        self.assertEqual(resolved, os.path.normpath("C:/base/b.txt"))

    def test_resolve_read_path_variant_exists(self) -> None:
        from workspace.tools.paths import resolve_read_path

        with TemporaryDirectory() as root:
            target = Path(root) / "x\u2019.txt"
            target.write_bytes(b"ok")
            self.assertEqual(resolve_read_path("x'.txt", root), str(target))


if __name__ == "__main__":
    unittest.main()
