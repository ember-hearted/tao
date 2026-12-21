"""会话标题派生: 显式 session_info 优先, 否则取第一条人类用户文本。

现在只做确定性的读时派生, 不调用模型。以后模型标题可以写入 session_info,
或者扩展这里的解析, 调用方拿到的仍是 SessionTitle。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from ai.message import Message, TextContent, UserMessage

from .entry import MessageEntry, SessionEntry, SessionInfoEntry
from .session import SessionError, SessionStore

TITLE_MAX_CHARS = 60

_INJECTION_PREFIX = "<system-reminder"
_WHITESPACE = re.compile(r"\s+")
_INVISIBLE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff]"
)

type TitleSource = Literal["info", "first-message"]


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionTitle:
    """一次解析得到的标题与来源。"""

    text: str
    source: TitleSource


def normalize_title(text: str, limit: int = TITLE_MAX_CHARS) -> str:
    """把标题压成单行, 去掉控制符与不可见字符, 再截到 limit 个字符。"""
    collapsed = _WHITESPACE.sub(" ", text)
    cleaned = _INVISIBLE.sub("", collapsed).strip()
    return cleaned[:limit].rstrip()


def _human_text(message: Message) -> str | None:
    if not isinstance(message, UserMessage):
        return None
    if isinstance(message.content, str):
        text = message.source_text or message.content
    else:
        text = " ".join(block.text for block in message.content if isinstance(block, TextContent))
    if text.lstrip().startswith(_INJECTION_PREFIX):
        return None
    return text


def title_from_entries(entries: Sequence[SessionEntry]) -> SessionTitle | None:
    """显式名字优先, 否则取第一条人类用户文本。"""
    explicit: str | None = None
    fallback: str | None = None
    for entry in entries:
        if isinstance(entry, SessionInfoEntry):
            explicit = normalize_title(entry.name) if entry.name else None
        elif fallback is None and isinstance(entry, MessageEntry):
            text = _human_text(entry.message)
            if text is not None:
                title = normalize_title(text)
                if title:
                    fallback = title
    if explicit:
        return SessionTitle(text=explicit, source="info")
    if fallback:
        return SessionTitle(text=fallback, source="first-message")
    return None


@lru_cache(maxsize=256)
def _cached_title(path: str, _mtime_ns: int, _size: int) -> SessionTitle | None:
    try:
        entries = SessionStore(path, cwd=str(Path(path).parent)).entries()
    except (OSError, SessionError, UnicodeDecodeError):
        return None
    return title_from_entries(entries)


def session_title(path: str | Path) -> SessionTitle | None:
    """容错读取一个会话文件的标题, 按路径与文件版本缓存。"""
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return None
    if not target.is_file() or stat.st_size == 0:
        return None
    try:
        key = str(target.resolve())
    except OSError:
        key = str(target)
    return _cached_title(key, stat.st_mtime_ns, stat.st_size)


__all__ = (
    "TITLE_MAX_CHARS",
    "SessionTitle",
    "normalize_title",
    "session_title",
    "title_from_entries",
)
