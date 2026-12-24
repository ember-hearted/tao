"""grep 工具. 行为移植自 pi 的 tools/grep.ts.

pi 的实现调外部 ripgrep; 这里用 Python 的 re 在文件内容上自己搜:
- 命中行输出 `file:line: 文本`; context 行输出 `file-line- 文本`, 与 pi 从
  rg 的 JSON 事件渲染出来的形态一致; 相邻命中窗口重叠时合并, 不插 `--` 分隔.
- context 给命中前后各 N 行; literal 为真按普通字符串匹配; ignoreCase 忽略大小写.
- 尊重 .gitignore(含嵌套与取反), glob 过滤复用 find 的匹配, 二进制文件跳过.
- 超过 limit 条命中或 50KB 先到者截断, 超长行截到 500 字符, 末尾给提示.

与 pi 的差异(其余见 ignore.py 与 find.py 文档):
- 路径按 cwd 相对而不是相对搜索目录; 搜索单个文件时只给文件名(与 pi 一致).
- 命中行文本里的路径分隔符与行分隔沿用我们的渲染, 不产生 rg 的 `--` 组间分隔线.
- 二进制判定是"前 8KB 里有 NUL 字节", 比 rg 的启发式简单, 也不给
  "binary file matches" 之类汇总.
- 非法正则给 `Invalid pattern: ...`, 不是 rg 的 `regex parse error: ...`.
- glob 里的 `!` 取反语法不支持; 单文件搜索时 glob 不参与过滤.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Literal, cast

from ai.message import JsonValue
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)

from .file_io import run_file_operation
from .find import compile_search_glob, relative_display_path
from .ignore import WalkAborted, check_abort, iter_files
from .paths import resolve_to_cwd
from .truncate import (
    DEFAULT_MAX_BYTES,
    GREP_MAX_LINE_LENGTH,
    MAX_LINES_UNLIMITED,
    format_size,
    truncate_head,
    truncate_line,
)

DEFAULT_LIMIT = 100
_BINARY_SNIFF_BYTES = 8192


_PROGRESS_INTERVAL = 1.0
_SLOW_READ_SECONDS = 0.005 if os.name == "nt" else math.inf
_READ_BATCH = 8


@dataclass(slots=True)
class _Progress:
    files: int = 0
    matches: int = 0


def _read(path: str) -> bytes | None:
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def _read_files(paths: Iterator[str], signal: object) -> Iterator[tuple[str, bytes | None]]:
    # Windows 首次打开小文件可能很慢。热缓存保持串行, 避免线程调度开销。
    for path in paths:
        check_abort(signal)
        start = time.monotonic()
        data = _read(path)
        slow = time.monotonic() - start >= _SLOW_READ_SECONDS
        yield path, data
        if slow:
            break
    else:
        return

    with ThreadPoolExecutor(max_workers=_READ_BATCH) as pool:
        while batch := list(islice(paths, _READ_BATCH)):
            check_abort(signal)
            # 大文件逐个读取, 避免同时保留多份大缓冲区。
            try:
                small = all(os.path.getsize(name) <= 1024 * 1024 for name in batch)
            except OSError:
                small = False
            reads = pool.map(_read, batch) if small else map(_read, batch)
            yield from zip(batch, reads, strict=True)


def _error(message: str) -> ToolResult:
    return make_result(message, is_error=True)


def _int_arg(args: Mapping[str, JsonValue], name: str) -> int | str | None:
    raw = args.get(name)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return f"{name} 必须是数字"
    if isinstance(raw, float) and not math.isfinite(raw):
        return f"{name} 必须是有限数字"
    return math.floor(raw)


def _split_lines(text: str) -> list[str]:
    """按 \\n 切行, 去掉行尾的 \\r, 并丢掉文末换行带来的空行."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


class GrepTool:
    """在文件内容里搜模式, 给带行号的可读结果."""

    name = "grep"
    timeout_seconds = 30.0
    timeout_hint = "搜索未完成, 结果不完整。请用 path 缩小目录范围或用 glob 限定文件类型后重试。"
    label = "grep"
    description = (
        "Prefer grep over shell grep or rg when searching file contents. "
        "Search file contents by pattern and return matching lines as file:line: text. "
        "Respects .gitignore. "
        f"Returns at most {DEFAULT_LIMIT} matches or {DEFAULT_MAX_BYTES // 1024}KB, "
        f"whichever comes first; long lines are truncated to {GREP_MAX_LINE_LENGTH} characters."
    )
    prompt_snippet: str | None = "Search file contents (respects .gitignore)"
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    category: ToolCategory = "read"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "matches": {"type": "number"},
            "truncated": {"type": "boolean"},
            "duration_ms": {"type": "number"},
        },
        "required": [],
    }
    parameters = JsonSchemaObject(
        properties={
            "pattern": {
                "type": "string",
                "description": "Search pattern, a regex or plain string",
            },
            "path": {
                "type": "string",
                "description": "Directory or file to search, defaults to the current directory",
            },
            "glob": {
                "type": "string",
                "description": "Restrict the search to files matching this glob, relative to "
                "path; without / it matches names at any depth",
            },
            "ignoreCase": {
                "type": "boolean",
                "description": "Ignore case, defaults to false",
            },
            "literal": {
                "type": "boolean",
                "description": "Treat the pattern as a plain string instead of a regex, "
                "defaults to false",
            },
            "context": {
                "type": "number",
                "description": "Number of context lines before and after each match, defaults to 0",
            },
            "limit": {
                "type": "number",
                "description": f"Maximum number of matches, defaults to {DEFAULT_LIMIT}",
            },
        },
        required=("pattern",),
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("grep 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        update = on_update or context.on_update
        if update is None:
            return await run_file_operation(self._grep, params, context)
        loop = asyncio.get_running_loop()
        progress = _Progress()

        def report() -> None:
            nonlocal timer
            if context.signal.aborted:
                return
            update(
                make_result(
                    f"grep 搜索中, 已读取 {progress.files} 个文本文件, 命中 {progress.matches} 行"
                )
            )
            timer = loop.call_later(_PROGRESS_INTERVAL, report)

        timer = loop.call_later(_PROGRESS_INTERVAL, report)
        try:
            return await run_file_operation(partial(self._grep, progress=progress), params, context)
        finally:
            timer.cancel()

    def _grep(
        self,
        params: dict[str, JsonValue],
        context: ToolContext,
        *,
        progress: _Progress | None = None,
    ) -> ToolResult:
        raw_pattern = params.get("pattern")
        if not isinstance(raw_pattern, str) or not raw_pattern:
            return _error("pattern 必须是非空字符串")
        raw_path = params.get("path")
        if raw_path is not None and not isinstance(raw_path, str):
            return _error("path 必须是字符串")
        raw_glob = params.get("glob")
        if raw_glob is not None and not isinstance(raw_glob, str):
            return _error("glob 必须是字符串")
        for name in ("ignoreCase", "literal"):
            flag = params.get(name)
            if flag is not None and not isinstance(flag, bool):
                return _error(f"{name} 必须是布尔值")
        ignore_case = params.get("ignoreCase") is True
        literal = params.get("literal") is True
        raw_context = _int_arg(params, "context")
        if isinstance(raw_context, str):
            return _error(raw_context)
        effective_context = max(0, raw_context or 0)
        raw_limit = _int_arg(params, "limit")
        if isinstance(raw_limit, str):
            return _error(raw_limit)
        effective_limit = max(1, DEFAULT_LIMIT if raw_limit is None else raw_limit)
        text = raw_path if isinstance(raw_path, str) else ""
        root = context.workspace_root()
        search_path = resolve_to_cwd(text or ".", root)
        signal = context.signal
        if getattr(signal, "aborted", False):
            return _error("Operation aborted")

        started = time.monotonic()
        if not os.path.exists(search_path):
            return _error(f"Path not found: {search_path}")
        is_directory = os.path.isdir(search_path)
        if not is_directory and not os.path.isfile(search_path):
            return _error(f"Not a file or directory: {search_path}")

        expression = re.escape(raw_pattern) if literal else raw_pattern
        flags = re.IGNORECASE if ignore_case else 0
        try:
            compiled = re.compile(expression, flags)
            # 整文件预筛时 `^`/`$` 要按行看, 所以加 MULTILINE. 行尾 `\r` 被切行时
            # 去掉而预筛文本里还在, 带 \r 的文件不预筛. `\A`/`\Z` 按行搜时也命中每行
            # 首尾, 整文件搜不等价, 也不预筛.
            prefilter = (
                None
                if "\\A" in expression or "\\Z" in expression or "(?-" in expression
                else re.compile(expression, flags | re.MULTILINE)
            )
        except re.error as error:
            return _error(f"Invalid pattern: {error}")
        glob_text = raw_glob if isinstance(raw_glob, str) else ""
        if glob_text:
            try:
                matcher = compile_search_glob(glob_text, ignore_case=ignore_case)
            except re.error as error:
                return _error(f"Invalid pattern: {error}")
        else:
            matcher = None

        output_lines: list[str] = []
        emitted_matches = 0
        match_limit_reached = False
        lines_truncated = False

        def candidates() -> Iterator[str]:
            if not is_directory:
                yield search_path
                return
            for path in iter_files(search_path, signal=signal):
                if matcher is None or matcher.match(relative_display_path(path, search_path)):
                    yield path

        try:
            for absolute, data in _read_files(candidates(), signal):
                check_abort(signal)
                if data is None or b"\x00" in data[:_BINARY_SNIFF_BYTES]:
                    continue
                if progress is not None:
                    progress.files += 1
                text = data.decode("utf-8", "replace")
                if prefilter is not None and "\r" not in text and prefilter.search(text) is None:
                    continue
                file_lines = _split_lines(text)
                matches = (index for index, line in enumerate(file_lines) if compiled.search(line))
                remaining = effective_limit - emitted_matches
                included: list[int] = []
                for index in matches:
                    if len(included) == remaining:
                        match_limit_reached = True
                        break
                    included.append(index)
                if not included:
                    if match_limit_reached:
                        break
                    continue
                shown = (
                    relative_display_path(absolute, root)
                    if is_directory
                    else os.path.basename(absolute)
                )
                marks: dict[int, bool] = dict.fromkeys(included, True)
                if effective_context > 0:
                    for index in included:
                        low = max(0, index - effective_context)
                        high = min(len(file_lines) - 1, index + effective_context)
                        for line_index in range(low, high + 1):
                            marks.setdefault(line_index, False)
                for line_index in sorted(marks):
                    line_text, was_truncated = truncate_line(file_lines[line_index])
                    lines_truncated = lines_truncated or was_truncated
                    if marks[line_index]:
                        output_lines.append(f"{shown}:{line_index + 1}: {line_text}")
                    else:
                        output_lines.append(f"{shown}-{line_index + 1}- {line_text}")
                emitted_matches += len(included)
                if progress is not None:
                    progress.matches = emitted_matches
                if match_limit_reached:
                    break
        except WalkAborted:
            return _error("Operation aborted")

        duration_ms = int((time.monotonic() - started) * 1000)
        structured: JsonValue = {
            "pattern": raw_pattern,
            "path": search_path,
            "matches": emitted_matches,
            "truncated": False,
            "duration_ms": duration_ms,
        }
        if emitted_matches == 0:
            return make_result(
                "No matches found",
                structured_content=structured,
                duration_ms=duration_ms,
            )

        # 命中条数已经由 limit 卡住, 这里只剩字节上限.
        truncation = truncate_head("\n".join(output_lines), max_lines=MAX_LINES_UNLIMITED)
        output = truncation.content
        details: dict[str, JsonValue] = {}
        notices: list[str] = []
        if match_limit_reached:
            notices.append(
                f"{effective_limit} matches limit reached. "
                f"Use limit={effective_limit * 2} for more, or refine pattern"
            )
            details["matchLimitReached"] = effective_limit
        if truncation.truncated:
            notices.append(f"{format_size(DEFAULT_MAX_BYTES)} limit reached")
            details["truncation"] = truncation.as_details()
        if lines_truncated:
            notices.append(
                f"Some lines truncated to {GREP_MAX_LINE_LENGTH} chars. "
                "Use read tool to see full lines"
            )
            details["linesTruncated"] = True
        if notices:
            output += f"\n\n[{'. '.join(notices)}]"

        return make_result(
            output,
            details=details or None,
            structured_content={
                "pattern": raw_pattern,
                "path": search_path,
                "matches": emitted_matches,
                "truncated": truncation.truncated,
                "duration_ms": duration_ms,
            },
            duration_ms=duration_ms,
        )


__all__ = ("DEFAULT_LIMIT", "GrepTool")
