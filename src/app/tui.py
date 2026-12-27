"""全屏终端。独立运行, 或通过 attach 连接已有服务。"""

from __future__ import annotations

import codecs
import os
import re
import select
import shutil
import sys
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version

from ai.message import JsonValue
from ai.providers.config import ProviderError

from .client import Client, ClientError, Row, Snapshot
from .repl import THINKING_LEVELS
from .tui_cells import cells, clean, clip, paint, wrap
from .tui_editor import Editor
from .tui_menu import Picker, catalog, option, picker, queue_actions, reply_picker, session_label
from .tui_render import Transcript, preview
from .web import ServeOptions, WebApp, WebRequestError
from .web.server import build_app

try:
    _VERSION = "  v" + version("tao")
except PackageNotFoundError:
    _VERSION = ""

_BORDER = {"low": "36", "medium": "34", "high": "35"}
_HELP = """输入   / 命令   Tab 或空格补全   ↑↓ 选项、移动或历史
编辑   Ctrl+A/E 行首/行尾   Ctrl+B/F 左右   Ctrl+U/K 删到行首/行尾   Ctrl+W 删前一个词
发送   Enter 发送或排队   Ctrl+J / Shift+Enter 换行   /queue 管理队列
浏览   滚轮或 PgUp/PgDn 翻页   Ctrl+Home 回到提问   Ctrl+End 回底
详情   点击标题或 Ctrl+O 展开工具和注入   Ctrl+T 思考内容
会话   /new 新建   /resume 切换   /fork 分支   /session 用量   /compact 压缩
模型   Ctrl+L 选择模型   Shift+Tab 切换思考档位   /settings 当前配置与沙箱
审批   /approval 选择模式   /settings approval <模式>   运行中审批和沙箱等本轮结束后生效
扩展   /actions 快捷动作   /cmd 名字   /skill:名字   /commands 查看目录
重载   /reload 重新加载扩展与技能
执行   /tasks 任务   /allow 仅允许本次   /deny 拒绝   /skip 跳过问题
离开   Ctrl+C 中止当前轮次   连按两次 Ctrl+C、Ctrl+D 或 /quit 退出终端"""
_PICKERS = {
    "/resume",
    "/model",
    "/thinking",
    "/approval",
    "/fork",
    "/queue",
    "/actions",
    "/settings",
}
_NAV = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "5~": "page-up",
    "6~": "page-down",
    "3~": "delete",
    "H": "home",
    "F": "end",
    "1~": "home",
    "4~": "end",
    "1;5H": "ctrl-home",
    "1;5~": "ctrl-home",
    "1;5F": "ctrl-end",
    "4;5~": "ctrl-end",
    "Z": "backtab",
    "13;2u": "\n",
    "13;5u": "\n",
    "27;2;13~": "\n",
    "27;5;13~": "\n",
}
_CSI = re.compile(r"\x1b(?:\[|O)([0-9;]*[~A-Za-z])")
_MOUSE = re.compile(r"\x1b\[<([0-9]{1,3});([0-9]{1,6});([0-9]{1,6})([Mm])")
_BACK_TO_END = "↓ 回底 Ctrl+End"
# 运行中不当作插话发给模型, 由 _submit 直接走命令分派.
_UNSTEERED_COMMANDS = frozenset({"/settings", "/compact", "/cmd", "/plan", "/commands", "/reload"})


def _reply(client: Client, session: str, pending: Row, text: str) -> None:
    request_id = str(pending["request_id"])
    if pending.get("kind") == "approval":
        if text not in ("/allow", "/deny"):
            raise ClientError("输入 /allow 仅允许本次, 或 /deny 拒绝")
        client.respond(session, request_id, "allow_once" if text == "/allow" else "deny")
    elif text == "/skip":
        client.respond(session, request_id, "skip")
    else:
        options = pending.get("options")
        if (
            isinstance(options, list)
            and options
            and text not in options
            and text.isdecimal()
            and len(text) <= 6
            and 1 <= int(text) <= len(options)
        ):
            text = str(options[int(text) - 1])
        client.respond(session, request_id, "answer", text)


def _usage(stats: Row, *, compact: bool = False, footer: bool = False) -> str:
    used, window = stats.get("context_tokens"), stats.get("context_window")
    parts: list[str] = []
    if isinstance(used, int):
        percent = f" {used / window:.0%}" if isinstance(window, int) and window > 0 else ""
        if compact:
            return f"上下文{percent}" if percent else f"上下文 {used:,}"
        parts.append(f"上下文{percent} {used:,}" + (f"/{window:,}" if percent else ""))
    if footer and (stats.get("input") or stats.get("output")):
        parts.append(f"↑{stats.get('input', 0)} ↓{stats.get('output', 0)}")
    elif stats.get("total"):
        parts.append(f"总计 {stats['total']}")
    if isinstance(speed := stats.get("tokens_per_second"), (int, float)):
        parts.append(f"{speed:.1f} tok/s")
    return "  ".join(parts)


def _welcome(width: int, expanded: bool) -> list[str]:
    brand = paint(clip(" τ tao", width), "1;36")
    release = paint(clip(_VERSION, width - 6), "90")
    hints = "Enter 发送 · Ctrl+J 换行 · / 命令 · Ctrl+O 更多 · Ctrl+D 退出"
    shortcuts = "/resume 继续会话 · /model 选择模型 · /help 查看快捷键"
    if width < 64:
        hints = "Enter 发送 · Ctrl+J 换行\n/ 命令 · Ctrl+O 更多"
        shortcuts = "/resume · /model · /help"
    return [
        "",
        brand + release,
        *(paint(" " + line, "90") for line in wrap(_HELP if expanded else hints, width - 2)),
        "",
        paint(clip(" " + shortcuts, width), "90"),
    ]


def _footer(s: Snapshot, width: int) -> list[str]:
    mode = clip(s.approval, width)
    path_width = max(0, width - cells(mode) - (2 if mode else 0))
    path = clean(s.cwd).replace("\n", " ")
    if cells(path) > path_width:
        path = clip("…" + clip(path[::-1], path_width - 1)[::-1], path_width)
    directory = path + " " * (width - cells(path) - cells(mode)) + mode
    model = " • ".join(filter(None, (s.model, s.thinking)))
    usage = _usage(s.stats, footer=True)
    window = s.stats.get("context_window")
    if not usage and isinstance(window, int) and window > 0:
        usage = f"上下文 0% / {window:,}" if not s.messages else f"窗口 {window:,}"
    if cells(usage + model) + 2 > width:
        usage = _usage(s.stats, compact=True) or usage
    if s.provider and cells(usage + model + s.provider) + 5 <= width:
        model = f"({s.provider}) {model}"
    left = clip(usage, width)
    right = clip(model, width - cells(left) - (2 if left else 0))
    gap = " " * (width - cells(left) - cells(right))
    return [paint(directory, "90"), paint(left + gap + right, "90")]


def _status(s: Snapshot) -> tuple[str, str]:
    phase = "执行中" if s.running else ""
    hint = "Enter 排队   /queue 队列   Ctrl+C 中止" if s.running and s.can_steer else ""
    if s.pending:
        if s.pending["kind"] == "approval":
            phase, hint = "待审批", "↑↓ 选择   Enter 确认   PgUp 查看参数"
        else:
            phase, hint = (
                "待回答",
                "↑↓ 选择或输入序号   直接输入其他内容作为自定义回答   /skip 跳过"
                if s.pending.get("options")
                else "输入回答   /skip 跳过",
            )
    elif s.running and s.issue and s.issue.get("phase") == "retrying":
        phase = str(s.issue.get("description") or s.issue.get("message") or "重试中")
    parents = {str(t["parent_id"]) for t in s.tasks if t.get("parent_id")}
    leaves = [t for t in s.tasks if t.get("id") not in parents]
    if leaves:
        done = sum(t.get("status") == "completed" for t in leaves)
        phase += f"   任务 {done}/{len(leaves)}"
    if s.queued:
        phase += f"   排队 {len(s.queued)}"
    return phase.strip(), hint


@dataclass
class _Screen:
    snapshot: Snapshot
    scroll: int = 0
    notice: str = ""
    setting_status: str = ""
    ids: list[str] = field(default_factory=list[str])
    drafts: dict[str, Editor] = field(default_factory=dict[str, Editor])
    reply: Editor = field(default_factory=Editor)
    menu: Picker | None = None
    answers: Picker | None = field(init=False)
    _exit_until: float = 0
    editing: str = ""
    show_thinking: bool = False
    expand_tools: bool = False
    _transcript: Transcript = field(default_factory=Transcript)
    _rows: list[str] = field(default_factory=list[str])
    _width: int = 0
    _page_size: int = 0
    _history_size: int = 0
    _pinned: int | None = None
    _bottom_row: int = 0
    _anchor: int | None = None
    _commands: list[Row] = field(init=False)

    def __post_init__(self) -> None:
        self._commands = catalog(self.snapshot.commands)
        self.answers = reply_picker(self.snapshot.pending)

    @property
    def editor(self) -> Editor:
        if self.editing or self.snapshot.pending:
            return self.reply
        return self.drafts.setdefault(self.snapshot.session_id, Editor())

    def update(self, snapshot: Snapshot) -> None:
        old = self.snapshot
        if old == snapshot:
            return
        self.snapshot = snapshot
        self._width = 0
        if old.commands is not snapshot.commands:
            self._commands = catalog(snapshot.commands)
        if old.session_id != snapshot.session_id or (old.pending or {}).get("request_id") != (
            snapshot.pending or {}
        ).get("request_id"):
            self.scroll = 0
            self.notice = self.setting_status = ""
            self.reply.clear()
            self.answers = reply_picker(snapshot.pending)
            self._anchor = self._pinned = None
            self._bottom_row = 0
            if old.session_id != snapshot.session_id:
                self._transcript.reset_folds()
                self._exit_until = 0
            self.editing = ""
            self.menu = None
        elif old.turn_id != snapshot.turn_id and self.menu and self.menu.command == "/queue":
            self.menu = None

    def _select(self, client: Client, menu: Picker) -> str:
        s = self.snapshot
        item = menu.selected()
        self.menu = None
        if menu.command == "/settings":
            self.menu = picker(client, s, "/" + item.value)
        elif menu.command == "/resume":
            self.update(client.load(item.value))
        elif menu.command == "/fork":
            self.update(client.fork(s.session_id, item.value))
        elif menu.command == "/actions":
            result = client.action(s.session_id, item.value)
            send = result.get("send")
            if isinstance(send, list) and send:
                texts = [str(part.get("text") or "") for part in send if isinstance(part, dict)]
                self.editor.set_text("\n".join(text for text in texts if text))
            return str(result.get("output") or "已执行快捷动作")
        elif menu.command == "/queue":
            if not menu.target:
                self.menu = queue_actions(item)
            elif item.value == "edit":
                self.editing = menu.target.value
                self.reply.set_text(menu.target.label)
            else:
                client.queue(s.session_id, s.turn_id, menu.target.value, item.value)
                return "已" + item.label
        else:
            return self._configure(client, menu.command[1:], item.value)
        return ""

    def _configure(self, client: Client, key: str, value: str) -> str:
        result = client.start(self.snapshot.session_id, f"/settings {key} {value}")
        prefix = key + ": "
        current = next(
            (line for line in (result.output or "").splitlines() if line.startswith(prefix)),
            f"{key}: {value}",
        )
        self.setting_status = current
        return ""

    def _submit(self, client: Client, text: str) -> str:
        s = self.snapshot
        command = text.split(maxsplit=1)[0]
        if self.editing:
            client.queue(s.session_id, s.turn_id, self.editing, "edit", text)
            self.editing = ""
            return "已修改排队消息"
        if text in ("/help", "/hotkeys"):
            return _HELP
        if text == "/cancel":
            if not s.running:
                return "当前没有正在运行的轮次"
            client.cancel(s.session_id, s.turn_id)
            return "已请求中止"
        if s.pending and command not in (
            "/sessions",
            "/new",
            "/load",
            "/resume",
            "/settings",
            "/approval",
            "/model",
            "/thinking",
            "/reload",
        ):
            _reply(client, s.session_id, s.pending, text)
            return ""
        if text in ("/allow", "/deny", "/skip"):
            raise ClientError("当前没有待处理的请求")
        if text in _PICKERS:
            self.menu = picker(client, s, text)
            return ""
        elif command == "/settings" and len(parts := text.split(maxsplit=2)) == 3:
            return self._configure(client, parts[1], parts[2])
        elif text == "/commands":
            return "\n".join(
                ("/cmd " if item["kind"] == "extension" else "")
                + f"{item['name']}   {item.get('description') or ''}"
                for item in self._commands
            )
        elif text == "/session":
            stats = s.stats
            return (
                f"{s.session_id}\n{s.cwd}\n{s.provider}/{s.model}  {s.thinking}  {s.approval}\n"
                f"{_usage(stats)}\n输入 {stats.get('input', 0)}   输出 {stats.get('output', 0)}"
                f"   缓存读取 {stats.get('cache_read', 0)}   写入 {stats.get('cache_write', 0)}"
            )
        elif text == "/tasks":
            return (
                "\n".join(f"{t.get('status')} · {t.get('subject') or t.get('id')}" for t in s.tasks)
                or "暂无任务"
            )
        elif text == "/sessions":
            sessions = client.sessions()
            self.ids = [str(row["id"]) for row in sessions]
            return (
                "\n".join(
                    f"{index}. {session_label(row)}  {row['id']}"
                    for index, row in enumerate(sessions, 1)
                )
                + "\n输入 /load 编号或ID 切换"
            )
        elif text == "/new":
            self.update(client.new())
        elif command == "/load":
            target = text[5:].strip()
            if target.isdecimal() and len(target) <= 6 and 1 <= int(target) <= len(self.ids):
                target = self.ids[int(target) - 1]
            if not target:
                raise ClientError("用法 /load 编号或ID")
            self.update(client.load(target))
        elif s.running and s.can_steer and command not in _UNSTEERED_COMMANDS:
            client.steer(s.session_id, s.turn_id, text)
            return "已加入队列"
        else:
            return client.start(s.session_id, text).output or ""
        return ""

    def key(self, client: Client, key: str, height: int) -> bool:
        if key == "\x04":
            return False
        if not key:
            return True
        if key == "\x03":
            now = time.monotonic()
            if now < self._exit_until:
                return False
            self._exit_until = now + 1.5
        else:
            self._exit_until = 0
        if (
            key == "\r"
            and not self.menu
            and not self.editing
            and self.editor.text.strip() in ("/quit", "/exit")
        ):
            return False
        try:
            self._handle(client, key, height)
        except ClientError as error:
            self.notice = str(error)
        return True

    def _handle(self, client: Client, key: str, height: int) -> None:
        editor = self.editor
        self.setting_status = ""
        if key.startswith("click:"):
            _, x, y = key.split(":")
            row = int(y)
            if row == 1 and self._pinned is not None:
                key = "ctrl-home"
            elif row == self._bottom_row and int(x) <= cells("─ " + _BACK_TO_END):
                key = "ctrl-end"
            else:
                start = max(0, self._history_size - self.scroll - self._page_size)
                if 1 <= row <= self._page_size and self._transcript.toggle(start + row - 1):
                    self._width = 0
                    self._anchor = start + int(row == self._page_size and row > 1)
                return
        if key == "ctrl-home":
            if self._pinned is not None:
                self._anchor = self._pinned
            return
        if key == "ctrl-end":
            self._anchor = None
            self.scroll = 0
            return
        if key in ("page-up", "page-down", "wheel-up", "wheel-down"):
            step = self._page_size or height
            step = max(1, step - 1)
            if key.startswith("wheel-"):
                step = min(3, step)
            self.scroll = max(0, self.scroll + (step if key.endswith("up") else -step))
            return
        if self.menu:
            if key in ("\x1b", "\x03"):
                self.menu = None
                self.notice = ""
            elif key == "\r" and height >= 5:
                self.notice = self._select(client, self.menu)
            else:
                self.menu.key(key)
            return
        if key == "\x0f":
            self.expand_tools = not self.expand_tools
            self._transcript.reset_folds()
            self._width = 0
        elif key == "\x14":
            self.show_thinking = not self.show_thinking
            self._width = 0
        elif key == "\x0c":
            self.menu = picker(client, self.snapshot, "/model")
        elif key == "backtab":
            level = self.snapshot.thinking
            idx = THINKING_LEVELS.index(level) + 1 if level in THINKING_LEVELS else 0
            self.notice = self._configure(
                client, "thinking", THINKING_LEVELS[idx % len(THINKING_LEVELS)]
            )
        elif self.editing and key in ("\x1b", "\x03"):
            self.editing = ""
            self.reply.clear()
            self.notice = ""
        elif key == "\x03":
            self.scroll = 0
            self.notice = self._submit(client, "/cancel") if self.snapshot.running else ""
            if editor is not self.reply:
                editor.remember(editor.text)
            editor.clear()
            if self.answers:
                self.answers.index = -1
        elif key == "\r":
            text = editor.text.strip()
            pending = self.snapshot.pending
            if not text and pending and self.answers and self.answers.index >= 0:
                if height < 5:
                    return
                value = self.answers.selected().value
                if pending["kind"] == "approval":
                    _reply(client, self.snapshot.session_id, pending, value)
                else:
                    client.respond(
                        self.snapshot.session_id, str(pending["request_id"]), "answer", value
                    )
                self.answers.index = -1
                self.notice = ""
                return
            if (
                editor is not self.reply
                and editor.cursor == len(editor.text)
                and text.startswith("/")
                and (not any(ch.isspace() for ch in text) or text.startswith("/cmd "))
            ):
                suggestions = editor.suggestions(self._commands, 1)
                if suggestions and (selected := suggestions[0][1]) != text:
                    if selected not in _PICKERS:
                        editor.key("\t", self._commands)
                        return
                    text = selected
            if text:
                self.scroll = 0
                remember = editor is not self.reply
                self.notice = self._submit(client, text)
                if remember:
                    editor.remember(text)
                editor.clear()
        elif self.answers and not editor.text and key in ("up", "down", "\t", "\x1b"):
            if key == "\x1b":
                self.answers.index = -1
            else:
                self.answers.key(key)
            self.scroll = 0
            self.notice = ""
        elif key.startswith("paste:") and (self.snapshot.pending or {}).get("kind") == "approval":
            if self.answers:
                self.answers.index = -1
            self.notice = "请手动输入 /allow 或 /deny"
        elif editor.key(key, [] if self.snapshot.pending else self._commands):
            if self.answers:
                self.answers.index = -1
        elif key in ("up", "down"):
            self.scroll = max(0, self.scroll + (1 if key == "up" else -1))
        elif key == "\x1b":
            self.scroll = 0
            self.notice = ""

    def _history(self, width: int) -> list[str]:
        if self._width != width:
            self._rows = self._transcript.render(
                self.snapshot,
                width,
                show_thinking=self.show_thinking,
                expand_tools=self.expand_tools,
            )
            self._width = width
        if self.notice:
            return self._rows + [paint(line, "33") for line in wrap(self.notice, width)]
        if not self.menu and self.answers and self.answers.index >= 0:
            label = self.answers.selected().label
            if cells(label) + 2 > width or "\n" in label:
                return self._rows + [paint(line, "36") for line in wrap(label, width)]
        return self._rows

    def layout(self, width: int, height: int) -> tuple[list[str], str]:
        s = self.snapshot
        phase, hint = _status(s)
        if self.setting_status:
            hint = self.setting_status
        editor = self.menu.query if self.menu else self.editor
        footer = _footer(s, width) if height >= (9 if s.pending or self.menu else 6) else []
        budget = height - len(footer) - 2
        lines, row, col = editor.viewport(width - 1, min(8, max(1, budget // 2)))
        limit = min(5, max(0, budget - len(lines) - 1))
        options: list[str] = []
        if self.menu:
            title = self.menu.target.label if self.menu.target else self.menu.command
            hint = f"{title}   ↑↓ 选择   Enter 确认   Esc 返回"
            options = self.menu.lines(width, limit)
        elif self.answers:
            options = self.answers.lines(width, limit)
        elif not s.pending:
            options = [
                option(active, name, desc, width)
                for active, name, desc in editor.suggestions(self._commands, limit)
            ]
            if self.editing:
                hint = "编辑排队消息   Enter 保存   Esc 放弃"
            elif options:
                hint = "↑↓ 选择   Enter 确认   Tab 或空格补全   Esc 收起"
        if not limit and (self.menu or self.answers):
            phase, hint = "请增高终端", ""
        editor_top = budget - len(lines) - len(options)
        available = editor_top
        status: list[str] = []
        if s.running and s.issue and not s.pending and cells(phase) + 3 > width:
            status = wrap(phase, width)[: max(0, available - 1)]
            if status:
                phase = ""
                available -= len(status)
        live = preview(s, width, show_thinking=self.show_thinking) if available >= 2 else ""
        if live:
            available -= 1
        history = self._history(width)
        if self._anchor is not None:
            self.scroll = len(history) - available - self._anchor
            self._anchor = None
        elif self.scroll and self._history_size:
            self.scroll += len(history) - self._history_size + self._page_size - available
        self._history_size = len(history)
        self._page_size = max(1, available)
        self.scroll = max(0, min(self.scroll, len(history) - available))
        if self.scroll:
            phase, hint = _BACK_TO_END, f"还有 {self.scroll} 行   {phase}"
        end = len(history) - self.scroll
        start = max(0, end - available)
        visible = history[start:end]
        self._bottom_row = editor_top + 1 if self.scroll and not self._exit_until else 0
        self._pinned = None
        if available >= 2 and (prompt := self._transcript.prompt_before(start)):
            self._pinned, text = prompt
            hint_key = "  Ctrl+Home " if width >= 28 else ""
            summary = clip(" ↑ " + text[:width], width - cells(hint_key))
            gap = " " * (width - cells(summary) - cells(hint_key))
            visible[0] = paint(summary + gap + hint_key, "1;97;48;5;24")
        if not history and not s.running:
            visible = _welcome(width, self.expand_tools)[:available]
        color = "33" if s.pending or self.editing else _BORDER.get(s.thinking, "90")
        if self._exit_until:
            phase, hint = "再按 Ctrl+C 退出", ""
        label = "   ".join(filter(None, (phase, hint)))
        top = clip(f"─ {label} " if label else "", width)
        layout = [
            *visible,
            *([""] * (available - len(visible))),
            *([live] if live else []),
            *(paint(line, "33") for line in status),
            paint(top + "─" * (width - cells(top)), color),
            *(" " + line for line in lines),
            paint("─" * width, color),
            *options,
            *footer,
        ]
        return layout, f"\x1b[{editor_top + row + 2};{col + 2}H"

    def frame(self, width: int, height: int) -> str:
        rows, cursor = self.layout(width, height)
        return _redraw([], rows, cursor)


def _redraw(previous: list[str], rows: list[str], cursor: str) -> str:
    changed = "".join(
        f"\x1b[{i + 1};1H\x1b[2K{row}"
        for i, row in enumerate(rows)
        if i >= len(previous) or previous[i] != row
    )
    return "\x1b[?2026h\x1b[?25l" + changed + "\x1b[?25h\x1b[?2026l" + cursor


@contextmanager
def _keyboard() -> Generator[Callable[[], str]]:
    if os.name == "nt":
        crt = import_module("msvcrt")
        win = import_module("win32console")
        console = win.GetStdHandle(win.STD_OUTPUT_HANDLE)
        mode = console.GetConsoleMode()
        console.SetConsoleMode(mode | 4)

        def read_windows() -> str:
            if not crt.kbhit():
                time.sleep(0.05)
                return ""
            char = crt.getwch()
            if char in ("\0", "\xe0"):
                code = {
                    "H": "A",
                    "P": "B",
                    "K": "D",
                    "M": "C",
                    "I": "5~",
                    "Q": "6~",
                    "G": "H",
                    "O": "F",
                    "w": "1;5H",
                    "u": "1;5F",
                    "S": "3~",
                }
                return "\x1b[" + code.get(crt.getwch(), "~")
            return char

        try:
            yield read_windows
        finally:
            console.SetConsoleMode(mode)
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def read_posix() -> str:
            if not select.select([fd], [], [], 0.1)[0]:
                return ""
            data = os.read(fd, 4096)
            if not data:
                raise EOFError
            return decoder.decode(data)

        previous = tty.setraw(fd)
        try:
            yield read_posix
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, previous)


def _mouse_key(button: int, x: int, y: int) -> str:
    if button in (64, 65):
        return "wheel-up" if button == 64 else "wheel-down"
    return f"click:{x}:{y}" if button == 0 and x > 0 and y > 0 else ""


def _keys(read: Callable[[], str]) -> Iterator[str]:
    buffer = ""
    while True:
        try:
            chunk = read()
        except KeyboardInterrupt:
            buffer = ""
            yield "\x03"
            continue
        buffer += chunk
        while buffer:
            if buffer.startswith("\x1b[200~"):
                value, marker, tail = buffer[6:].partition("\x1b[201~")
                if not marker:
                    break
                buffer = tail
                yield "paste:" + clean(value.replace("\r\n", "\n").replace("\r", "\n"))
            elif buffer.startswith(("\x1b\r", "\x1b\n")):
                buffer = buffer[2:]
                yield "\n"
            elif buffer.startswith("\x1b[M"):
                if len(buffer) < 6:
                    break
                button, x, y = (ord(ch) - 32 for ch in buffer[3:6])
                buffer = buffer[6:]
                yield _mouse_key(button, x, y)
            elif mouse := _MOUSE.match(buffer):
                buffer = buffer[mouse.end() :]
                if mouse[4] == "M":
                    yield _mouse_key(int(mouse[1]), int(mouse[2]), int(mouse[3]))
            elif result := _CSI.match(buffer):
                buffer = buffer[result.end() :]
                yield _NAV.get(result[1], "")
            elif buffer[0] == "\x1b" and chunk and len(buffer) < 24:
                break
            else:
                yield buffer[0]
                buffer = buffer[1:]
        yield ""


class _LocalClient(Client):
    def __init__(self, app: WebApp) -> None:
        self.app = app

    def _call(self, method: str, **params: JsonValue) -> Row:
        try:
            return self.app.client_request({"method": method, **params})
        except WebRequestError as error:
            raise ClientError(str(error)) from error


def run_tui(source: Client | ServeOptions) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("TUI 需要交互式终端", file=sys.stderr)
        return 2
    if isinstance(source, Client):
        return _run_screen(source)
    try:
        with closing(build_app(source, manual_review=False)) as app:
            return _run_screen(_LocalClient(app))
    except ProviderError as error:
        print(error, file=sys.stderr)
        return 2


def _run_screen(client: Client) -> int:
    previous_skills = client.include_skills
    try:
        client.include_skills = True
        screen = _Screen(client.snapshot())
        with _keyboard() as read:
            sys.stdout.write("\x1b[?1049h\x1b[?2004h\x1b[?1000h\x1b[?1006h")
            try:
                next_poll = time.monotonic() + 0.5
                previous: list[str] = []
                position = ""
                disconnected = ""
                size = None
                dirty = True
                keys = _keys(read)
                while True:
                    if screen._exit_until and time.monotonic() >= screen._exit_until:
                        screen._exit_until = 0
                        dirty = True
                    if time.monotonic() >= next_poll:
                        try:
                            snapshot = client.snapshot(screen.snapshot)
                            if disconnected and screen.notice == disconnected:
                                screen.notice = ""
                                dirty = True
                            disconnected = ""
                            dirty |= screen.snapshot != snapshot
                            screen.update(snapshot)
                        except ClientError as error:
                            disconnected = screen.notice = str(error)
                            dirty = True
                        next_poll = time.monotonic() + (0.15 if screen.snapshot.running else 1)
                    dimensions = shutil.get_terminal_size()
                    height = max(3, dimensions.lines)
                    if dirty or size != dimensions:
                        if size != dimensions:
                            previous = []
                            size = dimensions
                        rows, cursor = screen.layout(max(8, dimensions.columns - 1), height)
                        if rows != previous or cursor != position:
                            sys.stdout.write(_redraw(previous, rows, cursor))
                            sys.stdout.flush()
                            previous, position = rows, cursor
                    key = next(keys)
                    dirty = bool(key)
                    if not screen.key(client, key, height):
                        return 0
                    if key in ("\r", "backtab", "\x03"):
                        next_poll = 0
            finally:
                sys.stdout.write("\x1b[?2026l\x1b[?25h\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[?1049l")
                sys.stdout.flush()
    except (EOFError, KeyboardInterrupt):
        return 0
    except (OSError, ClientError) as error:
        print(clean(str(error)), file=sys.stderr)
        return 2
    finally:
        client.include_skills = previous_skills
