"""会话标题派生: 显式 session_info 优先, 否则取第一条人类用户文本。

读时派生不调用模型; `generate_title` 是显式的模型起标题入口, 只在自动标题开启时调用。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from ai.message import AssistantMessage, Message, TextContent, UserMessage
from ai.stream import StreamFn, StreamRequest, TextDelta

from .compaction import user_turn
from .entry import MessageEntry, SessionEntry, SessionInfoEntry
from .session import SessionError, SessionStore

TITLE_MAX_CHARS = 60

_INJECTION_PREFIX = "<system-reminder"
_WHITESPACE = re.compile(r"\s+")
_TITLE_PROMPT = (
    "Summarize the conversation below as a single-line title for this session. "
    "Output only the title itself, at most 20 characters, with no quotes, brackets, "
    "prefix labels, or trailing period."
)
_TITLE_TRANSCRIPT_CHARS = 4000
_TITLE_PREFIX = re.compile("^(?:#+\\s*)?(?:标题|title)[:\uff1a]\\s*", re.IGNORECASE)
_TITLE_WRAP = "\"'\u201c\u201d\u2018\u2019\u300a\u300b\u300c\u300d\u300e\u300f`"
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


def count_turns(entries: Sequence[SessionEntry]) -> int:
    """数一数这段分支里有多少条人类用户轮次, 跳过注入、摘要与系统通知。"""
    return sum(
        1 for entry in entries if isinstance(entry, MessageEntry) and user_turn(entry.message)
    )


def _snippet(text: str, limit: int = 160) -> str:
    return _WHITESPACE.sub(" ", text).strip()[:limit]


def title_transcript(messages: Sequence[Message], limit: int = _TITLE_TRANSCRIPT_CHARS) -> str:
    """把对话压成给模型起标题用的转写, 只留人类与助手的正文。"""
    lines: list[str] = []
    for message in messages:
        if isinstance(message, UserMessage) and user_turn(message):
            text = _human_text(message)
            snippet = _snippet(text) if text is not None else ""
            if snippet:
                lines.append(f"User: {snippet}")
        elif isinstance(message, AssistantMessage):
            text = "".join(
                block.text for block in message.content if isinstance(block, TextContent)
            )
            snippet = _snippet(text)
            if snippet:
                lines.append(f"Assistant: {snippet}")
    joined = "\n".join(lines)
    if len(joined) <= limit:
        return joined
    head = joined[: limit // 4]
    return f"{head}\n…\n{joined[-(limit - len(head)) :]}"


def _clean_title(text: str) -> str:
    line = next((item.strip() for item in text.splitlines() if item.strip()), "")
    line = _TITLE_PREFIX.sub("", line).strip().strip(_TITLE_WRAP).strip()
    return normalize_title(line)


def generate_title(stream: StreamFn, messages: Sequence[Message]) -> str | None:
    """用当前模型把对话起成一行标题; 空对话, 空结果或调用失败返回 None。"""
    transcript = title_transcript(messages)
    if not transcript:
        return None
    request = StreamRequest(
        messages=[UserMessage(content=f"{_TITLE_PROMPT}\n\n{transcript}", timestamp=0)],
        tools=[],
    )
    try:
        text = "".join(chunk.text for chunk in stream(request) if isinstance(chunk, TextDelta))
    except Exception:  # 标题只是锦上添花, 不能拖垮本轮
        return None
    return _clean_title(text) or None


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
    "count_turns",
    "generate_title",
    "normalize_title",
    "session_title",
    "title_from_entries",
    "title_transcript",
)
