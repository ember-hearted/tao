"""按轮排版会话。正文、过程和工具有独立的位置标识, 草稿与最终回答共享位置。"""

from __future__ import annotations

import json
import os
import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from .client import Row, Snapshot
from .tui_cells import cells, clip, paint, wrap
from .tui_markdown import Draft, markdown
from .tui_turns import Note, Step, Tool, Turn, turns

_ORANGE = "38;2;229;121;68"
_TAU_COLORS = ("255;135;95", "255;202;88", "85;219;165", "86;207;250", "172;146;255", "255;128;188")
_SGR = re.compile(r"\x1b\[[0-9;]*m")


def _tau(index: int) -> str:
    return paint("τ", "1;38;2;" + _TAU_COLORS[index % len(_TAU_COLORS)])


def brand() -> list[str]:
    return [
        "  " + paint("▄▄▄▄", _ORANGE),
        " " + paint("▀▀", _ORANGE) + paint("█", "38;2;190;73;54"),
        "   " + paint("█", "38;2;190;73;54") + paint("▄█", "38;2;236;165;45"),
    ]


def _plain(text: str, style: str, width: int) -> Iterator[str]:
    for line in wrap(text, width):
        yield paint(line, style)


def _user(text: str, width: int) -> Iterator[str]:
    for i, line in enumerate(wrap(text, width - 4)):
        prefix = " > " if not i else "   "
        yield paint(prefix + line + " " * (width - cells(line) - 3), "1;97;48;5;236")


def _pending(request: Row, width: int) -> Iterator[str]:
    if request.get("kind") == "approval":
        args = json.dumps(request.get("arguments"), ensure_ascii=False, indent=2)
        yield from _plain(f"请求执行 {request.get('tool')}\n{args}", "33", width)
    else:
        yield from _plain(str(request.get("question")), "33", width)


def _tool_title(tool: Tool, active: bool) -> tuple[str, str]:
    name, args, result = tool.name, tool.args, tool.result
    if result is None:
        state, color = ("执行中", "36") if active else ("无结果", "90")
    elif result.get("stopped"):
        state, color = "已中止", "33"
    elif tool.failed:
        state, color = "失败", "31"
    else:
        state, color = "完成", "32"
    if result and (elapsed := result.get("duration_ms")) is not None:
        state += f" · {elapsed} ms"
    if name == "job_list":
        return f"后台任务列表 · {state}", color
    if name in {"job_output", "job_kill"}:
        action = "终止" if name == "job_kill" else "等待输出" if args.get("wait") else "读取输出"
        return f"后台任务 {args.get('job_id') or ''} · {action} · {state}", color
    if name == "skill":
        name = "技能"
    keys = ("pattern", "query", "path", "command", "name", "description")
    target = next((str(args[key]) for key in keys if args.get(key)), "")
    return f"{name} · {state}" + (" · " + target if target else ""), color


@dataclass(frozen=True)
class Anchor:
    turn: str
    section: str
    offset: int = 0
    sample: str = ""


@dataclass(frozen=True)
class _Layout:
    width: int
    color: bool
    thinking: bool
    tools: bool


@dataclass
class _Page:
    turn: Turn
    index: int
    layout: _Layout
    overrides: dict[str, bool]
    rows: list[str] = field(default_factory=list[str])
    sections: dict[str, int] = field(default_factory=dict[str, int])
    folds: dict[int, str] = field(default_factory=dict[int, str])
    answer_rows: list[str] = field(default_factory=list[str])

    def add(self, key: str, rows: Iterable[str]) -> None:
        self.sections[key] = len(self.rows)
        self.rows.extend(rows)

    def fold(self, key: str, title: str, default: bool, style: str, prefix: str = "  ") -> bool:
        opened = self.overrides.get(key, default)
        marker = "▾ " if opened else "▸ "
        self.folds[len(self.rows)] = key
        label = clip(marker + title, self.layout.width - 2)
        self.add(key, [prefix + paint(label, style)])
        return opened

    def note(self, note: Note) -> None:
        count = note.body.count("\n") + 1
        title = f"{note.title} · {count} 行"
        if self.fold(note.key, title, self.layout.tools, "36"):
            self.add(note.key + "/body", _plain(note.body, "90", self.layout.width))

    def tool(self, key: str, tool: Tool, active: bool) -> None:
        title, color = _tool_title(tool, active)
        if not self.fold(key, title, self.layout.tools, color):
            return
        output = str((tool.result or {}).get("text") or "")
        if tool.args:
            args = json.dumps(tool.args, ensure_ascii=False, indent=2)
            self.detail(key + "/in", "输入 " + args)
        if output:
            self.detail(key + "/out", "输出 " + output, "31" if tool.failed else "90")

    def detail(self, key: str, text: str, color: str = "90") -> None:
        self.add(key, ("    " + line for line in _plain(text, color, self.layout.width - 4)))

    def thought(self, key: str, text: str) -> None:
        if self.fold(key, "思考", self.layout.thinking, "3;90"):
            self.detail(key + "/body", text, "3;90")

    def process(self, steps: list[Step], answer: Step | None, live: bool) -> None:
        tools = [tool for step in steps for tool in step.tools]
        failed = [tool for tool in tools if tool.failed]
        stopped = any(s.message.get("stopped") for s in steps)
        count = sum(
            bool(s.tools or s.message.get("thinking") or (s.text and s is not answer))
            for s in steps
        )
        opened = False
        if count:
            state = "进行中" if live else "已完成"
            if stopped:
                state = "已中止"
            elif any(s.error for s in steps):
                state = "请求失败"
            elif not live and any(t.result is None for t in tools):
                state = "无结果"
            labels = [state, f"{count} 步"]
            if tools:
                labels.append(f"{len(tools)} 次工具")
            if failed:
                labels.append(f"{len(failed)} 失败")
            if any(t.result and t.result.get("stopped") for t in tools):
                labels.append("工具已中止")
            start, end = self.turn.start, self.turn.end
            if not live and start is not None and end is not None and end >= start:
                labels.append(f"{(end - start) / 1000:.1f}s")
            opened = self.fold(
                "process",
                " · ".join(labels),
                self.layout.tools or self.layout.thinking,
                "36" if live else "90",
                _tau(self.index) + " ",
            )
        recent = tools[-3:] if live else []
        for part in self.turn.parts:
            if isinstance(part, Note):
                self.note(part)
                continue
            key = "process/" + part.key
            if opened:
                if thinking := part.message.get("thinking"):
                    self.thought(key + "/thought", str(thinking))
                if (
                    part.text
                    and part is not answer
                    and not part.error
                    and not part.message.get("stopped")
                ):
                    lines = markdown(part.text, self.layout.width - 4, self.layout.color)
                    self.add(key + "/text", ("  │ " + line for line in lines))
            for i, tool in enumerate(part.tools):
                active = live and part is steps[-1]
                if (
                    opened
                    or tool.failed
                    or tool.result is None
                    or any(tool is t for t in recent)
                    or tool.name == "skill"
                    or (tool.result and tool.result.get("stopped"))
                ):
                    self.tool(f"{key}/tool{i}", tool, active)
            if part.error or part.message.get("stopped"):
                if part.text and part is not answer:
                    self.detail(key + "/partial", part.text)
                if part is not answer:
                    self.status(part)

    def status(self, step: Step) -> None:
        if step.error or step.message.get("stopped"):
            text = step.error or "已中止"
            prefix = "  " if step.text or "process" in self.sections else _tau(self.index) + " "
            rows = _plain(text, "31" if step.error else "33", self.layout.width - 2)
            self.add(
                step.key + "/status", (("  " if i else prefix) + r for i, r in enumerate(rows))
            )

    def render(self, live: bool, drafting: bool, previous: _Page | None) -> None:
        turn = self.turn
        for note in turn.before:
            self.note(note)
        if turn.label:
            if self.index or self.rows:
                self.rows.append("")
            self.add("prompt", _user(turn.label, self.layout.width))
            if turn.skill:
                self.note(Note("skill", "技能", turn.skill))
            self.rows.append("")
        steps = turn.steps
        answer = None if drafting and turn.label else turn.answer
        self.process(steps, answer, live)
        if answer:
            if (self.rows and self.rows[-1]) or (not self.rows and self.index):
                self.rows.append("")
            if (
                previous
                and previous.layout.width == self.layout.width
                and previous.layout.color == self.layout.color
                and previous.answer_rows
                and previous.turn.answer == answer
            ):
                self.answer_rows = previous.answer_rows
            else:
                self.answer_rows = markdown(answer.text, self.layout.width - 2, self.layout.color)
            self.add(
                "answer", _marked(self.answer_rows, self.index, "process" not in self.sections)
            )
            self.status(answer)


def _marked(rows: list[str], index: int, show: bool) -> Iterator[str]:
    for i, row in enumerate(rows):
        yield (_tau(index) if show and not i else " ") + " " + row


class Transcript:
    """缓存每轮的排版。流式到达时只替换末轮的草稿区。"""

    def __init__(self) -> None:
        self._session = ""
        self._messages: list[Row] | None = None
        self._turns: list[Turn] = []
        self._pages: list[_Page] = []
        self._starts: list[int] = []
        self._rows: list[str] = []
        self._base = 0
        self._layout: _Layout | None = None
        self._live = (False, False)
        self._draft: Draft | None = None
        self._overrides: dict[str, dict[str, bool]] = {}
        self._dirty = False
        self._live_folds: dict[int, str] = {}
        self._live_sections: dict[str, int] = {}

    def prompt_before(self, start: int) -> tuple[int, str] | None:
        for i in range(bisect_right(self._starts, start) - 1, -1, -1):
            page = self._pages[i]
            if (
                "prompt" in page.sections
                and (row := self._starts[i] + page.sections["prompt"]) <= start
            ):
                return (row, page.turn.label) if row < start else None
        return None

    def _sections(self, i: int) -> dict[str, int]:
        result = {key: self._starts[i] + row for key, row in self._pages[i].sections.items()}
        if i == len(self._pages) - 1:
            result.update(self._live_sections)
        return result

    def anchor(self, row: int) -> Anchor | None:
        i = bisect_right(self._starts, row) - 1
        if i < 0 or row >= len(self._rows):
            return None
        sections = self._sections(i)
        for key, start in reversed(sections.items()):
            if start <= row:
                words = _SGR.sub("", self._rows[row]).split()
                sample = words[0][:8] if words else ""
                return Anchor(self._pages[i].turn.key, key, row - start, sample)
        return Anchor(self._pages[i].turn.key, "")

    def locate(self, anchor: Anchor) -> int | None:
        i = next((p.index for p in reversed(self._pages) if p.turn.key == anchor.turn), None)
        if i is None:
            return None
        sections = self._sections(i)
        key = anchor.section
        while key and key not in sections:
            key = key.rpartition("/")[0]
        if not key:
            return self._starts[i]
        start = sections[key]
        if key != anchor.section or not anchor.offset or start >= len(self._rows):
            return start
        limit = self._starts[i + 1] if i + 1 < len(self._pages) else len(self._rows)
        end = next((row for row in sections.values() if row > start), limit)
        row = max(start, min(start + anchor.offset, end - 1))
        if anchor.sample and not _SGR.sub("", self._rows[row]).strip().startswith(anchor.sample):
            # 调整窗口宽度后同一行可能变成多行。优先匹配离原位置最近的文字。
            matches = (n for n in range(start, end) if anchor.sample in _SGR.sub("", self._rows[n]))
            return min(matches, key=lambda n: abs(n - row), default=row)
        return row

    def prompts(self) -> Iterator[tuple[str, str]]:
        for turn in reversed(self._turns):
            if turn.label:
                yield turn.key, turn.label

    def message(self, key: str, *, answer: bool) -> str:
        for turn in self._turns:
            if turn.key == key:
                if not answer:
                    return turn.prompt
                reply = turn.answer
                if turn is self._turns[-1] and self._live[0]:
                    return ""
                return reply.text if reply else ""
        return ""

    def details(self) -> Iterator[tuple[Anchor, str]]:
        for row, section in self._live_folds.items():
            yield Anchor(self._pages[-1].turn.key, section), _SGR.sub("", self._rows[row]).strip()
        for page in reversed(self._pages):
            for row, section in page.folds.items():
                label = _SGR.sub("", page.rows[row]).strip()
                yield Anchor(page.turn.key, section), f"{label}  {page.turn.label[:36]}"

    def toggle(self, row: int) -> bool:
        i = bisect_right(self._starts, row) - 1
        if i < 0:
            return False
        page = self._pages[i]
        key = self._live_folds.get(row) or page.folds.get(row - self._starts[i])
        if key is None:
            return False
        if key == "process":
            default = page.layout.thinking or page.layout.tools
        elif key == "thinking" or key.endswith("/thought"):
            default = page.layout.thinking
        else:
            default = page.layout.tools
        changes = self._overrides.setdefault(page.turn.key, {})
        changes[key] = not changes.get(key, default)
        self._dirty = True
        return True

    def _reset_group(self, *, thinking: bool) -> None:
        for changes in self._overrides.values():
            for key in list(changes):
                if key == "process":
                    if not changes[key]:
                        del changes[key]
                elif (key == "thinking" or key.endswith("/thought")) == thinking:
                    del changes[key]

    def _rebuild(self, layout: _Layout, live: tuple[bool, bool]) -> None:
        pages: list[_Page] = []
        self._rows = []
        self._starts = []
        for i, turn in enumerate(self._turns):
            self._starts.append(len(self._rows))
            overrides = self._overrides.get(turn.key, {})
            old = self._pages[i] if i < len(self._pages) else None
            state = live if i == len(self._turns) - 1 else (False, False)
            previous = self._live if i == len(self._pages) - 1 else (False, False)
            if (
                old
                and old.turn == turn
                and old.layout == layout
                and old.overrides == overrides
                and previous == state
            ):
                page = old
            else:
                page = _Page(turn, i, layout, overrides.copy())
                page.render(*state, old)
            pages.append(page)
            self._rows.extend(page.rows)
        self._pages = pages
        self._base = len(self._rows)
        self._layout = layout
        self._live = live
        self._dirty = False

    def render(
        self, snapshot: Snapshot, width: int, *, show_thinking: bool, expand_tools: bool
    ) -> list[str]:
        layout = _Layout(width, not os.environ.get("NO_COLOR"), show_thinking, expand_tools)
        if self._session != snapshot.session_id:
            self._pages.clear()
            self._messages = None
            self._overrides.clear()
            self._session = snapshot.session_id
        if self._layout and self._layout.thinking != layout.thinking:
            self._reset_group(thinking=True)
        if self._layout and self._layout.tools != layout.tools:
            self._reset_group(thinking=False)
        if self._messages is not snapshot.messages:
            self._messages = snapshot.messages
            self._turns = turns(snapshot.messages)
            self._dirty = True
            self._draft = None
        live = snapshot.running and not (snapshot.pending or snapshot.error or snapshot.issue)
        state = (
            snapshot.running,
            bool(live and (snapshot.draft or snapshot.draft_thinking or snapshot.tool_progress)),
        )
        if layout != self._layout or self._dirty or state != self._live:
            self._rebuild(layout, state)
        del self._rows[self._base :]
        self._live_sections.clear()
        self._live_folds.clear()
        last = self._pages[-1]
        if state[1]:
            tail = _Page(last.turn, last.index, layout, last.overrides)
            separate = "answer" in last.sections
            index = last.index + int(separate)
            marked = "process" in last.sections and not separate
            if snapshot.draft_thinking:
                title = "思考" if snapshot.draft else "思考中"
                prefix = "  " if marked or snapshot.draft else _tau(index) + " "
                if tail.fold("thinking", title, show_thinking, "3;90", prefix):
                    tail.detail("thinking/body", snapshot.draft_thinking, "3;90")
            for i, call in enumerate(snapshot.tool_progress):
                title = f"  ● {call.get('name')} · 生成参数 {call.get('bytes')} B"
                tail.add(f"progress{i}", [paint(clip(title, width), "36")])
            if snapshot.draft:
                if not self._draft or (self._draft.width, self._draft.color) != (
                    width - 2,
                    layout.color,
                ):
                    self._draft = Draft(width - 2, layout.color)
                rows = self._draft.render(snapshot.draft)
                if tail.rows or (self._rows and self._rows[-1]):
                    tail.rows.append("")
                tail.add("draft" if separate else "answer", _marked(rows, index, not marked))
            self._live_sections = {k: self._base + r for k, r in tail.sections.items()}
            self._live_folds = {self._base + r: k for r, k in tail.folds.items()}
            self._rows.extend(tail.rows)
        if snapshot.error:
            steps = last.turn.steps
            if not steps or not (steps[-1].error or steps[-1].message.get("stopped")):
                self._rows.extend(_plain(snapshot.error, "31", width))
        if snapshot.pending:
            self._rows.extend(_pending(snapshot.pending, width))
        return self._rows
