"""find 工具. 行为移植自 pi 的 tools/find.ts.

pi 的默认实现调外部 fd; 这里在 Python 里按同一套语义自己走目录:
- 含 `/` 的模式相对搜索目录匹配整条相对路径, 不含 `/` 的模式按名字在任意
  深度匹配; `**` 跨目录; 全小写模式按 fd 的智能大小写忽略大小写.
- 尊重 .gitignore(含嵌套与 `!` 取反), 永远跳过 .git, 不跟随符号链接.
- 结果按名字序深度优先, 给相对当前目录的正斜杠路径.
- 超过 limit 条或 50KB 先到者截断, 末尾给可照做的提示.

与 pi 的差异(其余见 ignore.py 文档):
- pi 的结果相对"搜索目录", 这里按要求相对 cwd, 搜索子目录时会带上前缀.
- pi 的 fd 会连目录一起列出, 这里只返回文件.
- pi 的 fd 顺序是文件系统序, 这里排序, 输出可复现.
- pi 的自定义 operations 分支只提示"N results limit reached", 这里用 fd 分支
  那条更完整的提示(带 Use limit 与 refine pattern).
"""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Mapping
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
from .ignore import WalkAborted, compile_glob, iter_files
from .paths import resolve_to_cwd
from .truncate import DEFAULT_MAX_BYTES, MAX_LINES_UNLIMITED, format_size, truncate_head

DEFAULT_LIMIT = 1000


def compile_search_glob(pattern: str, *, ignore_case: bool | None = None) -> re.Pattern[str]:
    """find 与 grep 共用的 glob 编译.

    ignore_case 为 None 时用 fd 的智能大小写: 全小写模式忽略大小写.
    """
    if ignore_case is None:
        ignore_case = pattern == pattern.lower()
    return compile_glob(pattern, ignore_case=ignore_case)


def relative_display_path(absolute: str, cwd: str) -> str:
    """绝对路径转相对 cwd 的正斜杠路径. 跨盘符时退回原路径."""
    try:
        relative = os.path.relpath(absolute, cwd)
    except ValueError:
        relative = absolute
    return relative.replace(os.sep, "/")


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


class FindTool:
    """按 glob 模式找文件, 只看文件不列目录."""

    name = "find"
    timeout_seconds = 30.0
    label = "find"
    description = (
        "Prefer find over scanning with the shell when searching by file name or path. "
        "Find files by glob pattern. Patterns containing / match the full relative path "
        "against the search directory; patterns without / match the name at any depth. "
        "Respects .gitignore and returns paths relative to the current directory. "
        f"Returns at most {DEFAULT_LIMIT} entries or {DEFAULT_MAX_BYTES // 1024}KB, "
        "whichever comes first."
    )
    prompt_snippet: str | None = "Find files by glob pattern (respects .gitignore)"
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
                "description": (
                    "Glob pattern relative to the search directory, for example "
                    "'src/**/*.ts'; without / it matches names at any depth"
                ),
            },
            "path": {
                "type": "string",
                "description": "Directory to search, defaults to the current directory",
            },
            "limit": {
                "type": "number",
                "description": f"Maximum number of results, defaults to {DEFAULT_LIMIT}",
            },
        },
        required=("pattern",),
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("find 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        return await run_file_operation(self._find, params, context)

    def _find(self, params: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_pattern = params.get("pattern")
        if not isinstance(raw_pattern, str) or not raw_pattern:
            return _error("pattern 必须是非空字符串")
        raw_path = params.get("path")
        if raw_path is not None and not isinstance(raw_path, str):
            return _error("path 必须是字符串")
        limit = _int_arg(params, "limit")
        if isinstance(limit, str):
            return _error(limit)
        effective_limit = max(1, DEFAULT_LIMIT if limit is None else limit)
        text = raw_path if isinstance(raw_path, str) else ""
        root = context.workspace_root()
        search_path = resolve_to_cwd(text or ".", root)
        signal = context.signal
        if getattr(signal, "aborted", False):
            return _error("Operation aborted")

        started = time.monotonic()
        if not os.path.exists(search_path):
            return _error(f"Path not found: {search_path}")
        if not os.path.isdir(search_path):
            return _error(f"Not a directory: {search_path}")

        try:
            matcher = compile_search_glob(raw_pattern)
        except re.error as error:
            return _error(f"Invalid pattern: {error}")
        found: list[str] = []
        result_limit_reached = False
        try:
            for absolute in iter_files(search_path, signal=signal):
                relative = relative_display_path(absolute, search_path)
                if matcher.match(relative) is None:
                    continue
                if len(found) >= effective_limit:
                    # 多看到一条就足以说明结果被 limit 截断.
                    result_limit_reached = True
                    break
                found.append(relative_display_path(absolute, root))
        except WalkAborted:
            return _error("Operation aborted")

        duration_ms = int((time.monotonic() - started) * 1000)
        structured: JsonValue = {
            "pattern": raw_pattern,
            "path": search_path,
            "matches": len(found),
            "truncated": False,
            "duration_ms": duration_ms,
        }
        if not found:
            return make_result(
                "No files found matching pattern",
                structured_content=structured,
                duration_ms=duration_ms,
            )

        raw_output = "\n".join(found)
        # 条数已经由 limit 卡住, 这里只剩字节上限.
        truncation = truncate_head(raw_output, max_lines=MAX_LINES_UNLIMITED)
        output = truncation.content
        details: dict[str, JsonValue] = {}
        notices: list[str] = []
        if result_limit_reached:
            notices.append(
                f"{effective_limit} results limit reached. "
                f"Use limit={effective_limit * 2} for more, or refine pattern"
            )
            details["resultLimitReached"] = effective_limit
        if truncation.truncated:
            notices.append(f"{format_size(DEFAULT_MAX_BYTES)} limit reached")
            details["truncation"] = truncation.as_details()
        if notices:
            output += f"\n\n[{'. '.join(notices)}]"

        return make_result(
            output,
            details=details or None,
            structured_content={
                "pattern": raw_pattern,
                "path": search_path,
                "matches": len(found),
                "truncated": truncation.truncated,
                "duration_ms": duration_ms,
            },
            duration_ms=duration_ms,
        )


__all__ = (
    "DEFAULT_LIMIT",
    "FindTool",
    "compile_search_glob",
    "relative_display_path",
)
