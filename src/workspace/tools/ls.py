"""ls 工具. 行为移植自 pi 的 tools/ls.ts.

按名字序(忽略大小写)列出目录项, 目录名带结尾斜杠, 点文件也在内; 超过
limit 条或 50KB 先到者截断, 末尾给可照做的提示; 路径不存在或不是目录
返回错误结果. 与 pi 一样, ls 不看 .gitignore, 只列目录里真实存在的项.

与 pi 的差异: 排序用 Python 的 str.lower 而不是 localeCompare, 非 ASCII
名的相对顺序可能不同; stat 失败(悬空符号链接等)的项直接跳过, 与 pi 一致;
中止检查放在每个目录项之前, 而不是只在开头.
"""

from __future__ import annotations

import math
import os
import stat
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
from .ignore import WalkAborted, check_abort
from .paths import path_exists, resolve_to_cwd
from .truncate import DEFAULT_MAX_BYTES, MAX_LINES_UNLIMITED, format_size, truncate_head

DEFAULT_LIMIT = 500


def _error(message: str) -> ToolResult:
    return make_result(message, is_error=True)


def _int_arg(args: Mapping[str, JsonValue], name: str) -> int | str | None:
    """取整型参数. 给错类型时返回错误文案, 缺省返回 None."""
    raw = args.get(name)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return f"{name} 必须是数字"
    if isinstance(raw, float) and not math.isfinite(raw):
        return f"{name} 必须是有限数字"
    return math.floor(raw)


class LsTool:
    """列目录内容, 给模型一个可照读的清单."""

    name = "ls"
    timeout_seconds = 15.0
    label = "ls"
    description = (
        "Prefer ls over shell ls or dir when listing directories. "
        "List directory contents sorted by name; directory names keep a trailing slash and "
        "dotfiles are included. "
        f"Output is limited to {DEFAULT_LIMIT} entries or {DEFAULT_MAX_BYTES // 1024}KB, "
        "whichever comes first."
    )
    prompt_snippet: str | None = "List directory contents"
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    category: ToolCategory = "read"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "entries": {"type": "number"},
            "truncated": {"type": "boolean"},
            "duration_ms": {"type": "number"},
        },
        "required": [],
    }
    parameters = JsonSchemaObject(
        properties={
            "path": {
                "type": "string",
                "description": "Directory to list, defaults to the current directory",
            },
            "limit": {
                "type": "number",
                "description": f"Maximum number of entries, defaults to {DEFAULT_LIMIT}",
            },
        },
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("ls 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        return await run_file_operation(self._ls, params, context)

    def _ls(self, params: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_path = params.get("path")
        if raw_path is not None and not isinstance(raw_path, str):
            return _error("path 必须是字符串")
        limit = _int_arg(params, "limit")
        if isinstance(limit, str):
            return _error(limit)
        # limit 为 0 会一条都不列并报"(empty directory)", pi 把它当成 1.
        effective_limit = max(1, DEFAULT_LIMIT if limit is None else limit)
        text = raw_path if isinstance(raw_path, str) else ""
        directory = resolve_to_cwd(text or ".", context.workspace_root())
        signal = context.signal
        if getattr(signal, "aborted", False):
            return _error("Operation aborted")

        started = time.monotonic()
        if not path_exists(directory):
            return _error(f"Path not found: {directory}")
        try:
            info = os.stat(directory)
        except OSError:
            return _error(f"Path not found: {directory}")
        if not stat.S_ISDIR(info.st_mode):
            return _error(f"Not a directory: {directory}")
        try:
            names = os.listdir(directory)
        except OSError as error:
            return _error(f"Cannot read directory: {error.strerror or error}")

        directory = os.path.realpath(directory)
        names.sort(key=str.lower)
        results: list[str] = []
        entry_limit_reached = False
        try:
            for name in names:
                if len(results) >= effective_limit:
                    entry_limit_reached = True
                    break
                check_abort(signal)
                try:
                    entry_info = os.stat(os.path.join(directory, name))
                except OSError:
                    # stat 不出来的项直接跳过, 与 pi 一致.
                    continue
                results.append(name + "/" if stat.S_ISDIR(entry_info.st_mode) else name)
        except WalkAborted:
            return _error("Operation aborted")

        duration_ms = int((time.monotonic() - started) * 1000)
        structured: JsonValue = {
            "path": directory,
            "entries": len(results),
            "truncated": False,
            "duration_ms": duration_ms,
        }
        if not results:
            return make_result(
                "(empty directory)",
                structured_content=structured,
                duration_ms=duration_ms,
            )

        raw_output = "\n".join(results)
        # 条数已经由 limit 卡住, 这里只剩字节上限.
        truncation = truncate_head(raw_output, max_lines=MAX_LINES_UNLIMITED)
        output = truncation.content
        details: dict[str, JsonValue] = {}
        notices: list[str] = []
        if entry_limit_reached:
            notices.append(
                f"{effective_limit} entries limit reached. Use limit={effective_limit * 2} for more"
            )
            details["entryLimitReached"] = effective_limit
        if truncation.truncated:
            notices.append(f"{format_size(DEFAULT_MAX_BYTES)} limit reached")
            details["truncation"] = truncation.as_details()
        if notices:
            output += f"\n\n[{'. '.join(notices)}]"

        return make_result(
            output,
            details=details or None,
            structured_content={
                "path": directory,
                "entries": len(results),
                "truncated": truncation.truncated,
                "duration_ms": duration_ms,
            },
            duration_ms=duration_ms,
        )


__all__ = ("DEFAULT_LIMIT", "LsTool")
