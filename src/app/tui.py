"""全屏终端。独立运行, 或通过 attach 连接已有服务。"""

from __future__ import annotations

import base64
import codecs
import os
import re
import select
import shutil
import sys
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path

from ai.message import JsonValue
from ai.providers.config import ProviderError

from .client import Client, ClientError, Row, Snapshot
from .commands_lead import LEAD_HELP, lead_action, lead_text
from .repl import THINKING_LEVELS
from .tui_cells import cells, clean, clip, paint, wrap
from .tui_editor import Editor
from .tui_media import Attachment, clipboard_image, pick_file, selected_file
from .tui_menu import (
    Choice,
    Panel,
    Picker,
    catalog,
    option,
    picker,
    queue_actions,
    queue_label,
    reply_picker,
    rewind_prompt,
    session_label,
    settings_choices,
)
from .tui_render import Anchor, Transcript, brand
from .web import ServeOptions, WebApp, WebRequestError
from .web.inputs import MAX_IMAGES
from .web.server import build_app
from .worktrees import branch_status

_BORDER = {"low": "36", "medium": "34", "high": "35"}
_HELP = f"""/resume 继续会话 · /model 选择模型 · /help 查看快捷键
输入   / 命令   Tab 或空格补全   ↑↓ 选项、移动或历史
附件   Alt+V 或 Ctrl+V 粘贴图片   @file 选择文件   Ctrl+X 移除最后一个附件
详情   Ctrl+G 选择折叠项   Ctrl+T 全部思考   Ctrl+O 全部工具与注入   Ctrl+/ 帮助
回顾   Ctrl+R 搜索提问   Enter 跳转   Ctrl+Y 复用提问   Ctrl+Q 引用回答
回退   空闲时连按两次 Esc 或输入 /rewind   回退到所选提问之前
设置   /settings  ↑↓ 选择   ←→ 切换值   Enter 查看选项
编辑   Ctrl+A/E 行首/行尾   Ctrl+B/F 左右   Ctrl+U/K 删到行首/行尾   Ctrl+W 删前一个词
发送   Enter 发送或排队   Ctrl+J / Shift+Enter 换行   Ctrl+↑ 取回队尾   /queue 管理队列
中止   Esc 或 Ctrl+C 中止当前轮次   有排队消息时立即开始下一轮
浏览   PgUp/PgDn 翻页   Ctrl+Home 回到提问   Ctrl+End 回底
鼠标   滚轮翻阅对话   点击预览展开或收起   F2 切换文本拖选
复制   /copy 复制上一条助手回复, 需终端支持 OSC 52
会话   /new 新建   /resume 切换   /fork 分支   /session 用量   /compact 压缩
领队   {LEAD_HELP}
模型   Ctrl+L 选择模型   Shift+Tab 切换思考档位   /settings 当前配置与沙箱
审批   /approval 选择会话模式   /settings approval inherit 恢复继承
       /settings workspace_approval <模式|inherit>   /settings default_approval <模式>
       运行中审批和沙箱等本轮结束后生效
扩展   /actions 快捷动作   /cmd 名字   /skill:名字   /commands 查看目录
重载   /reload 重新加载扩展与技能
执行   /tasks 任务   /allow 仅允许本次   /deny 拒绝   /skip 跳过问题
离开   连按两次 Ctrl+C、Ctrl+D 或 /quit 退出终端"""
_PICKERS = {
    "/resume",
    "/model",
    "/thinking",
    "/approval",
    "/fork",
    "/rewind",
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
    "1;5A": "ctrl-up",
    "1;5H": "ctrl-home",
    "1;5~": "ctrl-home",
    "1;5F": "ctrl-end",
    "4;5~": "ctrl-end",
    "Z": "backtab",
    "Q": "mouse-mode",
    "12~": "mouse-mode",
    "47;5u": "\x1f",
    "27;5;47~": "\x1f",
    "118;3u": "alt-v",
    "27;3;118~": "alt-v",
    "13;2u": "\n",
    "13;5u": "\n",
    "27;2;13~": "\n",
    "27;5;13~": "\n",
}
_CSI = re.compile(r"\x1b(?:\[|O)([0-9;]*[~A-Za-z])")
_MOUSE = re.compile(r"\x1b\[<([0-9]{1,3});([0-9]{1,6});([0-9]{1,6})([Mm])")
_BACK_TO_END = "[↓ 回底 Ctrl+End]"
_MOUSE_ON = "\x1b[?1000h\x1b[?1006h"
_MOUSE_OFF = "\x1b[?1006l\x1b[?1000l"
# 运行中不当作插话发给模型, 由 _submit 直接走命令分派.
_UNSTEERED_COMMANDS = frozenset({"/settings", "/compact", "/cmd", "/plan", "/commands", "/reload"})


def _copy_reply(messages: list[Row]) -> str:
    for message in reversed(messages):
        text = message.get("text")
        if message.get("role") == "assistant" and isinstance(text, str) and text.strip():
            payload = base64.b64encode(text.encode()).decode("ascii")
            sys.stdout.write(f"\x1b]52;c;{payload}\x07")
            sys.stdout.flush()
            return "已请求终端复制助手回复, 需支持 OSC 52"
    return "暂无可复制的助手回复"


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
            return f"上下文{percent}" if percent else ""
        if footer:
            if percent:
                parts.append(f"上下文{percent}")
        else:
            parts.append(f"上下文{percent} {used:,}" + (f"/{window:,}" if percent else ""))
    if footer and (stats.get("input") or stats.get("output")):
        parts.append(f"↑{stats.get('input', 0)} ↓{stats.get('output', 0)}")
    elif stats.get("total"):
        parts.append(f"总计 {stats['total']}")
    if isinstance(speed := stats.get("tokens_per_second"), (int, float)):
        parts.append(f"{speed:.1f} tok/s")
    return "  ".join(parts)


def _welcome(width: int, cwd: str, started: str) -> list[str]:
    top, middle, bottom = brand()
    return [
        top,
        middle + paint(clip("    " + started, width - 4), "90"),
        bottom + paint(clip("  " + cwd, width - 6), "90"),
    ]


def _footer(s: Snapshot, width: int, branch: str = "") -> list[str]:
    mode = clip(("领队 · " if s.leader else "") + s.approval, width)
    path_width = max(0, width - cells(mode) - (2 if mode else 0))
    suffix = clip(f"  ▸ ⎇ {branch}", path_width - 8) if branch and path_width >= 18 else ""
    path_width -= cells(suffix)
    path = clean(s.cwd).replace("\n", " ")
    if cells(path) > path_width:
        path = clip("…" + clip(path[::-1], path_width - 1)[::-1], path_width)
    path += suffix
    directory = path + " " * (width - cells(path) - cells(mode)) + mode
    model = " • ".join(filter(None, (s.model, s.thinking)))
    usage = _usage(s.stats, footer=True)
    window = s.stats.get("context_window")
    if not usage and isinstance(window, int) and window > 0 and not s.messages:
        usage = "上下文 0%"
    if cells(usage + model) + 2 > width:
        usage = _usage(s.stats, compact=True) or usage
    if s.provider and cells(usage + model + s.provider) + 5 <= width:
        model = f"({s.provider}) {model}"
    left = clip(usage, width)
    right = clip(model, width - cells(left) - (2 if left else 0))
    gap = " " * (width - cells(left) - cells(right))
    return [paint(directory, "90"), paint(left + gap + right, "90")]


def _status(s: Snapshot) -> tuple[str, str]:
    if s.compacting:
        phase, hint = "正在压缩", "Esc 中止"
    else:
        phase = "执行中" if s.running else ""
        hint = "Esc 中止" if s.running else ""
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
        if not s.pending:
            hint = f"{hint}   Ctrl+↑ 取回队尾   /queue 管理".strip()
        phase += f"   排队 {len(s.queued)}"
    elif s.running and s.can_steer and not s.pending:
        hint += "   Enter 排队   /queue 队列"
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
    panel: Panel | None = None
    mouse: bool = True
    branch: str = ""
    started: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M"))
    answers: Picker | None = field(init=False)
    _exit_until: float = 0
    _esc_until: float = 0
    editing: str = ""
    show_thinking: bool = False
    expand_tools: bool = False
    _transcript: Transcript = field(default_factory=Transcript)
    _page_size: int = 0
    _history_size: int = 0
    _pinned: int | None = None
    _process_pin: int | None = None
    _bottom_row: int = 0
    _anchor: int | None = None
    _details: list[Anchor] = field(default_factory=list[Anchor])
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
        result = snapshot.compaction_result
        if result is not None and (old.compaction_result or {}).get("id") != result.get("id"):
            text = result.get("text")
            if isinstance(text, str) and text:
                self.notice = text
        if self.notice == "已加入队列" or (
            self.notice == "已请求中止"
            and (not snapshot.running or old.turn_id != snapshot.turn_id)
        ):
            self.notice = ""
        if snapshot.running:
            self._esc_until = 0
        if old.commands is not snapshot.commands:
            self._commands = catalog(snapshot.commands)
        if old.session_id != snapshot.session_id or (old.pending or {}).get("request_id") != (
            snapshot.pending or {}
        ).get("request_id"):
            self.scroll = 0
            self.notice = self.setting_status = ""
            self.reply.clear()
            self.answers = reply_picker(snapshot.pending)
            self._anchor = self._pinned = self._process_pin = None
            self._bottom_row = 0
            if old.session_id != snapshot.session_id:
                self.show_thinking = self.expand_tools = False
                self._details.clear()
                self._exit_until = 0
            self._esc_until = 0
            self.editing = ""
            self.menu = None
            self.panel = None
        elif old.turn_id != snapshot.turn_id and self.menu and self.menu.command == "/queue":
            self.menu = None

    def _select(self, client: Client, menu: Picker) -> str:
        s = self.snapshot
        item = menu.selected()
        self.menu = None
        if menu.command in ("回顾", "详情"):
            detail = menu.command == "详情"
            anchor = self._details[int(item.value)] if detail else Anchor(item.value, "prompt")
            row = self._transcript.locate(anchor)
            current = self._transcript.anchor(row) if row is not None else None
            if row is None or not current or current.section != anchor.section:
                return "会话已更新, 请重新选择"
            if detail:
                self._transcript.toggle(row)
                row = max(0, row - 1)
            self._anchor = row
        elif menu.command == "/settings":
            self.menu = self._values(client, item.value, item.current)
        elif menu.command == "/resume":
            self.update(client.load(item.value))
        elif menu.command == "/fork":
            self.update(client.fork(s.session_id, item.value))
        elif menu.command == "/rewind":
            prompt = rewind_prompt(s.messages, item.value)
            self.update(client.rewind(s.session_id, item.value))
            editor = self.editor
            editor.set_text(prompt)
            editor.cursor = len(editor.text)
            return "已回退, 可修改后重发"
        elif menu.command == "/actions":
            result = client.action(s.session_id, item.value)
            send = result.get("send")
            if isinstance(send, list) and send:
                texts = [str(part.get("text") or "") for part in send if isinstance(part, dict)]
                self.editor.set_text("\n".join(text for text in texts if text))
            output = str(result.get("output") or "已执行快捷动作")
            if "\n" in output:
                self.panel = Panel(menu.command, output)
            else:
                return output
        elif menu.command == "/queue":
            if not menu.target:
                self.menu = queue_actions(item)
            elif item.value == "edit":
                self.editing = menu.target.value
                self.reply.set_text(menu.target.current)
            else:
                client.queue(s.session_id, s.turn_id, menu.target.value, item.value)
                return "已" + item.label
        else:
            return self._configure(client, menu.command[1:], item.value)
        return ""

    def _values(self, client: Client, key: str, current: str) -> Picker:
        values = picker(client, self.snapshot, "/" + key)
        for index, choice in enumerate(values.choices):
            if choice.value == current:
                values.index = index
                break
        return values

    def _configure(self, client: Client, key: str, value: str) -> str:
        result = client.start(self.snapshot.session_id, f"/settings {key} {value}")
        if self.menu and self.menu.command == "/settings":
            menu = self.menu
            menu.choices = settings_choices(result.output or f"{key}: {value}")
            menu.index = min(menu.index, max(0, len(menu.matches()) - 1))
        prefix = key + ": "
        current = next(
            (line for line in (result.output or "").splitlines() if line.startswith(prefix)),
            f"{key}: {value}",
        )
        self.setting_status = current
        return ""

    def _take_last(self, client: Client) -> None:
        s = self.snapshot
        item = s.queued[-1]
        editor = self.editor
        count = item.get("image_count")
        attached = sum(bool(a.image_type) for a in editor.attachments)
        if isinstance(count, int) and count + attached > MAX_IMAGES:
            raise ClientError(f"取回后超过 {MAX_IMAGES} 张图片, 请先处理当前草稿")
        text, images = client.take(s.session_id, s.turn_id, str(item["id"]))
        editor.cursor = 0
        for image in images:
            editor.attach(Attachment("排队图片", str(image["data"]), str(image["mime_type"])))
        suffix = "\n" if editor.text[editor.cursor :] else ""
        editor.key("paste:" + text + suffix, [])
        editor.cursor -= len(suffix)
        self.update(replace(s, queued=s.queued[:-1]))
        self.notice = "已取回队尾消息, 可修改后发送"

    def _send_message(self, client: Client, text: str, command: str) -> str:
        s = self.snapshot
        images = [a.payload() for a in self.editor.attachments if a.image_type]
        files = [a.payload() for a in self.editor.attachments if not a.image_type]
        if s.running and files:
            raise ClientError("普通文件暂不支持排队, 请等本轮结束后发送")
        if command not in _UNSTEERED_COMMANDS and not files:
            if s.running and s.can_steer:
                if images and not s.can_submit:
                    raise ClientError("当前服务不支持图片排队, 请升级并重启 tao serve")
                client.steer(s.session_id, s.turn_id, text, images=images)
                return "已加入队列"
            if s.can_submit:
                result = client.submit(s.session_id, text, images=images)
                return (result.output or "") if result else "已加入队列"
        if images or files:
            return client.start(s.session_id, text, images=images, files=files).output or ""
        return client.start(s.session_id, text).output or ""

    def _submit(self, client: Client, text: str) -> str:
        s = self.snapshot
        command = text.split(maxsplit=1)[0] if text else ""
        if self.editing:
            client.queue(s.session_id, s.turn_id, self.editing, "edit", text)
            self.editing = ""
            return "已修改排队消息"
        if text in ("/help", "/hotkeys"):
            self.panel = Panel(text, _HELP)
            return ""
        if command == "/copy":
            return _copy_reply(s.messages) if text == "/copy" else "用法 /copy"
        if text == "/cancel":
            if not s.running and not s.compacting:
                return "当前没有正在运行的轮次"
            client.cancel(s.session_id, s.turn_id)
            return "已请求中止"
        if command == "/lead":
            try:
                action = lead_action(text[5:])
            except ValueError as error:
                raise ClientError(str(error)) from error
            if action == "enter":
                leader = next((row for row in client.sessions() if row.get("leader")), None)
                if leader is None:
                    return "工作区暂无领队, 输入 /lead promote 将当前会话升格"
                self.update(client.load(str(leader["id"])))
                return "已进入工作区领队会话"
            result = client.lead(s.session_id, action)
            if action in ("status", "mail"):
                self.panel = Panel(text, lead_text(action, result))
                return ""
            self.update(client.snapshot())
            return lead_text(action, result)
        if command == "/compact":
            if text != "/compact":
                raise ClientError("用法: /compact")
            if s.running or s.compacting:
                raise ClientError("请在本轮结束后压缩上下文")
            client.compact(s.session_id)
            return ""
        if s.pending and command not in (
            "/commands",
            "/tasks",
            "/session",
            "/sessions",
            "/new",
            "/load",
            "/resume",
            "/rewind",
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
        if text == "/rewind":
            self._open_rewind(client)
            return ""
        if text in _PICKERS:
            self.menu = picker(client, s, text)
            return ""
        elif command == "/settings" and len(parts := text.split(maxsplit=2)) == 3:
            return self._configure(client, parts[1], parts[2])
        elif text == "/commands":
            self.panel = Panel(
                text,
                "\n".join(
                    ("/cmd " if item["kind"] == "extension" else "")
                    + f"{item['name']}   {item.get('description') or ''}"
                    for item in self._commands
                ),
            )
        elif text == "/session":
            stats = s.stats
            self.panel = Panel(
                text,
                f"{s.session_id}\n{s.cwd}\n{s.provider}/{s.model}  {s.thinking}  {s.approval}\n"
                f"{_usage(stats)}\n输入 {stats.get('input', 0)}   输出 {stats.get('output', 0)}"
                f"   缓存读取 {stats.get('cache_read', 0)}   写入 {stats.get('cache_write', 0)}",
            )
        elif text == "/tasks":
            self.panel = Panel(
                text,
                "\n".join(f"{t.get('status')} · {t.get('subject') or t.get('id')}" for t in s.tasks)
                or "暂无任务",
            )
        elif text == "/sessions":
            sessions = client.sessions()
            self.ids = [str(row["id"]) for row in sessions]
            self.panel = Panel(
                text,
                "\n".join(
                    f"{index}. {session_label(row)}  {row['id']}"
                    for index, row in enumerate(sessions, 1)
                )
                + "\n输入 /load 编号或ID 切换",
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
        else:
            output = self._send_message(client, text, command)
            self.editor.clear()
            if output and (command == "/cmd" or "\n" in output):
                self.panel = Panel(command, output)
            else:
                return output
        return ""

    def _open_rewind(self, client: Client) -> None:
        menu = picker(client, self.snapshot, "/rewind")
        self.notice = ""
        self.menu = menu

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
        if key != "\x1b":
            self._esc_until = 0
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
        esc_until = self._esc_until if key == "\x1b" else 0
        if key == "\x1b":
            self._esc_until = 0
        self.setting_status = ""
        if key == "mouse-mode":
            self.mouse = not self.mouse
            self.setting_status = (
                "滚轮与点击已开启 · F2 拖选文本" if self.mouse else "拖选文本 · F2 恢复滚轮与点击"
            )
            return
        if key == "\x1f":
            self.panel = (
                None
                if self.panel and self.panel.title in ("/help", "/hotkeys")
                else Panel("/help", _HELP)
            )
            return
        if self.panel:
            if self.panel.scroll(key):
                return
            self.panel = None
            if key in ("\x1b", "\r"):
                return
        if key.startswith("click:"):
            _, x, y = key.split(":")
            row = int(y)
            if row == 1 and self._pinned is not None:
                key = "ctrl-home"
            elif row == 1 + int(self._pinned is not None) and self._process_pin is not None:
                self._transcript.toggle(self._process_pin)
                self._anchor = max(0, self._process_pin - int(self._pinned is not None))
                return
            elif row == self._bottom_row and int(x) <= cells("─ " + _BACK_TO_END):
                key = "ctrl-end"
            else:
                start = max(0, self._history_size - self.scroll - self._page_size)
                if 1 <= row <= self._page_size and self._transcript.toggle(start + row - 1):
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
            step = max(1, step - 1 - int(self._process_pin is not None))
            if key.startswith("wheel-"):
                step = min(3, step)
            self.scroll = max(0, self.scroll + (step if key.endswith("up") else -step))
            return
        if not self.menu and editor is not self.reply and key in ("\x12", "\x07"):
            self.notice = ""
            if key == "\x12":
                choices = [Choice(k, text) for k, text in self._transcript.prompts()]
                self.menu = Picker("回顾", choices)
            else:
                details = list(self._transcript.details())
                self._details = [anchor for anchor, _ in details]
                choices = [Choice(str(i), label) for i, (_, label) in enumerate(details)]
                self.menu = Picker("详情", choices)
            return
        if self.menu:
            if key in ("\x1b", "\x03"):
                self.menu = None
                self.notice = ""
            elif self.menu.command == "回顾" and key in ("\x19", "\x11") and height >= 5:
                answer = key == "\x11"
                text = self._transcript.message(self.menu.selected().value, answer=answer)
                if not text:
                    self.setting_status = "没有可复用的文字"
                    return
                if answer:
                    text = "\n".join("> " + line for line in text.splitlines()) + "\n"
                separator = "\n" if editor.cursor and editor.text[editor.cursor - 1] != "\n" else ""
                editor.key("paste:" + separator + text, [])
                self.menu = None
                self.setting_status = "已插入草稿, 未发送"
            elif self.menu.command == "/settings" and key in ("left", "right") and height >= 5:
                item = self.menu.selected()
                values = self._values(client, item.value, item.current)
                values.key("down" if key == "right" else "up")
                self.notice = self._configure(client, item.value, values.selected().value)
            elif key == "\r" and height >= 5:
                self.notice = self._select(client, self.menu)
            else:
                self.menu.key(key)
            return
        if editor is not self.reply and key in ("\r", "\t") and editor.file_target:
            try:
                if path := pick_file(Path(self.snapshot.cwd)):
                    editor.attach(selected_file(path))
                    editor.remove_file_target()
                    self.notice = ""
            except (ValueError, OSError) as error:
                raise ClientError(str(error)) from error
            return
        if editor is not self.reply and key in ("\x16", "alt-v"):
            try:
                image = clipboard_image()
                if image is not None:
                    editor.attach(image)
                self.notice = "" if image else "剪贴板没有图片"
            except ValueError as error:
                raise ClientError(str(error)) from error
            return
        if key == "\x18" and editor.attachments:
            editor.pop_attachment()
            self.notice = ""
        elif key == "\x0f":
            self.expand_tools = not self.expand_tools
        elif key == "\x14":
            self.show_thinking = not self.show_thinking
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
            self.notice = (
                self._submit(client, "/cancel")
                if self.snapshot.running or self.snapshot.compacting
                else ""
            )
            if editor is not self.reply:
                editor.remember(editor.message)
            editor.clear()
            if self.answers:
                self.answers.index = -1
        elif key == "\r":
            text = editor.message.strip()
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
            if text or editor.attachments:
                remember = editor is not self.reply
                self.notice = self._submit(client, text)
                if not self.panel:
                    self.scroll = 0
                if remember:
                    editor.remember(text)
                editor.set_text("")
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
        elif key == "ctrl-up" and self.snapshot.queued and editor is not self.reply:
            self.scroll = 0
            self._take_last(client)
        elif key == "\x1b":
            self.scroll = 0
            self.notice = ""
            if editor is self.reply:
                return
            if self.snapshot.running or self.snapshot.compacting:
                self.notice = self._submit(client, "/cancel")
                return
            now = time.monotonic()
            if esc_until and now < esc_until:
                self._open_rewind(client)
            else:
                self._esc_until = now + 1.5

    def _history(self, width: int) -> list[str]:
        rows = self._transcript.render(
            self.snapshot,
            width,
            show_thinking=self.show_thinking,
            expand_tools=self.expand_tools,
        )
        if self.notice:
            return rows + [paint(line, "33") for line in wrap(self.notice, width)]
        if not self.menu and self.answers and self.answers.index >= 0:
            label = self.answers.selected().label
            if cells(label) + 2 > width or "\n" in label:
                return rows + [paint(line, "36") for line in wrap(label, width)]
        return rows

    def layout(self, width: int, height: int) -> tuple[list[str], str]:
        s = self.snapshot
        phase, hint = _status(s)
        if self.setting_status:
            hint = self.setting_status
        editor = self.menu.query if self.menu else self.editor
        footer = (
            _footer(s, width, self.branch)
            if height >= (9 if s.pending or self.menu or self.panel else 6)
            else []
        )
        budget = height - len(footer) - 2
        lines, row, col = editor.viewport(width - 1, min(8, max(1, budget // 2)))
        limit = min(5, max(0, budget - len(lines) - 1))
        options: list[str] = []
        if self.panel:
            hint = f"{self.panel.title}   ↑↓ 浏览   PgUp/PgDn 翻页   Esc 收起"
            options = self.panel.lines(width, limit)
        elif self.menu:
            title = self.menu.target.label if self.menu.target else self.menu.command
            switch = "   ←→ 切换值" if self.menu.command == "/settings" else ""
            hint = f"{title}   ↑↓ 选择{switch}   Enter 确认   Esc 返回"
            if self.menu.command == "回顾":
                hint = (
                    self.setting_status
                    or "回顾  Enter 跳转  Ctrl+Y 复用提问  Ctrl+Q 引用回答  Esc 返回"
                )
            elif self.menu.command == "详情":
                hint = "详情  ↑↓ 选择  Enter 展开或收起  Esc 返回"
            elif self.menu.command == "/rewind":
                hint = "回退到之前的提问  ↑↓ 选择  Enter 回退到该提问之前  Esc 返回"
            options = self.menu.lines(width, limit)
        elif self.answers:
            options = self.answers.lines(width, limit)
        elif editor is not self.reply and editor.file_target:
            hint = "Enter 或 Tab 选择文件   Esc 收起"
            options = [option(True, "@file", "选择本地文件 · Enter 或 Tab", width)] if limit else []
        elif not s.pending:
            options = [
                option(active, name, desc, width)
                for active, name, desc in editor.suggestions(self._commands, limit)
            ]
            if self.editing:
                hint = "编辑排队消息   Enter 保存   Esc 放弃"
            elif options:
                hint = "↑↓ 选择   Enter 确认   Tab 或空格补全   Esc 收起"
        if editor.attachments and not self.panel and not options:
            names = "  ".join(a.name for a in reversed(editor.attachments) if not a.image_type)
            hint = f"附件 {len(editor.attachments)} · Ctrl+X 移除"
            if s.running:
                hint += "   Esc 中止"
            if s.queued:
                hint += "   Ctrl+↑ 取回队尾"
            if names:
                hint += "  " + names
        if not hint and not phase:
            hint = "Ctrl+/ 帮助   Ctrl+R 回顾   Ctrl+G 详情" if s.messages else "Ctrl+/"
        if not limit and (self.menu or self.answers or self.panel):
            phase, hint = "请增高终端", ""
        editor_top = budget - len(lines) - len(options)
        preview: list[str] = []
        if s.queued and not (self.menu or self.panel or s.pending or self.editing):
            shown = min(len(s.queued), 4, max(0, editor_top - 1))
            for i in range(len(s.queued) - shown, len(s.queued)):
                item = s.queued[i]
                label = "插队" if item.get("mode") == "steer" else "待发"
                text = f" {label} {i + 1}  {queue_label(item)}"
                preview.append(paint(clip(text, width), "36" if i == len(s.queued) - 1 else "90"))
        available = editor_top - len(preview)
        status: list[str] = []
        if s.running and s.issue and not s.pending and cells(phase) + 3 > width:
            status = wrap(phase, width)[: max(0, available - 1)]
            if status:
                phase = ""
                available -= len(status)
        start = self._anchor
        self._anchor = None
        if start is None and self.scroll and self._history_size:
            start = max(0, self._history_size - self.scroll - self._page_size)
        skip = int(start is not None and self._pinned is not None and start > self._pinned)
        anchor = self._transcript.anchor(start + skip) if start is not None else None
        history = self._history(width)
        if anchor and (target := self._transcript.locate(anchor)) is not None:
            start = target - skip
        if start is not None:
            self.scroll = len(history) - available - start
        self._history_size = len(history)
        self._page_size = max(1, available)
        self.scroll = max(0, min(self.scroll, len(history) - available))
        if self.scroll and not (self.menu or self.panel):
            phase, hint = _BACK_TO_END, f"还有 {self.scroll} 行   {phase}"
        end = len(history) - self.scroll
        start = max(0, end - available)
        visible = history[start:end]
        self._bottom_row = (
            editor_top + 1
            if phase == _BACK_TO_END and not (self._exit_until or self._esc_until)
            else 0
        )
        self._pinned = None
        if available >= 2 and (prompt := self._transcript.prompt_before(start)):
            self._pinned, text = prompt
            hint_key = "  [Ctrl+Home] " if width >= 28 else ""
            summary = clip(" ↑ " + text[:width], width - cells(hint_key))
            gap = " " * (width - cells(summary) - cells(hint_key))
            visible[0] = paint(summary + gap + hint_key, "1;97;48;5;236")
        self._process_pin = None
        slot = int(self._pinned is not None)
        if len(visible) >= 6 and (start or slot):
            first = self._transcript.anchor(start + slot)
            if first and first.section.startswith("process/"):
                self._process_pin = self._transcript.locate(Anchor(first.turn, "process"))
                if self._process_pin is not None:
                    visible[slot] = history[self._process_pin]
        if not history and not s.running:
            visible = _welcome(width, s.cwd, self.started)[:available]
        color = "33" if s.pending or self.editing else _BORDER.get(s.thinking, "90")
        if self._exit_until:
            phase, hint = "再按 Ctrl+C 退出", ""
        elif self._esc_until:
            phase, hint = "再按 Esc 回退", ""
        label = "   ".join(filter(None, (phase, hint)))
        top = clip(f"─ {label} " if label else "", width)
        layout = [
            *visible,
            *([""] * (available - len(visible))),
            *(paint(line, "33") for line in status),
            *preview,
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
        win = import_module("win32console")
        vk = import_module("win32con")
        stdin = win.GetStdHandle(win.STD_INPUT_HANDLE)
        console = win.GetStdHandle(win.STD_OUTPUT_HANDLE)
        input_mode = stdin.GetConsoleMode()
        mode = console.GetConsoleMode()
        nav = {
            vk.VK_F2: "12~",
            vk.VK_UP: "A",
            vk.VK_DOWN: "B",
            vk.VK_RIGHT: "C",
            vk.VK_LEFT: "D",
            vk.VK_PRIOR: "5~",
            vk.VK_NEXT: "6~",
            vk.VK_HOME: "H",
            vk.VK_END: "F",
            vk.VK_DELETE: "3~",
        }
        utf16 = codecs.getincrementaldecoder("utf-16-le")("replace")

        def read_windows() -> str:
            # kbhit() 的窄字符探测会漏掉中文按键之后的事件。直接消费宽字符记录。
            if not stdin.GetNumberOfConsoleInputEvents():
                time.sleep(0.05)
                return ""
            chars: list[str] = []
            for event in stdin.ReadConsoleInput(128):
                if event.EventType != win.KEY_EVENT or not event.KeyDown:
                    continue
                key, state, char = event.VirtualKeyCode, event.ControlKeyState, event.Char
                ctrl = state & (vk.LEFT_CTRL_PRESSED | vk.RIGHT_CTRL_PRESSED)
                alt = state & (vk.LEFT_ALT_PRESSED | vk.RIGHT_ALT_PRESSED)
                shift = state & vk.SHIFT_PRESSED
                if key in nav:
                    prefix = "1;5" if ctrl and key in (vk.VK_UP, vk.VK_HOME, vk.VK_END) else ""
                    char = "\x1b[" + prefix + nav[key]
                elif key == vk.VK_TAB and shift:
                    char = "\x1b[Z"
                elif key == vk.VK_RETURN:
                    char = "\n" if shift or ctrl else "\r"
                elif alt and not ctrl and key == ord("V"):
                    char = "\x1bv"
                elif ctrl and not alt and key == 0xBF:
                    char = "\x1f"  # VK_OEM_2 (Ctrl+/)
                elif char == "\0":
                    continue
                chars.append(char * event.RepeatCount)
            return utf16.decode("".join(chars).encode("utf-16-le", "surrogatepass"))

        vt_input = 0x0200  # ENABLE_VIRTUAL_TERMINAL_INPUT
        cooked = win.ENABLE_LINE_INPUT | win.ENABLE_ECHO_INPUT | win.ENABLE_PROCESSED_INPUT
        stdin.SetConsoleMode(input_mode & ~(cooked | vt_input))
        try:
            console.SetConsoleMode(mode | 4)
            try:
                yield read_windows
            finally:
                console.SetConsoleMode(mode)
        finally:
            stdin.SetConsoleMode(input_mode)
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
            elif buffer.startswith(("\x1bv", "\x1bV")):
                buffer = buffer[2:]
                yield "alt-v"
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
            sys.stdout.write("\x1b[?1049h\x1b[?2004h" + _MOUSE_ON)
            try:
                next_poll = time.monotonic() + 0.5
                last_second = int(time.time())
                previous: list[str] = []
                position = ""
                disconnected = ""
                size = None
                dirty = True
                keys = _keys(read)
                branch_cwd = ""
                next_branch = 0.0
                while True:
                    if screen._exit_until and time.monotonic() >= screen._exit_until:
                        screen._exit_until = 0
                        dirty = True
                    if screen._esc_until and time.monotonic() >= screen._esc_until:
                        screen._esc_until = 0
                        dirty = True
                    if time.monotonic() >= next_poll:
                        try:
                            snapshot = client.snapshot(screen.snapshot)
                            if disconnected and screen.notice == disconnected:
                                screen.notice = ""
                                dirty = True
                            disconnected = ""
                            second = int(time.time())
                            dirty |= screen.snapshot != snapshot or (
                                (snapshot.running or snapshot.compacting) and second != last_second
                            )
                            last_second = second
                            screen.update(snapshot)
                            if screen.panel and screen.panel.title == "/lead status":
                                state = client.lead(snapshot.session_id, "status")
                                summary = lead_text("status", state)
                                if summary != screen.panel.text:
                                    screen.panel.text = summary
                                    dirty = True
                        except ClientError as error:
                            disconnected = screen.notice = str(error)
                            dirty = True
                        next_poll = time.monotonic() + (
                            0.15 if screen.snapshot.running or screen.snapshot.compacting else 1
                        )
                    if branch_cwd != screen.snapshot.cwd or time.monotonic() >= next_branch:
                        branch_cwd = screen.snapshot.cwd
                        branch = branch_status(Path(branch_cwd))[0] or ""
                        dirty |= branch != screen.branch
                        screen.branch = branch
                        next_branch = time.monotonic() + 5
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
                    if key == "mouse-mode":
                        sys.stdout.write(_MOUSE_ON if screen.mouse else _MOUSE_OFF)
                        sys.stdout.flush()
                    if key in ("\r", "backtab", "\x03", "\x1b", "ctrl-up") or screen.setting_status:
                        next_poll = 0
            finally:
                sys.stdout.write("\x1b[?2026l\x1b[?25h" + _MOUSE_OFF + "\x1b[?2004l\x1b[?1049l")
                sys.stdout.flush()
    except (EOFError, KeyboardInterrupt):
        return 0
    except (OSError, ClientError) as error:
        print(clean(str(error)), file=sys.stderr)
        return 2
    finally:
        client.include_skills = previous_skills
