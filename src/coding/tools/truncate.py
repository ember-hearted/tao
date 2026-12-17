"""头部、尾部与行级截断. 行数与字节两个上限, 谁先到听谁的.

移植自 pi 的 packages/coding-agent/src/core/tools/truncate.ts.
truncateHead 给 read/ls/find/grep, truncateTail 给 bash, truncateLine 给 grep
压超长命中行.
"""

from __future__ import annotations

from dataclasses import dataclass

from ai.message import JsonValue

DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 50 * 1024
# grep 每条命中行最多显示的字符数, 与 pi 的 GREP_MAX_LINE_LENGTH 一致.
GREP_MAX_LINE_LENGTH = 500
# 只按字节截断时要一个够不上的行数上限; Python 的 int 没有 JS 的 2^53 限制.
MAX_LINES_UNLIMITED = 2**63 - 1


@dataclass(frozen=True, slots=True, kw_only=True)
class TruncationResult:
    """一次截断的结果. 字段与 pi 的 TruncationResult 对齐."""

    content: str
    truncated: bool
    truncated_by: str | None
    total_lines: int
    total_bytes: int
    output_lines: int
    output_bytes: int
    first_line_exceeds_limit: bool
    max_lines: int
    max_bytes: int
    # 尾部截断时, 第一行可能是半行; 头部截断永远为 False.
    last_line_partial: bool = False

    def as_details(self) -> dict[str, JsonValue]:
        """给 ToolResult.details 用的纯数据形状."""
        return {
            "truncated": self.truncated,
            "truncatedBy": self.truncated_by,
            "totalLines": self.total_lines,
            "totalBytes": self.total_bytes,
            "outputLines": self.output_lines,
            "outputBytes": self.output_bytes,
            "firstLineExceedsLimit": self.first_line_exceeds_limit,
            "lastLinePartial": self.last_line_partial,
            "maxLines": self.max_lines,
            "maxBytes": self.max_bytes,
        }


def format_size(size: int) -> str:
    """字节数转人读的尺寸, 与 pi 的 formatSize 一致."""
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def truncate_line(
    line: str,
    *,
    max_chars: int = GREP_MAX_LINE_LENGTH,
) -> tuple[str, bool]:
    """截断单行并加 [truncated] 后缀, 与 pi 的 truncateLine 一致.

    返回 (文本, 是否截断). pi 按 UTF-16 码元计数, Python 按字符计数,
    星平面字符(如 emoji)的边界会差一个位置.
    """
    if len(line) <= max_chars:
        return line, False
    return f"{line[:max_chars]}... [truncated]", True


def split_lines_for_counting(content: str) -> list[str]:
    """按 \n 切行并丢掉尾部空行, 与 pi 的计行口径一致."""
    if not content:
        return []
    lines = content.split("\n")
    if content.endswith("\n"):
        lines.pop()
    return lines


def truncate_tail(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TruncationResult:
    """保留结尾. 用于命令输出, 要看到最后的错误与结论.

    最后一行单独超字节上限且后面没有内容时, 会保留该行的尾部半行, 与 pi 一致.
    """
    total_bytes = len(content.encode("utf-8"))
    lines = split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content,
            truncated=False,
            truncated_by=None,
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=total_lines,
            output_bytes=total_bytes,
            first_line_exceeds_limit=False,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    kept: list[str] = []
    kept_bytes = 0
    truncated_by = "lines"
    last_line_partial = False
    for index in range(len(lines) - 1, -1, -1):
        if len(kept) >= max_lines:
            break
        line = lines[index]
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if kept_bytes + line_bytes > max_bytes:
            truncated_by = "bytes"
            remaining = max_bytes - kept_bytes - (1 if kept else 0)
            if kept_bytes == 0 or (
                line.strip() and all(not item.strip() for item in kept) and remaining > 0
            ):
                kept.insert(0, _tail_bytes(line, remaining))
                last_line_partial = True
            break
        kept.insert(0, line)
        kept_bytes += line_bytes
    if len(kept) >= max_lines and kept_bytes <= max_bytes:
        truncated_by = "lines"

    output = "\n".join(kept)
    return TruncationResult(
        content=output,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=len(kept),
        output_bytes=len(output.encode("utf-8")),
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
        last_line_partial=last_line_partial,
    )


def _tail_bytes(text: str, max_bytes: int) -> str:
    """从末尾截到合法 UTF-8 边界, 不切坏多字节字符."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    start = max(0, len(data) - max_bytes)
    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1
    return data[start:].decode("utf-8")


def truncate_head(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TruncationResult:
    """保留开头. 不返回半行, 第一行就超字节上限时返空并置标记."""
    total_bytes = len(content.encode("utf-8"))
    lines = split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content,
            truncated=False,
            truncated_by=None,
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=total_lines,
            output_bytes=total_bytes,
            first_line_exceeds_limit=False,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    first_line_bytes = len(lines[0].encode("utf-8")) if lines else 0
    if first_line_bytes > max_bytes:
        return TruncationResult(
            content="",
            truncated=True,
            truncated_by="bytes",
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=0,
            output_bytes=0,
            first_line_exceeds_limit=True,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    kept: list[str] = []
    kept_bytes = 0
    truncated_by = "lines"
    for index, line in enumerate(lines):
        if index >= max_lines:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if index > 0 else 0)
        if kept_bytes + line_bytes > max_bytes:
            truncated_by = "bytes"
            break
        kept.append(line)
        kept_bytes += line_bytes
    if len(kept) >= max_lines and kept_bytes <= max_bytes:
        truncated_by = "lines"

    output = "\n".join(kept)
    return TruncationResult(
        content=output,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=len(kept),
        output_bytes=len(output.encode("utf-8")),
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )
