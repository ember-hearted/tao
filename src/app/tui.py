"""常驻服务的全屏终端客户端。终端退出时保留服务上的会话与执行。"""

from __future__ import annotations

import codecs
import json
import os
import re
import select
import shutil
import sys
import time
import unicodedata
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib import import_module

from .client import Client, ClientError, Row, Snapshot

_HELP = """会话   /new 新建   /sessions 列表   /load 编号或ID 切换   /compact 压缩历史
配置   /settings model 供应商/模型   /settings thinking 档位
执行   /cancel 中止本轮   /allow 仅允许本次   /deny 拒绝   /skip 跳过问题
输入   ← → 移动   Ctrl+A/E 首尾   Ctrl+U 清空   Enter 发送
浏览   ↑ ↓ 滚动   PgUp/PgDn 翻页   Esc 回到底部
离开   /quit 或 Ctrl+D 断开连接, 服务继续运行"""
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
}
_CSI = re.compile(r"\x1b(?:\[|O)([0-9;]*[~A-Za-z])")


def _width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _clean(text: str) -> str:
    return "".join(c if c.isprintable() or c == "\n" else " " for c in text)


def _lines(text: str, width: int) -> Iterator[str]:
    line = ""
    used = 0
    for char in _clean(text):
        cells = _width(char)
        if char == "\n" or used + cells > width:
            yield line
            line, used = "", 0
        if char != "\n":
            line += char
            used += cells
    yield line


def _transcript(snapshot: Snapshot) -> Iterator[tuple[str, str]]:
    for message in snapshot.messages:
        text = str(message.get("text") or "")
        if message.get("role") == "tool":
            state = "失败" if message.get("is_error") else "完成"
            yield "33" if message.get("is_error") else "90", f"  {message.get('name')} · {state}"
        elif message.get("role") == "user":
            yield "1;36", "你  " + (text or "[图片]")
        else:
            if text:
                yield "0", "τ   " + text
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if isinstance(call, dict):
                        yield "90", f"  调用 {call.get('name')}"
    if snapshot.draft:
        yield "0", "τ   " + snapshot.draft
    if snapshot.error:
        yield "31", snapshot.error
    if pending := snapshot.pending:
        if pending.get("kind") == "approval":
            args = json.dumps(pending.get("arguments"), ensure_ascii=False, indent=2)
            yield "33", f"请求执行 {pending.get('tool')}\n{args}"
        else:
            yield "33", str(pending.get("question"))
            options = pending.get("options")
            if isinstance(options, list):
                for i, option in enumerate(options, 1):
                    yield "33", f"{i}. {option}"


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
        if isinstance(options, list) and options and text not in options:
            if not text.isdecimal() or len(text) > 6 or not 1 <= int(text) <= len(options):
                raise ClientError("请填写选项编号或选项原文")
            text = str(options[int(text) - 1])
        client.respond(session, request_id, "answer", text)


@dataclass
class _Screen:
    snapshot: Snapshot
    text: str = ""
    cursor: int = 0
    scroll: int = 0
    notice: str = ""
    ids: list[str] = field(default_factory=list[str])

    def update(self, snapshot: Snapshot) -> None:
        old = self.snapshot
        self.snapshot = snapshot
        if old.session_id != snapshot.session_id or (old.pending or {}).get("request_id") != (
            snapshot.pending or {}
        ).get("request_id"):
            self.scroll = 0
            self.notice = ""
            if self.text:
                self.text = ""
                self.cursor = 0
                self.notice = "会话或交互请求已改变, 请重新输入"

    def _submit(self, client: Client, text: str) -> str:
        snapshot = self.snapshot
        if text == "/help":
            return _HELP
        if text == "/cancel":
            if not snapshot.running:
                return "当前没有正在运行的轮次"
            client.cancel(snapshot.session_id, snapshot.turn_id)
            return "已请求中止"
        if snapshot.pending and text.split(maxsplit=1)[0] not in (
            "/compact",
            "/sessions",
            "/new",
            "/load",
            "/settings",
        ):
            _reply(client, snapshot.session_id, snapshot.pending, text)
            return ""
        if text in ("/allow", "/deny", "/skip"):
            raise ClientError("当前没有待处理的请求")
        if text == "/sessions":
            sessions = client.sessions()
            self.ids = [str(row["id"]) for row in sessions]
            return (
                "\n".join(
                    f"{index}. {row.get('title') or '未命名'}  {row['id']}"
                    for index, row in enumerate(sessions, 1)
                )
                + "\n输入 /load 编号或ID 切换"
            )
        if text == "/new":
            self.update(client.new())
        elif text.split(maxsplit=1)[0] == "/load":
            target = text[5:].strip()
            if target.isdecimal() and len(target) <= 6 and 1 <= int(target) <= len(self.ids):
                target = self.ids[int(target) - 1]
            if not target:
                raise ClientError("用法 /load 编号或ID")
            self.update(client.load(target))
        else:
            return client.start(snapshot.session_id, text).output or ""
        return ""

    def key(self, client: Client, key: str, height: int) -> bool:
        if key == "\x04":
            return False
        if key == "\x03" or key in ("\r", "\n"):
            text = "/cancel" if key == "\x03" else self.text.strip()
            if text in ("/quit", "/exit"):
                return False
            if text:
                self.scroll = 0
                try:
                    self.notice = self._submit(client, text)
                except ClientError as error:
                    self.notice = str(error)
                else:
                    self.text = ""
                    self.cursor = 0
        elif key in ("up", "down", "page-up", "page-down"):
            step = height if key.startswith("page") else 1
            self.scroll = max(0, self.scroll + (step if key.endswith("up") else -step))
        elif key == "\x1b":
            self.scroll = 0
            self.notice = ""
        elif key in ("home", "\x01"):
            self.cursor = 0
        elif key in ("end", "\x05"):
            self.cursor = len(self.text)
        elif key == "left":
            self.cursor = max(0, self.cursor - 1)
        elif key == "right":
            self.cursor = min(len(self.text), self.cursor + 1)
        elif key == "\x15":
            self.cursor = 0
            self.text = ""
        elif key in ("\x08", "\x7f") and self.cursor:
            self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
            self.cursor -= 1
        elif key == "delete":
            self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
        elif (len(key) == 1 and key.isprintable()) or key.startswith("paste:"):
            value = key.removeprefix("paste:")
            self.text = self.text[: self.cursor] + value + self.text[self.cursor :]
            self.cursor += len(value)
        return True

    def frame(self, width: int, height: int) -> str:
        snapshot = self.snapshot
        phase = "执行中" if snapshot.running else "就绪"
        hint = "Enter 发送   ↑↓ 滚动   /help 帮助   Ctrl+C 中止   Ctrl+D 离开"
        if snapshot.pending:
            if snapshot.pending["kind"] == "approval":
                phase = "待审批"
                hint = "/allow 仅允许本次   /deny 拒绝   ↑↓ 查看参数"
            else:
                phase = "待回答"
                hint = "输入回答或选项编号   /skip 跳过"
        groups = {
            parent for task in snapshot.tasks if isinstance(parent := task.get("parent_id"), str)
        }
        leaves = [task for task in snapshot.tasks if task.get("id") not in groups]
        done = sum(task.get("status") == "completed" for task in leaves)
        tasks = f"   任务 {done}/{len(leaves)}" if leaves else ""
        title = f" τ tao   {phase}{tasks}   {snapshot.model}"
        subtitle = f" {snapshot.cwd}   {snapshot.session_id}"
        if self.scroll:
            hint = f"↑ {self.scroll} 行   Esc 回到底部   " + hint
        rows = [
            (color, line) for color, text in _transcript(snapshot) for line in _lines(text, width)
        ]
        if self.notice:
            rows.extend(("33", line) for line in _lines(self.notice, width))
        self.scroll = min(self.scroll, max(0, len(rows) - height))
        end = len(rows) - self.scroll
        visible = rows[max(0, end - height) : end]
        if not visible:
            visible = [("90", "发送消息开始对话, 或用 /sessions 查看会话")]
        before = self.text[: self.cursor].replace("\n", "↵")
        after = self.text[self.cursor :].replace("\n", "↵")
        cells = sum(map(_width, before))
        start = 0
        while cells > width - 4:
            cells -= _width(before[start])
            start += 1
        line = "> " + before[start:] + after
        layout = [("1;36", title), ("90", subtitle), *visible]
        layout.extend([("0", "")] * (height - len(visible)))
        layout.extend([("33" if snapshot.pending else "90", hint), ("0", line)])
        body = "\r\n".join(
            f"\x1b[2K\x1b[{color}m{next(_lines(value, width))}\x1b[0m" for color, value in layout
        )
        return f"\x1b[H{body}\x1b[{height + 4};{cells + 3}H"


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
                yield "paste:" + _clean(value.replace("\r\n", "\n").replace("\r", "\n"))
            elif result := _CSI.match(buffer):
                buffer = buffer[result.end() :]
                yield _NAV.get(result[1], "")
            elif buffer[0] == "\x1b" and chunk and len(buffer) < 16:
                break
            else:
                yield buffer[0]
                buffer = buffer[1:]
        yield ""


def run_tui(client: Client) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("TUI 需要交互式终端", file=sys.stderr)
        return 2
    try:
        screen = _Screen(client.snapshot())
        with _keyboard() as read:
            sys.stdout.write("\x1b[?1049h\x1b[?2004h")
            try:
                next_poll = time.monotonic() + 0.5
                previous = ""
                size = None
                dirty = True
                keys = _keys(read)
                while True:
                    if time.monotonic() >= next_poll:
                        try:
                            snapshot = client.snapshot(screen.snapshot)
                            dirty |= screen.snapshot != snapshot
                            screen.update(snapshot)
                        except ClientError as error:
                            screen.notice = str(error)
                            dirty = True
                        next_poll = time.monotonic() + (0.35 if screen.snapshot.running else 1)
                    dimensions = shutil.get_terminal_size()
                    height = max(1, dimensions.lines - 4)
                    if dirty or size != dimensions:
                        size = dimensions
                        frame = screen.frame(max(8, size.columns - 1), height)
                        if frame != previous:
                            sys.stdout.write(frame)
                            sys.stdout.flush()
                            previous = frame
                    key = next(keys)
                    dirty = bool(key)
                    if not screen.key(client, key, height):
                        return 0
                    if key in ("\r", "\n", "\x03"):
                        next_poll = 0
            finally:
                sys.stdout.write("\x1b[?2004l\x1b[?1049l")
                sys.stdout.flush()
    except (EOFError, KeyboardInterrupt):
        return 0
    except (OSError, ClientError) as error:
        print(_clean(str(error)), file=sys.stderr)
        return 2
