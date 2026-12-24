"""edit 工具. 行为移植自 pi 的 tools/edit.ts 与 edit-diff.ts.

按精确文本替换, 多处编辑一次性提交. 模糊匹配由严格到宽松逐级尝试:
精确 -> 行尾空白归一 -> 引号/破折号/特殊空白归一. 每级要求唯一命中.
BOM 与换行保留原样; 未触碰的行保留原换行符.
"""

from __future__ import annotations

import difflib
import itertools
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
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

from . import file_lock
from .file_io import atomic_write, run_file_operation
from .paths import resolve_to_cwd

_CONTEXT_LINES = 4

_SMART_SINGLE = re.compile("[\u2018\u2019\u201a\u201b]")
_SMART_DOUBLE = re.compile("[\u201c\u201d\u201e\u201f]")
_DASHES = re.compile("[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]")
_SPACES = re.compile("[\u00a0\u2002-\u200a\u202f\u205f\u3000]")


@dataclass(frozen=True, slots=True, kw_only=True)
class Edit:
    old_text: str
    new_text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Replacement:
    match_index: int
    match_length: int
    new_text: str
    edit_index: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class FuzzyMatch:
    found: bool
    index: int = -1
    match_length: int = 0
    used_fuzzy: bool = False
    level: int = 0
    occurrences: int = 0
    content: str = ""


def _split_bom(text: str) -> tuple[str, str]:
    if text.startswith("\ufeff"):
        return "\ufeff", text[1:]
    return "", text


def _line_ending_at(content: str, offset: int) -> str:
    line_feed = content.find("\n", offset)
    if line_feed == -1:
        line_feed = content.rfind("\n", 0, offset + 1)
    if line_feed == -1:
        return "\r" if "\r" in content else "\n"
    return "\r\n" if line_feed > 0 and content[line_feed - 1] == "\r" else "\n"


def _normalize_to_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_trailing_whitespace(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.split("\n"))


def _normalize_fuzzy(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _normalize_trailing_whitespace(text)
    text = _SMART_SINGLE.sub("'", text)
    text = _SMART_DOUBLE.sub('"', text)
    text = _DASHES.sub("-", text)
    return _SPACES.sub(" ", text)


type _Normalizer = Callable[[str], str]

_LEVELS: tuple[_Normalizer, ...] = (
    _normalize_to_lf,
    _normalize_trailing_whitespace,
    _normalize_fuzzy,
)


def _fuzzy_find_text(content: str, old_text: str) -> FuzzyMatch:
    for level, normalize in enumerate(_LEVELS):
        normalized_content = normalize(content)
        normalized_old = normalize(old_text)
        if not normalized_old:
            continue
        index = normalized_content.find(normalized_old)
        if index < 0:
            continue
        occurrences = normalized_content.count(normalized_old)
        return FuzzyMatch(
            found=True,
            index=index,
            match_length=len(normalized_old),
            used_fuzzy=level > 0,
            level=level,
            occurrences=occurrences,
            content=normalized_content,
        )
    return FuzzyMatch(found=False, content=content)


def _split_lines_with_endings(content: str) -> list[str]:
    """只按 \\n 切行并保留行尾, 与 pi 的 [^\\n]*\\n|[^\\n]+ 一致.

    不用 str.splitlines, 它会把 \\f 与 U+2028 也当行边界, 行号就对不上.
    """
    pieces = content.split("\n")
    lines: list[str] = []
    for index, piece in enumerate(pieces):
        if index < len(pieces) - 1:
            lines.append(piece + "\n")
        elif piece:
            lines.append(piece)
    return lines


def _line_spans(content: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    offset = 0
    for line in _split_lines_with_endings(content):
        spans.append((offset, offset + len(line)))
        offset += len(line)
    return spans


def _replacement_line_range(
    spans: list[tuple[int, int]], match_index: int, match_length: int
) -> tuple[int, int]:
    start_line = -1
    for index, (start, end) in enumerate(spans):
        if start <= match_index < end:
            start_line = index
            break
    if start_line < 0:
        raise RuntimeError("Replacement range is outside the base content.")
    end_line = start_line
    replacement_end = match_index + match_length
    while end_line < len(spans) and spans[end_line][1] < replacement_end:
        end_line += 1
    if end_line >= len(spans):
        raise RuntimeError("Replacement range is outside the base content.")
    return start_line, end_line


def _apply_replacements(content: str, replacements: list[Replacement], offset: int = 0) -> str:
    result = content
    for replacement in sorted(replacements, key=lambda item: item.match_index, reverse=True):
        start = replacement.match_index - offset
        result = result[:start] + replacement.new_text + result[start + replacement.match_length :]
    return result


@dataclass(frozen=True, slots=True, kw_only=True)
class _Group:
    start_line: int
    end_line: int
    replacements: list[Replacement]


def _widen_replacements_to_lines(
    original_content: str, base_content: str, replacements: list[Replacement]
) -> list[Replacement]:
    original_lines = _line_spans(original_content)
    base_lines = _line_spans(base_content)
    if len(original_lines) != len(base_lines):
        raise RuntimeError(
            "Cannot preserve unchanged lines because the base content has a different line count."
        )
    groups: list[_Group] = []
    for replacement in sorted(replacements, key=lambda item: item.match_index):
        start_line, end_line = _replacement_line_range(
            base_lines, replacement.match_index, replacement.match_length
        )
        current = groups[-1] if groups else None
        if current is not None and start_line < current.end_line:
            groups[-1] = _Group(
                start_line=current.start_line,
                end_line=max(current.end_line, end_line + 1),
                replacements=[*current.replacements, replacement],
            )
            continue
        groups.append(
            _Group(
                start_line=start_line,
                end_line=end_line + 1,
                replacements=[replacement],
            )
        )
    widened: list[Replacement] = []
    for group in groups:
        base_start = base_lines[group.start_line][0]
        base_end = base_lines[group.end_line - 1][1]
        original_start = original_lines[group.start_line][0]
        original_end = original_lines[group.end_line - 1][1]
        text = _apply_replacements(
            base_content[base_start:base_end], group.replacements, base_start
        )
        widened.append(
            Replacement(
                match_index=original_start,
                match_length=original_end - original_start,
                new_text=text,
            )
        )
    return widened


def _apply_replacements_to_original(original_content: str, replacements: list[Replacement]) -> str:
    crlf_before = 0
    next_crlf = original_content.find("\r\n")

    def to_original(offset: int) -> int:
        nonlocal crlf_before, next_crlf
        while next_crlf != -1 and next_crlf - crlf_before < offset:
            crlf_before += 1
            next_crlf = original_content.find("\r\n", next_crlf + 2)
        return offset + crlf_before

    parts: list[str] = []
    ends_with_cr = False

    def push(part: str) -> None:
        nonlocal ends_with_cr
        if not part:
            return
        if ends_with_cr and part[0] == "\n":
            parts.append("\n")
        parts.append(part)
        ends_with_cr = part[-1] == "\r"

    position = 0
    for replacement in sorted(replacements, key=lambda item: item.match_index):
        start = to_original(replacement.match_index)
        push(original_content[position:start])
        ending = _line_ending_at(original_content, start)
        new_text = replacement.new_text
        push(new_text if ending == "\n" else new_text.replace("\n", ending))
        position = to_original(replacement.match_index + replacement.match_length)
    push(original_content[position:])
    return "".join(parts)


def _describe_error(error: OSError) -> str:
    if error.errno is not None:
        return f"Error code: {error.strerror or error}"
    return str(error)


def _parse_edits(value: JsonValue) -> list[Edit]:
    if isinstance(value, dict):
        raw_edits: list[JsonValue] = [value]
    elif isinstance(value, list):
        raw_edits = list(value)
    else:
        raise RuntimeError(
            "Edit tool input is invalid. edits must contain at least one replacement."
        )
    if not raw_edits:
        raise RuntimeError(
            "Edit tool input is invalid. edits must contain at least one replacement."
        )
    edits: list[Edit] = []
    for index, raw in enumerate(raw_edits):
        if not isinstance(raw, dict):
            raise RuntimeError(f"edits[{index}] must be an object")
        old_text = raw.get("oldText")
        new_text = raw.get("newText")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            raise RuntimeError(f"edits[{index}].oldText and newText must be strings")
        edits.append(
            Edit(
                old_text=_normalize_to_lf(old_text),
                new_text=_normalize_to_lf(new_text),
            )
        )
    return edits


def _not_found_message(path: str, index: int, total: int) -> str:
    if total == 1:
        return (
            f"Could not find the exact text in {path}. The old text must match "
            "exactly including all whitespace and newlines."
        )
    return (
        f"Could not find edits[{index}] in {path}. The oldText must match exactly "
        "including all whitespace and newlines."
    )


def _duplicate_message(path: str, index: int, total: int, occurrences: int) -> str:
    if total == 1:
        return (
            f"Found {occurrences} occurrences of the text in {path}. The text must be "
            "unique. Please provide more context to make it unique."
        )
    return (
        f"Found {occurrences} occurrences of edits[{index}] in {path}. Each oldText "
        "must be unique. Please provide more context to make it unique."
    )


def _empty_message(path: str, index: int, total: int) -> str:
    if total == 1:
        return f"oldText must not be empty in {path}."
    return f"edits[{index}].oldText must not be empty in {path}."


def _no_change_message(path: str, total: int) -> str:
    if total == 1:
        return (
            f"No changes made to {path}. The replacement produced identical content. "
            "This might indicate an issue with special characters or the text not "
            "existing as expected."
        )
    return f"No changes made to {path}. The replacements produced identical content."


def _apply_edits(path: str, content: str, edits: list[Edit]) -> tuple[str, list[Replacement]]:
    total = len(edits)
    for index, edit in enumerate(edits):
        if not edit.old_text:
            raise RuntimeError(_empty_message(path, index, total))

    initial_matches = [_fuzzy_find_text(content, edit.old_text) for edit in edits]
    max_level = max((match.level for match in initial_matches if match.found), default=-1)
    if max_level < 0:
        raise RuntimeError(_not_found_message(path, 0, total))

    replacement_base = _LEVELS[max_level](content) if max_level > 0 else content
    matched: list[Replacement] = []
    for index, edit in enumerate(edits):
        match = _fuzzy_find_text(replacement_base, edit.old_text)
        if not match.found:
            raise RuntimeError(_not_found_message(path, index, total))
        if match.occurrences > 1:
            raise RuntimeError(_duplicate_message(path, index, total, match.occurrences))
        matched.append(
            Replacement(
                match_index=match.index,
                match_length=match.match_length,
                new_text=edit.new_text,
                edit_index=index,
            )
        )

    ordered = sorted(matched, key=lambda item: item.match_index)
    for previous, current in itertools.pairwise(ordered):
        if previous.match_index + previous.match_length > current.match_index:
            raise RuntimeError(
                f"edits[{previous.edit_index}] and edits[{current.edit_index}] "
                f"overlap in {path}. Merge them into one edit or target disjoint regions."
            )

    if max_level > 0:
        replacements = _widen_replacements_to_lines(content, replacement_base, ordered)
    else:
        replacements = ordered

    new_content = _apply_replacements(content, replacements)
    if new_content == content:
        raise RuntimeError(_no_change_message(path, total))
    return new_content, replacements


def generate_display_diff(old: str, new: str) -> tuple[str, int | None]:
    """带行号的前缀 diff, 上下文 4 行, 超长间隔用 ... 跳过."""
    old_lines = old.split("\n")
    new_lines = new.split("\n")
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    opcodes = matcher.get_opcodes()
    keep_old: set[int] = set()
    keep_new: set[int] = set()
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        keep_old.update(
            range(
                max(0, i1 - _CONTEXT_LINES),
                min(len(old_lines), i2 + _CONTEXT_LINES),
            )
        )
        keep_new.update(
            range(
                max(0, j1 - _CONTEXT_LINES),
                min(len(new_lines), j2 + _CONTEXT_LINES),
            )
        )

    rows: list[tuple[int, str, str]] = []
    first_changed: int | None = None
    last_line = -10
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            for offset in range(i2 - i1):
                line_no = i1 + offset + 1
                if line_no - 1 in keep_old:
                    if line_no - last_line > _CONTEXT_LINES + 1:
                        rows.append((0, "...", ""))
                    rows.append((line_no, " ", old_lines[i1 + offset]))
                    last_line = line_no
            continue
        for offset in range(i2 - i1):
            line_no = i1 + offset + 1
            rows.append((line_no, "-", old_lines[i1 + offset]))
            last_line = line_no
            first_changed = first_changed or (j1 + 1)
        for offset in range(j2 - j1):
            line_no = j1 + offset + 1
            rows.append((line_no, "+", new_lines[j1 + offset]))
            first_changed = first_changed or line_no
    text = "\n".join(
        "..." if marker == "..." else f"{number:>4} {marker} {content}"
        for number, marker, content in rows
    )
    return text, first_changed


def generate_patch(path: str, old: str, new: str) -> str:
    patch = difflib.unified_diff(
        old.split("\n"),
        new.split("\n"),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
    )
    return "\n".join(patch)


class EditTool:
    """按精确文本替换做局部修改, 支持渐进模糊匹配."""

    name = "edit"
    timeout_seconds = 30.0
    label = "edit"
    description = (
        "Edit a file using one or more exact text replacements. Each edits[].oldText must be "
        "unique in the original text and replacements must not overlap. Merge adjacent changes "
        "into one edit; read the original first with read."
    )
    prompt_snippet: str | None = "Make partial changes with exact text replacements"
    prompt_guidelines: str | None = (
        "Use edit for partial changes; pass all changes to the same file in one call.\n"
        "Each edits[].oldText must match exactly once in the original; include more context "
        "when it is not unique."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = False
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    category: ToolCategory = "write"
    output_schema: JsonValue = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "edits": {"type": "number"},
            "duration_ms": {"type": "number"},
        },
    }
    parameters = JsonSchemaObject(
        properties={
            "path": {
                "type": "string",
                "description": "File path to edit, relative or absolute",
            },
            "edits": {
                "type": "array",
                "description": "One or more exact replacements, each matched against the "
                "original, not applied incrementally",
                "items": {
                    "type": "object",
                    "properties": {
                        "oldText": {
                            "type": "string",
                            "description": (
                                "The exact unique, non-overlapping snippet in the original text"
                            ),
                        },
                        "newText": {"type": "string", "description": "Replacement text"},
                    },
                    "required": ["oldText", "newText"],
                },
            },
        },
        required=("path", "edits"),
        additional_properties=False,
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("edit 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        return await run_file_operation(self._edit, params, context)

    def _edit(self, params: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_path = params.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise RuntimeError("path must be a non-empty string")
        edits = _parse_edits(params.get("edits"))
        absolute = resolve_to_cwd(raw_path, context.workspace_root())
        signal = context.signal
        if getattr(signal, "aborted", False):
            raise RuntimeError("Operation aborted")
        started = time.monotonic()
        target = Path(absolute)
        with file_lock.lock_path(absolute):
            if getattr(signal, "aborted", False):
                raise RuntimeError("Operation aborted")
            try:
                data = target.read_bytes()
            except OSError as error:
                raise RuntimeError(
                    f"Could not edit file: {raw_path}. {_describe_error(error)}."
                ) from error

            bom, raw_text = _split_bom(data.decode("utf-8", "replace"))
            normalized = _normalize_to_lf(raw_text)
            new_normalized, replacements = _apply_edits(raw_path, normalized, edits)
            diff, first_changed = generate_display_diff(normalized, new_normalized)
            patch = generate_patch(raw_path, normalized, new_normalized)
            if raw_text == normalized:
                final = new_normalized
            else:
                final = _apply_replacements_to_original(raw_text, replacements)
            atomic_write(target.resolve(), (bom + final).encode("utf-8"), signal)

        duration_ms = int((time.monotonic() - started) * 1000)
        return make_result(
            f"Successfully replaced {len(edits)} block(s) in {raw_path}.",
            details={
                "diff": diff,
                "patch": patch,
                "firstChangedLine": first_changed,
            },
            structured_content={
                "path": absolute,
                "edits": len(edits),
                "firstChangedLine": first_changed,
                "duration_ms": duration_ms,
            },
            duration_ms=duration_ms,
        )
