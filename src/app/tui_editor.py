"""多行编辑器。光标按字符偏移存储, 渲染和跨行移动时才换算为终端列。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .client import Row
from .tui_cells import cells, clean, wrap
from .tui_media import Attachment, add_attachment

_IMAGE = "\0"
_IMAGE_WIDTH = len("[Image #1]")

_FILE = re.compile(r"(?:^|(?<=[\s\u3400-\u9fff、。，！？；：（(\[{]))@file(?![a-zA-Z0-9_./@\\-])")  # noqa: RUF001

_FRAGMENT = re.compile(
    r"(?:^|(?<=[\s\u3400-\u9fff、。，！？；：（]))/(?:cmd [^\s/]*|[^\s/]*)\Z"  # noqa: RUF001
)


def _matches(text: str, commands: list[Row]) -> tuple[int, list[tuple[str, str]]]:
    text = text.replace(_IMAGE, " ")
    match = _FRAGMENT.match(text, text.rfind("/"))
    if not match:
        return 0, []
    inline = bool(text[: match.start()].strip())
    token = match[0].lower()
    explicit = token.startswith("/skill:")
    exact: list[tuple[str, str]] = []
    prefix: list[tuple[str, str]] = []
    fuzzy: list[tuple[str, str]] = []
    for entry in commands:
        skill = entry.get("kind") == "skill"
        if not skill and (inline or explicit):
            continue
        name = clean(str(entry["name"]))
        if entry.get("kind") == "extension" and not name.startswith("/cmd "):
            name = "/cmd " + name
        if explicit and not name.startswith("/skill:"):
            name = "/skill:" + name.lstrip("/")
        description = str(entry.get("description") or "")
        if hint := entry.get("argument_hint"):
            description = f"{hint}  {description}"
        item = name, description
        value = name.lower()
        if value == token:
            exact.append(item)
        elif value.startswith(token):
            prefix.append(item)
        elif skill and (explicit or not name.startswith("/skill:")):
            chars = iter(value)
            if all(ch in chars for ch in token):
                fuzzy.append(item)
    return match.start(), exact + prefix + fuzzy


@dataclass
class Editor:
    text: str = ""
    cursor: int = 0
    attachments: list[Attachment] = field(default_factory=list[Attachment])
    _selected: int | None = 0
    _history: list[str] = field(default_factory=list[str])
    _index: int = 0
    _draft: tuple[str, int, list[Attachment]] | None = None

    def __post_init__(self) -> None:
        prefix = _IMAGE * len(self._images())
        self.text = prefix + clean(self.text)
        self.cursor += len(prefix)

    @property
    def message(self) -> str:
        return self.text.replace(_IMAGE, "")

    def _images(self) -> list[int]:
        return [i for i, item in enumerate(self.attachments) if item.image_type]

    def attach(self, item: Attachment) -> None:
        add_attachment(self.attachments, item)
        if not item.image_type:
            return
        marker = self.text.count(_IMAGE, 0, self.cursor)
        index = self._images()[marker]
        self.attachments.insert(index, self.attachments.pop())
        self.text = self.text[: self.cursor] + _IMAGE + self.text[self.cursor :]
        self.cursor += 1
        self._selected = None

    def pop_attachment(self) -> None:
        if self.attachments.pop().image_type:
            pos = self.text.rindex(_IMAGE)
            self.text = self.text[:pos] + self.text[pos + 1 :]
            if pos < self.cursor:
                self.cursor -= 1

    def _delete(self, start: int, end: int) -> None:
        if count := self.text.count(_IMAGE, start, end):
            first = self.text.count(_IMAGE, 0, start)
            for i in reversed(self._images()[first : first + count]):
                del self.attachments[i]
        self.text = self.text[:start] + self.text[end:]
        self.cursor = start

    def set_text(self, text: str) -> None:
        self.text = _IMAGE * len(self._images()) + clean(text)
        self.cursor = len(self.text)
        self._selected = 0
        self._index = 0
        self._draft = None

    @property
    def file_target(self) -> bool:
        return (
            self._selected is not None
            and self.cursor >= 5
            and bool(_FILE.match(self.text.replace(_IMAGE, " "), self.cursor - 5))
        )

    def remove_file_target(self) -> None:
        end = self.cursor - int(self.text[self.cursor - 1] == _IMAGE)
        self.text = self.text[: end - 5] + self.text[end:]
        self.cursor -= 5
        self._selected = None

    def clear(self) -> None:
        self.attachments.clear()
        self.set_text("")

    def remember(self, text: str) -> None:
        if text and self._history[-1:] != [text]:
            self._history.append(clean(text))
            del self._history[:-100]
        self._index = 0

    def _vertical(self, step: int) -> bool:
        start = self.text.rfind("\n", 0, self.cursor) + 1
        end = self.text.find("\n", self.cursor)
        if (step < 0 and start) or (step > 0 and end >= 0):
            col = cells(self.text[start : self.cursor].replace(_IMAGE, " " * _IMAGE_WIDTH))
            self.cursor = self.text.rfind("\n", 0, start - 1) + 1 if step < 0 else end + 1
            for char in self.text[self.cursor :]:
                col -= _IMAGE_WIDTH if char == _IMAGE else cells(char)
                if char == "\n" or col < 0:
                    break
                self.cursor += 1
        else:
            target = self._index + step
            if not -len(self._history) <= target <= 0:
                return False
            if self._index == 0:
                self._draft = self.text, self.cursor, self.attachments
            self._index = target
            if target == 0:
                assert self._draft is not None
                self.text, self.cursor, self.attachments = self._draft
                self._draft = None
            else:
                self.attachments = []
                self.text = self._history[target]
                self.cursor = len(self.text)
        self._selected = None
        return True

    def suggestions(self, commands: list[Row], limit: int) -> list[tuple[bool, str, str]]:
        if self._selected is None or limit < 1:
            return []
        _, items = _matches(self.text[: self.cursor], commands)
        if not items:
            return []
        index = self._selected % len(items)
        start = max(0, index + 1 - limit)
        return [
            (i == index, name, desc)
            for i, (name, desc) in enumerate(items[start : start + limit], start)
        ]

    def key(self, key: str, commands: list[Row]) -> bool:
        if key == "\x1b" and self.file_target:
            self._selected = None
            return True
        if key in ("up", "down", "\t", " ", "\x1b") and self._selected is not None:
            start, matches = _matches(self.text[: self.cursor], commands)
            # /cmd 后的首个空格分隔扩展名, 不自动选中第一个扩展。
            if matches and not (key == " " and self.text[start : self.cursor] == "/cmd"):
                if key == "\x1b":
                    self._selected = None
                elif key in ("\t", " "):
                    name = matches[self._selected % len(matches)][0]
                    tail = self.text[self.cursor :]
                    self.text = (
                        self.text[:start] + name + ("" if tail.startswith(" ") else " ") + tail
                    )
                    self.cursor = start + len(name) + 1
                    self._selected = None
                else:
                    self._selected = (self._selected + (1 if key == "down" else -1)) % len(matches)
                return True
        if key in ("up", "down"):
            return self._vertical(-1 if key == "up" else 1)
        if key in ("home", "\x01", "\x15"):
            start = self.text.rfind("\n", 0, self.cursor) + 1
            if key == "\x15":
                self._delete(start, self.cursor)
            else:
                self.cursor = start
        elif key in ("end", "\x05", "\x0b"):
            end = self.text.find("\n", self.cursor)
            if end < 0:
                end = len(self.text)
            if key == "\x0b":
                self._delete(self.cursor, end)
            else:
                self.cursor = end
        elif key in ("left", "\x02"):
            self.cursor = max(0, self.cursor - 1)
        elif key in ("right", "\x06"):
            self.cursor = min(len(self.text), self.cursor + 1)
        elif key == "\x17":
            start = self.cursor
            while start and self.text[start - 1] != "\n" and self.text[start - 1].isspace():
                start -= 1
            if start and self.text[start - 1] == _IMAGE:
                start -= 1
            else:
                while (
                    start and self.text[start - 1] != _IMAGE and not self.text[start - 1].isspace()
                ):
                    start -= 1
            self._delete(start, self.cursor)
        elif key in ("\x08", "\x7f") and self.cursor:
            self._delete(self.cursor - 1, self.cursor)
        elif key == "delete":
            self._delete(self.cursor, self.cursor + 1)
        elif key.startswith("paste:") or key == "\n" or (len(key) == 1 and key.isprintable()):
            value = clean(key.removeprefix("paste:"))
            self.text = self.text[: self.cursor] + value + self.text[self.cursor :]
            self.cursor += len(value)
        else:
            return False
        self._selected = 0
        return True

    def viewport(self, width: int, max_rows: int) -> tuple[list[str], int, int]:
        lines: list[str] = []
        offset = row = col = 0
        cursor = self.cursor + self.text.count(_IMAGE, 0, self.cursor) * (_IMAGE_WIDTH - 1)
        text = self.text
        for i in range(1, text.count(_IMAGE) + 1):
            text = text.replace(_IMAGE, f"[Image #{i}]", 1)
        for logical in text.split("\n"):
            parts = wrap(logical, width)
            if offset <= cursor <= offset + len(logical):
                pos = cursor - offset
                for i, part in enumerate(parts):
                    if pos < len(part) or i == len(parts) - 1:
                        row, col = len(lines) + i, cells(part[:pos])
                        break
                    pos -= len(part)
                if col == width:
                    parts.append("")
                    row, col = row + 1, 0
            lines.extend(parts)
            offset += len(logical) + 1
        top = max(0, row + 1 - max_rows)
        return lines[top : top + max_rows], row - top, col
