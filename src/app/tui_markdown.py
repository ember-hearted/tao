"""终端 Markdown 排版。草稿只重新解析尚未结束的块。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .tui_cells import clean, wrap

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


def markdown(text: str, width: int, color: bool) -> list[str]:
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


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CONTAINER = re.compile(r"^(?: {4}|\t| {0,3}(?:>|[-*+] |\d+[.)] ))")
_LINES = re.compile(r"^[^\n]*\n", re.MULTILINE)


def _boundary(text: str, start: int) -> int:
    fence = ""
    container = False
    for match in _LINES.finditer(text, start):
        line = match[0].rstrip("\r\n")
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif opening := _FENCE.match(line):
            fence = opening[1]
        elif _CONTAINER.match(line):
            container = True
        elif not line.strip():
            # 松散列表与引用可能跨空行, 等看到下一个普通段落才切开。
            end = match.end()
            if not container or (end < len(text) and text[end].isalpha()):
                return end
    return len(text)


@dataclass
class Draft:
    width: int
    color: bool
    text: str = ""
    complete: int = 0
    rows: list[str] = field(default_factory=list[str])
    tail: list[str] = field(default_factory=list[str])

    def _block(self, source: str) -> list[str]:
        if not source.strip():
            return []
        lines = markdown(source, self.width, self.color)
        # Rich 列表和引用自带前导空行。
        if self.rows and _CONTAINER.match(source) and lines and not lines[0]:
            return lines[1:]
        return lines

    def render(self, text: str) -> list[str]:
        if text == self.text:
            return self.rows + self.tail
        if not text.startswith(self.text):
            self.complete = 0
            self.rows.clear()
        self.text = text
        while self.complete < len(text):
            end = _boundary(text, self.complete)
            source = text[self.complete : end]
            if end == len(text):
                break
            if source.strip():
                self.rows.extend(self._block(source))
                self.rows.append("")
            self.complete = end
        self.tail = self._block(text[self.complete :])
        return self.rows + self.tail
