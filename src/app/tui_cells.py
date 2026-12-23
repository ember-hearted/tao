"""终端只接受本地生成的样式, 布局宽度按显示列计算。"""

import os
import re

from rich.cells import cell_len, chop_cells, split_text

_CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def clean(text: str) -> str:
    return _CONTROLS.sub(" ", text)


def cells(text: str) -> int:
    return cell_len(text)


def clip(text: str, width: int) -> str:
    line = clean(text).replace("\n", " ")
    return line if cells(line) <= width else split_text(line, max(0, width))[0]


def wrap(text: str, width: int) -> list[str]:
    return [
        part
        for line in clean(text).split("\n")
        for part in (chop_cells(line, max(1, width)) or [""])
    ]


def paint(text: str, color: str) -> str:
    if not text or os.environ.get("NO_COLOR"):
        return text
    return f"\x1b[{color}m{text}\x1b[0m"
