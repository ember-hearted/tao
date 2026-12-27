"""将本机服务的会话投影渲染为可独立刷新的终端行。"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

from .client import Row, Snapshot
from .tui_cells import cells, clean, clip, paint, wrap

# 未知语言会让 Pygments 加载环境中的第三方插件。这里只使用内置词法器。
_LANGUAGES = {
    "python",
    "py",
    "c",
    "cpp",
    "go",
    "rust",
    "js",
    "javascript",
    "ts",
    "typescript",
    "html",
    "css",
    "json",
    "yaml",
    "toml",
    "bash",
    "sh",
    "diff",
    "powershell",
    "java",
}


def _markdown(text: str, width: int, color: bool) -> list[str]:
    from rich.color import ColorSystem
    from rich.console import Console
    from rich.markdown import Markdown

    text = clean(text.expandtabs(4))
    try:
        document = Markdown(text, hyperlinks=False, code_theme="ansi_dark")
        for token in document.parsed:
            if token.type in {"fence", "code_block"}:
                language = token.info.partition(" ")[0].lower()
                token.info = language if language in _LANGUAGES else "text"
            if token.type == "html_block":
                return wrap(text, width)
            for child in token.children or ():
                if child.type == "softbreak":
                    child.type = "hardbreak"
                elif child.type == "html_inline":
                    child.type = "text"

        console = Console()
        options = console.options.update(width=width)
        lines: list[str] = []
        for row in console.render_lines(document, options, pad=False):
            parts: list[str] = []
            for segment in row:
                value = clean(segment.text).replace("\n", " ")
                if color and segment.style:
                    style = segment.style.clear_meta_and_links()
                    value = style.render(value, color_system=ColorSystem.STANDARD)
                parts.append(value)
            lines.append("".join(parts).rstrip())
        return lines or wrap(text, width)
    except Exception:
        return wrap(text, width)


def _tool_title(name: str, args: Row, state: str) -> str:
    if name == "job_list":
        return f"后台任务列表 · {state}"
    if name in {"job_output", "job_kill"}:
        action = "终止" if name == "job_kill" else "等待输出" if args.get("wait") else "读取输出"
        return f"后台任务 {args.get('job_id') or ''} · {action} · {state}"
    keys = ("pattern", "query", "path", "command", "name", "description")
    target = next((str(args[key]) for key in keys if args.get(key)), "")
    return f"{name} · {state}" + (" · " + target if target else "")


def _tool(call: Row, result: Row | None, width: int, expanded: bool, active: bool) -> Iterator[str]:
    name = str(call.get("name") or (result or {}).get("name") or "工具")
    args = call.get("arguments")
    if not isinstance(args, dict):
        args = {}
    color = "32"
    if result is None:
        state = "执行中" if active else "无结果"
        color = "36" if active else "90"
    elif result.get("stopped"):
        state, color = "已中止", "33"
    elif result.get("is_error"):
        state, color = "失败", "31"
    else:
        state = "完成"
    if result and (elapsed := result.get("duration_ms")) is not None:
        state += f" · {elapsed} ms"
    title = _tool_title(name, args, state)
    yield paint(" ● ", color) + paint(clip(title, width - 3), "1" if result is None else "90")

    output = str((result or {}).get("text") or "")
    if expanded:
        if args:
            data = json.dumps(args, ensure_ascii=False, indent=2)
            for line in wrap("输入 " + data, width - 4):
                yield paint("    " + line, "90")
        if output:
            for line in wrap("输出 " + output, width - 4):
                yield paint("    " + line, "31" if result and result.get("is_error") else "90")
    elif output and result and result.get("is_error"):
        yield paint(clip("    " + output, width), color)


def _plain(text: str, style: str, width: int) -> Iterator[str]:
    for line in wrap(text, width):
        yield paint(line, style)


def _user(text: str, width: int) -> Iterator[str]:
    for i, line in enumerate(wrap(text, width - 4)):
        prefix = " > " if not i else "   "
        yield paint(prefix + line + " " * (width - cells(line) - 3), "1;97;48;5;24")


def _assistant(text: str, thinking: str, width: int, color: bool) -> Iterator[str]:
    if thinking:
        for line in wrap("思考 · " + thinking, width - 3):
            yield paint(" │ " + line, "3;90")
    if text:
        for line in _markdown(text, width - 2, color):
            yield " " + line


def _failure(message: Row) -> str:
    if message.get("role") != "assistant" or message.get("stopped"):
        return ""
    issue = message.get("issue")
    if isinstance(issue, dict) and issue.get("phase") == "failed":
        return str(issue.get("description") or issue.get("message") or message.get("error") or "")
    return str(message.get("error") or "")


def _history(
    messages: list[Row],
    width: int,
    running: bool,
    show_thinking: bool,
    expand_tools: bool,
    color: bool,
) -> list[str]:
    lines: list[str] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        index += 1
        text = str(message.get("text") or "")
        if message.get("role") == "user":
            if lines:
                lines.append("")
            lines.extend(_user(text or "[图片]", width))
            lines.append("")
        elif message.get("role") == "tool":
            lines.extend(_tool({}, message, width, expand_tools, False))
        elif message.get("role") == "assistant":
            thinking = str(message.get("thinking") or "") if show_thinking else ""
            if lines and lines[-1] and (text or thinking):
                lines.append("")
            lines.extend(_assistant(text, thinking, width, color))
            if message.get("stopped"):
                lines.extend(_plain("  已中止", "33", width))
            elif failure := _failure(message):
                lines.extend(_plain(failure, "31", width))
            calls = message.get("tool_calls")
            if not isinstance(calls, list) or not calls:
                continue
            results: dict[str, Row] = {}
            while index < len(messages) and messages[index].get("role") == "tool":
                result = messages[index]
                results[str(result.get("tool_call_id"))] = result
                index += 1
            active = running and index == len(messages)
            for call in calls:
                if isinstance(call, dict):
                    result = results.pop(str(call.get("id")), None)
                    lines.extend(_tool(call, result, width, expand_tools, active))
            for result in results.values():
                lines.extend(_tool({}, result, width, expand_tools, False))

    return lines


def preview(snapshot: Snapshot, width: int, *, show_thinking: bool) -> str:
    """只排版流式内容的末尾, 完整消息由历史区渲染。"""
    if not snapshot.running or snapshot.pending or snapshot.issue:
        return ""
    if snapshot.tool_progress:
        call = snapshot.tool_progress[-1]
        label = f"工具 · {call.get('name')} · 生成参数 {call.get('bytes')} B"
        return paint(clip(label, width), "36")
    if snapshot.draft or snapshot.draft_thinking:
        if snapshot.draft:
            label, text, color = "回答 · ", snapshot.draft, "1;32"
        elif show_thinking:
            label, text, color = "思考 · ", snapshot.draft_thinking, "3;90"
        else:
            return paint(clip("思考中…  Ctrl+T 查看", width), "90")
        tail = clean(text[-width:]).replace("\n", " ").rstrip()
        room = width - cells(label)
        if cells(tail) > room or len(text) > width:
            tail = "…" + clip(tail[::-1], room - 1)[::-1]
        return paint(clip(label + tail, width), color)
    completed: set[str] = set()
    for message in reversed(snapshot.messages):
        if message.get("role") == "tool":
            completed.add(str(message.get("tool_call_id")))
            continue
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            names = [
                str(call.get("name"))
                for call in calls
                if isinstance(call, dict) and str(call.get("id")) not in completed
            ]
            if names:
                return paint(clip("工具 · 执行中 · " + ", ".join(names), width), "36")
        break
    return ""


def _pending(request: Row, width: int) -> Iterator[str]:
    if request.get("kind") == "approval":
        args = json.dumps(request.get("arguments"), ensure_ascii=False, indent=2)
        yield from _plain(f"请求执行 {request.get('tool')}\n{args}", "33", width)
    else:
        yield from _plain(str(request.get("question")), "33", width)


class Transcript:
    """Client 只在历史修订号不变时复用消息列表。实时预览不进滚动区。"""

    def __init__(self) -> None:
        self._messages: list[Row] | None = None
        self._layout: tuple[int, bool, bool, bool, bool] | None = None
        self._rows: list[str] = []

    def render(
        self, snapshot: Snapshot, width: int, *, show_thinking: bool, expand_tools: bool
    ) -> list[str]:
        color = not os.environ.get("NO_COLOR")
        layout = (width, snapshot.running, show_thinking, expand_tools, color)
        if self._messages is not snapshot.messages or self._layout != layout:
            self._rows = _history(snapshot.messages, *layout)
            self._messages = snapshot.messages
            self._layout = layout

        if not snapshot.error and not snapshot.pending:
            return self._rows
        lines = self._rows.copy()
        last = snapshot.messages[-1] if snapshot.messages else {}
        if snapshot.error and not last.get("stopped") and not _failure(last):
            lines.extend(_plain(snapshot.error, "31", width))
        if snapshot.pending:
            lines.extend(_pending(snapshot.pending, width))
        return lines
