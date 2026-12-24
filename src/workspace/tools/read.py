"""read 工具. 行为移植自 pi 的 tools/read.ts.

按 pi 的规则: 文本与图片都读, 文本按 2000 行或 50KB 截断(先到者赢),
结果末尾追加续读提示, 第一行单独超限时给出 bash 兜底命令,
offset 越界报错, 流式读取时中途可中止.

与我们形状的差异: pi 把结果放进消息的内容块, 我们用 ToolResult 的
content 文本加 images 附件表达; pi 会用 sharp 缩图, 我们不做缩放,
超过 5MB 的图片直接不附加并说明.
"""

from __future__ import annotations

import base64
import codecs
import math
import os
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Literal, cast

from ai.message import ImageContent, JsonValue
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
from .paths import resolve_read_path
from .truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    TruncationResult,
    format_size,
    truncate_head,
)

# 一张图最多 5MB 原始字节. 超过就不附加, 免得把请求撑爆.
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024

_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


class _ToolFailure(Exception):
    """工具内部的失败. 统一转成 is_error=True 的结果, 不抛给循环."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ReadOperations:
    """可替换的 IO. 换成远程实现就能把 read 接到 SSH 或别处."""

    read_file: Callable[[str], bytes]
    access: Callable[[str], None]
    detect_image_mime_type: Callable[[str], str | None] | None = None
    # 给了就走分块流式读, 内存里只留要显示的行.
    create_read_stream: Callable[[str], Iterator[bytes]] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _SelectedLines:
    total_file_lines: int
    truncation: TruncationResult
    first_line_bytes: int


def _local_read_file(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _local_access(path: str) -> None:
    with open(path, "rb"):
        pass


def _local_mime(path: str) -> str | None:
    suffix = os.path.splitext(path)[1].lower()
    if suffix in _MIME_BY_SUFFIX:
        return _MIME_BY_SUFFIX[suffix]
    with open(path, "rb") as handle:
        head = handle.read(12)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:2] == b"BM":
        return "image/bmp"
    return None


def _local_stream(path: str) -> Iterator[bytes]:
    """按打开时的文件大小读, 读到 EOF 或大小用尽. 与 pi 的读流一致."""
    with open(path, "rb") as handle:
        stats = os.fstat(handle.fileno())
        remaining = stats.st_size if stat.S_ISREG(stats.st_mode) and stats.st_size > 0 else -1
        while remaining != 0:
            size = _CHUNK_SIZE if remaining < 0 else min(_CHUNK_SIZE, remaining)
            chunk = handle.read(size)
            if not chunk:
                return
            if remaining > 0:
                remaining -= len(chunk)
            yield chunk


LOCAL_OPERATIONS = ReadOperations(
    read_file=_local_read_file,
    access=_local_access,
    detect_image_mime_type=_local_mime,
    create_read_stream=_local_stream,
)


def _display(value: float) -> str:
    """整数就显示成整数, 分数原样显示. 对齐 pi 的模板字符串."""
    return str(int(value)) if float(value).is_integer() else repr(value)


def _number_arg(args: Mapping[str, JsonValue], name: str) -> float | str | None:
    raw = args.get(name)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return f"{name} 必须是数字"
    if not 1 <= raw <= 2**53 - 1 or not float(raw).is_integer():
        return f"{name} 必须是正整数"
    return float(raw)


def _js_int(value: float) -> int:
    """JS 的 ToInteger: 向零截断."""
    return int(value) if math.isfinite(value) else 0


def _js_slice(items: list[str], start: float, end: float | None) -> list[str]:
    """照 JS 的 Array.slice: 负数从尾部数, 分数向零截断."""
    count = len(items)
    first = _js_int(start)
    first = max(count + first, 0) if first < 0 else min(first, count)
    if end is None:
        last = count
    else:
        raw_last = _js_int(end)
        last = max(count + raw_last, 0) if raw_last < 0 else min(raw_last, count)
    return items[first:last]


def _select_from_buffer(data: bytes, start_line: float, limit: float | None) -> _SelectedLines:
    all_lines = data.decode("utf-8", "replace").split("\n")
    end_line = None if limit is None else min(start_line + limit, len(all_lines))
    selected = _js_slice(all_lines, start_line, end_line)
    truncation = truncate_head("\n".join(selected))
    first_line_bytes = 0
    if truncation.first_line_exceeds_limit:
        index = _js_int(start_line)
        if 0 <= index < len(all_lines):
            first_line_bytes = len(all_lines[index].encode("utf-8"))
    return _SelectedLines(
        total_file_lines=len(all_lines),
        truncation=truncation,
        first_line_bytes=first_line_bytes,
    )


def _select_from_stream(
    chunks: Iterator[bytes],
    start_line: float,
    limit: float | None,
    signal: object | None,
) -> _SelectedLines:
    """只保留能显示的行, 其余只计数, 内存不随文件增长."""
    end_line = math.inf if limit is None else start_line + limit
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    stored: list[str] = []
    stored_bytes = 0
    stored_past_caps = False
    line = 0
    selected_lines = 0
    selected_bytes = 0
    first_line_bytes = 0
    last_line_empty = True
    pieces: list[str] | None = []
    line_bytes = 0
    line_has_text = False

    def append_to_line(text: str, start: int, end: int) -> None:
        nonlocal line_has_text, line_bytes
        line_has_text = True
        if pieces is None:
            return
        piece = text[start:end]
        if line_bytes <= DEFAULT_MAX_BYTES:
            pieces.append(piece)
        line_bytes += len(piece.encode("utf-8"))

    def finish_line() -> None:
        nonlocal selected_lines, first_line_bytes, stored_bytes, stored_past_caps
        nonlocal last_line_empty, pieces, line_bytes, line_has_text
        if pieces is not None:
            if selected_lines == 0:
                first_line_bytes = line_bytes
            if len(stored) > DEFAULT_MAX_LINES or stored_bytes > DEFAULT_MAX_BYTES:
                stored_past_caps = True
            text = "".join(pieces)
            stored_bytes += len(text.encode("utf-8")) + (1 if stored else 0)
            stored.append(text)
        selected_lines += 1
        last_line_empty = not line_has_text
        pieces = None if stored_past_caps else []
        line_bytes = 0
        line_has_text = False

    def select(text: str) -> None:
        nonlocal line, selected_bytes
        position = 0
        selection_start = -1
        while True:
            selected = start_line <= line < end_line
            if selected and selection_start == -1:
                selection_start = position
            newline = text.find("\n", position)
            end = len(text) if newline == -1 else newline
            if selected and end > position:
                append_to_line(text, position, end)
            if newline == -1:
                break
            if selected:
                finish_line()
                if line + 1 == end_line:
                    selected_bytes += len(text[selection_start:newline].encode("utf-8"))
                    selection_start = -1
            line += 1
            position = newline + 1
        if selection_start != -1:
            selected_bytes += len(text[selection_start:].encode("utf-8"))

    for chunk in chunks:
        if signal is not None and getattr(signal, "aborted", False):
            raise _ToolFailure("Operation aborted")
        select(decoder.decode(chunk))
    select(decoder.decode(b"", final=True))
    if start_line <= line < end_line:
        finish_line()

    base = truncate_head("\n".join(stored))
    total_lines = 0 if selected_bytes == 0 else selected_lines - (1 if last_line_empty else 0)
    truncation = replace(base, total_lines=total_lines, total_bytes=selected_bytes)
    return _SelectedLines(
        total_file_lines=line + 1,
        truncation=truncation,
        first_line_bytes=first_line_bytes,
    )


def _error(message: str) -> ToolResult:
    return make_result(message, is_error=True)


def _read_image(operations: ReadOperations, absolute: str, mime: str) -> ToolResult:
    data = operations.read_file(absolute)
    note = f"Read image file [{mime}]"
    if len(data) > MAX_IMAGE_BYTES:
        return make_result(
            f"{note}\nImage is {format_size(len(data))}, exceeding the "
            f"{format_size(MAX_IMAGE_BYTES)} limit, so it was not attached; "
            "use bash to shrink it and read again"
        )
    block = ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type=mime)
    return make_result(note, images=(block,))


class ReadTool:
    """读文本或图片. 文本按行范围返回, 并告诉模型怎么继续."""

    name = "read"
    timeout_seconds = 15.0
    label = "read"
    description = (
        "Prefer read over cat, head, and sed. "
        "Read file contents. Supports text and images (jpg, png, gif, webp, bmp); "
        "images are sent as attachments. "
        f"Text is returned up to {DEFAULT_MAX_LINES} lines or {DEFAULT_MAX_BYTES // 1024}KB, "
        "whichever comes first. For large files use offset/limit, and continue from the "
        "suggested offset when you need the whole file."
    )
    prompt_snippet: str | None = "Read file contents"
    prompt_guidelines: str | None = (
        "Use read to inspect files instead of cat or sed.\n"
        "Use offset and limit to read large files in chunks.\n"
        "Images are returned as attachments."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    category: ToolCategory = "read"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "line_count": {"type": ["number", "null"]},
            "truncated": {"type": "boolean"},
            "output_lines": {"type": "number"},
            "output_bytes": {"type": "number"},
            "duration_ms": {"type": "number"},
            "type": {"type": "string"},
        },
        "required": [],
    }
    parameters = JsonSchemaObject(
        properties={
            "path": {"type": "string", "description": "File path, relative or absolute"},
            "offset": {
                "type": "integer",
                "minimum": 1,
                "description": "Starting line, counting from 1",
            },
            "limit": {"type": "integer", "minimum": 1, "description": "Maximum lines to read"},
        },
        required=("path",),
    )

    def __init__(self, *, operations: ReadOperations | None = None) -> None:
        self.operations = operations or LOCAL_OPERATIONS

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("read 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        return await run_file_operation(self._read, params, context)

    def _read(self, params: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_path = params.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return _error("path 必须是非空字符串")
        offset = _number_arg(params, "offset")
        if isinstance(offset, str):
            return _error(offset)
        limit = _number_arg(params, "limit")
        if isinstance(limit, str):
            return _error(limit)
        signal = context.signal
        if getattr(signal, "aborted", False):
            return _error("Operation aborted")

        started = time.monotonic()
        absolute = resolve_read_path(raw_path, context.workspace_root())
        try:
            self.operations.access(absolute)
        except OSError as error:
            return _error(f"读不了 {absolute}: {error.strerror or error}")

        mime = (
            self.operations.detect_image_mime_type(absolute)
            if self.operations.detect_image_mime_type is not None
            else None
        )
        if mime:
            try:
                image_result = _read_image(self.operations, absolute, mime)
            except OSError as error:
                return _error(f"读不了 {absolute}: {error.strerror or error}")
            return make_result(
                image_result.content,
                is_error=image_result.is_error,
                structured_content={
                    "path": absolute,
                    "line_count": None,
                    "truncated": False,
                    "type": "image",
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        start_line = max(0.0, offset - 1) if offset is not None else 0.0
        try:
            if self.operations.create_read_stream is not None:
                selected = _select_from_stream(
                    self.operations.create_read_stream(absolute),
                    start_line,
                    limit,
                    signal,
                )
            else:
                selected = _select_from_buffer(
                    self.operations.read_file(absolute), start_line, limit
                )
        except _ToolFailure as failure:
            return _error(str(failure))
        except OSError as error:
            return _error(f"读不了 {absolute}: {error.strerror or error}")

        if start_line >= selected.total_file_lines:
            return _error(
                f"Offset {_display(offset if offset is not None else 0)} is beyond end of file "
                f"({selected.total_file_lines} lines total)"
            )

        truncation = selected.truncation
        start_display = _display(start_line + 1)
        user_limited = (
            None
            if limit is None
            else min(start_line + limit, selected.total_file_lines) - start_line
        )
        details: dict[str, JsonValue] | None = None

        if truncation.first_line_exceeds_limit:
            output = (
                f"[Line {start_display} is {format_size(selected.first_line_bytes)}, "
                f"exceeds {format_size(DEFAULT_MAX_BYTES)} limit. Use bash: "
                f"sed -n '{start_display}p' {raw_path} | head -c {DEFAULT_MAX_BYTES}]"
            )
            details = {"truncation": truncation.as_details()}
        elif truncation.truncated:
            end_display = _display(start_line + truncation.output_lines)
            next_offset = _display(start_line + truncation.output_lines + 1)
            output = truncation.content
            if truncation.truncated_by == "lines":
                output += (
                    f"\n\n[Showing lines {start_display}-{end_display} of "
                    f"{selected.total_file_lines}. Use offset={next_offset} to continue.]"
                )
            else:
                output += (
                    f"\n\n[Showing lines {start_display}-{end_display} of "
                    f"{selected.total_file_lines} ({format_size(DEFAULT_MAX_BYTES)} limit). "
                    f"Use offset={next_offset} to continue.]"
                )
            details = {"truncation": truncation.as_details()}
        elif user_limited is not None and start_line + user_limited < selected.total_file_lines:
            remaining = _display(selected.total_file_lines - (start_line + user_limited))
            next_offset = _display(start_line + user_limited + 1)
            output = (
                f"{truncation.content}\n\n[{remaining} more lines in file. "
                f"Use offset={next_offset} to continue.]"
            )
        else:
            output = truncation.content

        return make_result(
            output,
            details=details,
            structured_content={
                "path": absolute,
                "line_count": selected.total_file_lines,
                "truncated": truncation.truncated,
                "output_lines": truncation.output_lines,
                "output_bytes": truncation.output_bytes,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
            duration_ms=int((time.monotonic() - started) * 1000),
        )
