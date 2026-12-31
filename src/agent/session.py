"""会话存储。一行一条 JSON, 追加写, 永不改历史。

每个文件第一行是文件头, 之后每条有 id 与 parent_id, 连成一棵树。
把某个 id 当叶子, 顺着 parent_id 往回走就是一条分支, 也就是下一次请求的上下文。
分支、恢复、审计都从这棵树长出来。

磁盘是唯一真相:
- 追加走 os.open(O_APPEND) + 单次 os.write + os.fsync, 跨进程按路径加锁, 多线程不交错。
- v4 起每条是事件信封, seq 在写锁内单调分配; 读 v1-v3 的 kind 行先迁成事件。
- 新文件写 version 4, 旧文件不重写历史行; 同一个旧文件可以混有旧行和新事件行。
- v1 没有 version, 条目缺 id/parent_id/at 时按行号与文件头补齐。
- context() 只沿叶子到根的链回放, 负责段补丁、工具增删、压缩检查点与 context_edit。

格式的编解码在 entry.py, 本文件负责文件的读写、迁移与投影。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Protocol, cast

from filelock import FileLock

from ai.message import (
    AssistantContent,
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.tool import ToolDeclaration

from .compaction import build_summary_message, user_turn
from .entry import (
    CURRENT_SESSION_VERSION,
    BranchSummaryEntry,
    CompactionEntry,
    ContextEditEntry,
    CustomEntry,
    CustomMessageEntry,
    Event,
    LabelEntry,
    MessageEntry,
    ModelChangeEntry,
    Replace,
    SessionEntry,
    SessionHeader,
    SessionInfoEntry,
    ThinkingLevelChangeEntry,
    UsageEntry,
    entry_from_dict,
    event_to_entry,
)
from .lead import LeadStore
from .task_store import (
    Project,
    Rebuild,
    TaskBackend,
    TaskConflict,
    TaskCursor,
    TaskSnapshot,
    log_position,
    read_snapshot,
    task_path,
    task_revision,
)

# 追加锁按绝对路径登记, 保证同进程内多个 SessionStore 实例写同一文件时不交错。
_append_locks: dict[str, threading.Lock] = {}
_append_locks_guard = threading.Lock()


class SessionError(Exception):
    """会话文件读不懂或断链。一律带行号与原文片段, 不吞。"""


class StaleHistoryCursor(SessionError):
    """历史游标指向的消息已不在当前视图里。回退或重新编辑之后旧游标会这样失效。"""


@dataclass(frozen=True, slots=True, kw_only=True)
class ContextView:
    """回放之后的有效上下文。

    messages 是交给模型的消息序列, 段补丁与工具增删已经折叠成首个 SystemMessage。
    summary 是分支上最近一条压缩摘要, 没有为 None。
    entries 是参与回放的原始条目, 含状态类条目。
    message_ids 与 messages 一一对应, 合成的系统消息没有来源 id。
    """

    messages: list[Message]
    summary: str | None
    entries: list[SessionEntry]
    message_ids: list[str | None] = field(default_factory=list[str | None])
    # 历史里每次压缩的可见标记, 按展开前的消息下标定位.
    marks: tuple[CompactionMark, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class CompactionMark:
    """历史里的一次压缩标记: 落点 before 是它前面的消息条数."""

    id: str
    before: int
    summary: str
    tokens_before: int
    tokens_after: int | None = None
    folded: int | None = None
    at: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoryPage:
    """历史分页的一页。cursor 是更早一页的 before 游标, 没有更早内容时为 None。"""

    view: ContextView
    has_more: bool = False
    cursor: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionRecovery:
    """一次显式崩溃恢复的结果。

    events 是可恢复前缀, 已补合成未完成工具调用的结果并重排 seq;
    repairs 是逐条修复说明; bad_line 是第一条读不懂的行号, 没有为 None;
    busy 表示前缀末尾有未闭合的 compaction/start。
    """

    events: list[Event]
    repairs: list[str]
    busy: bool = False
    bad_line: int | None = None


@dataclass(slots=True)
class TreeNode:
    """树上的一个节点。children 已按写入时刻排好序。"""

    entry: SessionEntry
    children: list[TreeNode]
    label: str | None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id() -> str:
    return secrets.token_hex(4)


# 会话 id 是 128 bit 随机十六进制, 32 个字符。新建会话的文件名以它为尾段,
# 文件头没有 id 时也从文件名尾段取, 两者总是一致.
_SESSION_ID_BYTES = 16
_SESSION_ID_TAIL = re.compile(r"(?:^|-)([0-9a-f]{32})$")


def new_session_id() -> str:
    """生成会话 id: 128 bit 随机十六进制, 32 个字符."""
    return secrets.token_hex(_SESSION_ID_BYTES)


def session_id_from_path(path: str | Path) -> str | None:
    """从会话文件名尾段解析会话 id; 名字里没有 32 位十六进制尾段时返回 None."""
    match = _SESSION_ID_TAIL.search(Path(path).stem)
    return None if match is None else match.group(1)


def _path_key(path: Path) -> str:
    return str(path.absolute())


def _lock_for(path: Path) -> threading.Lock:
    key = _path_key(path)
    with _append_locks_guard:
        lock = _append_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _append_locks[key] = lock
        return lock


def _writer(path: Path) -> FileLock:
    return FileLock(path.parent / ".locks" / (path.name + ".lock"), timeout=15)


def _allocate_seq(path: Path) -> int:
    """跨进程在同一把锁内取日志尾序号, 旧版无序号的会话按事件行计。"""
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        n = 4096
        while True:
            stream.seek(max(0, size - n))
            tail = stream.read().rstrip()
            start = tail.rfind(b"\n")
            if start >= 0 or n >= size:
                break
            n *= 2
        if not tail or start < 0:
            return 1
        last = json.loads(tail[start + 1 :])
        if isinstance(last.get("seq"), int):
            return last["seq"] + 1
        stream.seek(0)
        return sum(1 for line in stream if line.strip())


def _snippet(line: str, limit: int = 80) -> str:
    text = line.strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def _line_error(lineno: int, reason: str, line: str) -> SessionError:
    return SessionError(f"第 {lineno} 行: {reason}; 原文: {_snippet(line)!r}")


def _parse_json(line: str, lineno: int) -> object:
    try:
        parsed: object = json.loads(line)
    except json.JSONDecodeError as error:
        raise _line_error(lineno, f"不是合法 JSON: {error.msg}", line) from error
    return parsed


def _as_object(value: object, lineno: int, line: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise _line_error(lineno, f"该是对象, 实际是 {type(value).__name__}", line)
    return cast("dict[str, JsonValue]", value)


def _decode_header(data: dict[str, JsonValue], lineno: int, line: str) -> SessionHeader:
    raw_version = data.get("version")
    if raw_version is None:
        version = 1
    elif isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise _line_error(lineno, "version 应为整数", line)
    else:
        version = raw_version
    if version < 1 or version > CURRENT_SESSION_VERSION:
        raise _line_error(lineno, f"版本不支持: {version}", line)
    ident = data.get("id")
    at = data.get("at")
    cwd = data.get("cwd")
    if not isinstance(ident, str):
        raise _line_error(lineno, "文件头缺字符串字段 id", line)
    if not isinstance(at, str):
        raise _line_error(lineno, "文件头缺字符串字段 at", line)
    if not isinstance(cwd, str):
        raise _line_error(lineno, "文件头缺字符串字段 cwd", line)
    return SessionHeader(id=ident, at=at, cwd=cwd, version=version)


def _read_header_line(path: Path) -> SessionHeader | None:
    """读文件第一条非空行。文件不存在或为空返回 None, 有其他内容时必须能解出文件头。"""
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, start=1):
            if line.strip():
                data = _as_object(_parse_json(line, index), index, line)
                return _decode_header(data, index, line)
    return None


def _is_event_line(data: dict[str, JsonValue]) -> bool:
    """v4 事件行有 type 没有 kind; 旧版条目行有 kind。"""
    return isinstance(data.get("type"), str) and "kind" not in data


def _decode_event(data: dict[str, JsonValue], lineno: int, line: str) -> Event:
    try:
        return Event.from_dict(data, 0)
    except ValueError as error:
        raise _line_error(lineno, str(error), line) from error


def _event_entry(event: Event, lineno: int, line: str) -> SessionEntry | None:
    """已知 type 解成条目, 未知 type 返回 None 并由调用方保留事件。"""
    try:
        return event_to_entry(event, 0)
    except ValueError as error:
        raise _line_error(lineno, str(error), line) from error


def _migrate_entry(
    data: dict[str, JsonValue],
    lineno: int,
    line: str,
    version: int,
    previous_id: str | None,
    header_at: str,
    seq: int,
) -> Event:
    """把旧版条目补成 v4 事件。只补缺失字段, 不改已有值。"""
    migrated = dict(data)
    if version < 2:
        if not isinstance(migrated.get("id"), str):
            migrated["id"] = f"v1-{lineno}"
        if "parent_id" not in migrated:
            migrated["parent_id"] = previous_id
        if not isinstance(migrated.get("at"), str):
            migrated["at"] = header_at
    elif not isinstance(migrated.get("at"), str):
        migrated["at"] = header_at
    if version < 3 and migrated.get("kind") == "model_change":
        legacy_model = migrated.get("model")
        if "model_id" not in migrated and isinstance(legacy_model, str):
            migrated["model_id"] = legacy_model
    entry = _decode_entry(migrated, lineno, line)
    return entry.to_event(seq=seq)


def _decode_entry(data: dict[str, JsonValue], lineno: int, line: str) -> SessionEntry:
    try:
        return entry_from_dict(data, 0)
    except ValueError as error:
        raise _line_error(lineno, str(error), line) from error


def _append_locked(path: Path, payload: dict[str, JsonValue]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY)
    try:
        written = os.write(fd, data)
        if written != len(data):
            raise SessionError(f"写入 {path} 只写了 {written}/{len(data)} 字节")
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_lines(path: Path, lines: list[dict[str, JsonValue]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(
        json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n" for line in lines
    )
    data = text.encode("utf-8")
    with _lock_for(path), _writer(path):
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC)
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise SessionError(f"写入 {path} 只写了 {written}/{len(data)} 字节")
            os.fsync(fd)
        finally:
            os.close(fd)


@dataclass(slots=True)
class _SystemReplay:
    """把分支上的所有 SystemMessage 折叠成一条当前提示与工具集。"""

    parts: list[str] = field(default_factory=list[str])
    sections: dict[str, str] = field(default_factory=dict[str, str])
    tools: dict[str, ToolDeclaration] = field(default_factory=dict[str, ToolDeclaration])
    complete: bool = False

    def apply(self, message: SystemMessage) -> None:
        if message.complete:
            # complete 消息是整份提示: 旧正文与段作废, 工具声明仍按增删继续叠加.
            self.parts.clear()
            self.sections.clear()
            self.complete = True
        if isinstance(message.content, str):
            text = message.content
        else:
            text = "".join(block.text for block in message.content)
        if text:
            self.parts.append(text)
        for name, value in (message.sections or {}).items():
            if value is None:
                self.sections.pop(name, None)
            else:
                self.sections[name] = value
        for declaration in message.tools_added or []:
            self.tools[declaration.name] = declaration
        for name in message.tools_removed or []:
            self.tools.pop(name, None)

    def build(self) -> SystemMessage | None:
        if not self.parts and not self.sections and not self.tools:
            return None
        return SystemMessage(
            content="\n\n".join(self.parts),
            timestamp=0,
            sections=dict(self.sections) if self.sections else None,
            tools_added=list(self.tools.values()) if self.tools else None,
            complete=self.complete,
        )


def _block_object(value: JsonValue) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ValueError(f"内容块应为对象, 实际是 {type(value).__name__}")
    return cast("dict[str, JsonValue]", value)


def _decode_user_content(raw: JsonValue) -> str | list[TextContent | ImageContent]:
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, list):
        raise ValueError("content 应为字符串或内容块列表")
    blocks: list[TextContent | ImageContent] = []
    for item in cast("list[JsonValue]", raw):
        block = _block_object(item)
        match block.get("type"):
            case "text":
                blocks.append(TextContent.from_dict(block))
            case "image":
                blocks.append(ImageContent.from_dict(block))
            case other:
                raise ValueError(f"未知内容块类型: {other!r}")
    return blocks


def _decode_assistant_content(raw: JsonValue) -> list[AssistantContent]:
    if isinstance(raw, str):
        return [TextContent(text=raw)]
    if not isinstance(raw, list):
        raise ValueError("content 应为字符串或内容块列表")
    blocks: list[AssistantContent] = []
    for item in cast("list[JsonValue]", raw):
        block = _block_object(item)
        match block.get("type"):
            case "text":
                blocks.append(TextContent.from_dict(block))
            case "thinking":
                blocks.append(ThinkingContent.from_dict(block))
            case "toolCall":
                blocks.append(ToolCall.from_dict(block))
            case other:
                raise ValueError(f"未知助手内容块类型: {other!r}")
    return blocks


def _decode_tool_result_content(raw: JsonValue) -> list[ToolResultContent]:
    if isinstance(raw, str):
        return [TextContent(text=raw)]
    if not isinstance(raw, list):
        raise ValueError("content 应为字符串或内容块列表")
    blocks: list[ToolResultContent] = []
    for item in cast("list[JsonValue]", raw):
        block = _block_object(item)
        match block.get("type"):
            case "text":
                blocks.append(TextContent.from_dict(block))
            case "image":
                blocks.append(ImageContent.from_dict(block))
            case other:
                raise ValueError(f"未知工具结果内容块类型: {other!r}")
    return blocks


def _edited_message(message: Message, edit: ContextEditEntry | None) -> Message | None:
    """应用一次 context_edit。None 表示把目标条目从上下文里删掉。

    用户消息支持 content 与 source_text 两个字段, 其余消息只换 content。
    source_text 为 null 表示清掉旧的原文, 否则历史界面会继续显示编辑前的文字。
    """
    if edit is None:
        return message
    replacement = edit.replacement
    if replacement is None:
        return None
    if not replacement:
        return message
    try:
        match message:
            case UserMessage():
                content = message.content
                source_text = message.source_text
                if "content" in replacement:
                    content = _decode_user_content(replacement["content"])
                if "source_text" in replacement:
                    source_text = _decode_source_text(replacement["source_text"])
                return replace(message, content=content, source_text=source_text)
            case AssistantMessage():
                raw = replacement.get("content")
                if raw is None:
                    return message
                return replace(message, content=_decode_assistant_content(raw))
            case ToolResultMessage():
                raw = replacement.get("content")
                if raw is None:
                    return message
                return replace(message, content=_decode_tool_result_content(raw))
            case _:
                return message
    except ValueError as error:
        raise SessionError(f"context_edit 目标 {edit.target_id} 内容替换失败: {error}") from error


def _decode_source_text(raw: JsonValue) -> str | None:
    if raw is None or isinstance(raw, str):
        return raw
    raise ValueError("source_text 应为字符串或 null")


def _recover_events(lines: list[str]) -> tuple[list[Event], list[str], int | None]:
    """宽松读文件: 遇到第一条坏行就停止, 保留此前的事件前缀并报行号。"""
    events: list[Event] = []
    repairs: list[str] = []
    header: SessionHeader | None = None
    version = 1
    header_at = ""
    previous_id: str | None = None
    for index, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            data = _as_object(_parse_json(line, index), index, line)
            if header is None:
                header = _decode_header(data, index, line)
                version = header.version
                header_at = header.at
                continue
            if version >= 4 or _is_event_line(data):
                event = _decode_event(data, index, line)
                entry = _event_entry(event, index, line)
                if entry is not None:
                    previous_id = entry.id
            else:
                event = _migrate_entry(
                    data, index, line, version, previous_id, header_at, len(events) + 1
                )
                migrated_entry = event_to_entry(event)
                assert migrated_entry is not None
                previous_id = migrated_entry.id
        except SessionError as error:
            repairs.append(f"第 {index} 行无法读取, 保留前 {len(events)} 条事件: {error}")
            return events, repairs, index
        events.append(event)
    return events, repairs, None


def _pending_tool_calls(events: list[Event]) -> dict[int, list[ToolCall]]:
    """按事件下标找出没有对应 tool/result 的 toolCall。"""
    results: set[str] = set()
    entries: list[SessionEntry | None] = []
    for event in events:
        entry = event_to_entry(event)
        entries.append(entry)
        if (
            entry is not None
            and isinstance(entry, MessageEntry)
            and isinstance(entry.message, ToolResultMessage)
        ):
            results.add(entry.message.tool_call_id)
    pending: dict[int, list[ToolCall]] = {}
    for index, entry in enumerate(entries):
        if entry is None or not isinstance(entry, MessageEntry):
            continue
        if not isinstance(entry.message, AssistantMessage):
            continue
        calls = [
            block
            for block in entry.message.content
            if isinstance(block, ToolCall) and block.id not in results
        ]
        if calls:
            pending[index] = calls
    return pending


def _close_pending_tool_calls(events: list[Event], repairs: list[str]) -> list[Event]:
    """给挂起的 toolCall 在其助手消息后补一条合成结果, 不拆配对。"""
    pending = _pending_tool_calls(events)
    if not pending:
        return events
    used_ids = {event.id for event in events}
    reparented: dict[int, Event] = {}
    rebuilt: list[Event] = []
    for index, event in enumerate(events):
        current = reparented.get(index, event)
        rebuilt.append(current)
        calls = pending.get(index)
        if not calls:
            continue
        parent_id = current.id
        for call in calls:
            ident = _recovery_id(call.id, used_ids)
            used_ids.add(ident)
            message = ToolResultMessage(
                tool_call_id=call.id,
                tool_name=call.name,
                content=[TextContent(text="(工具未执行: 崩溃恢复补合成结果, 结果未知)")],
                is_error=True,
                timestamp=0,
            )
            synthetic = Event(
                type="tool/result",
                seq=None,
                at=current.at,
                payload={"message": message.to_dict()},
                id=ident,
                parent_id=parent_id,
            )
            rebuilt.append(synthetic)
            parent_id = ident
            repairs.append(
                f"为未完成的工具调用 {call.id} ({call.name}) 补合成结果: 未执行, 结果未知"
            )
        # 原链上的下一条若挂在这条消息后, 改挂到最后一条合成结果后, 保持单链。
        if index + 1 < len(events) and events[index + 1].parent_id == current.id:
            reparented[index + 1] = replace(events[index + 1], parent_id=parent_id)
    return _renumber_events(rebuilt, repairs)


def _renumber_events(events: list[Event], repairs: list[str]) -> list[Event]:
    """补合成事件后把前缀 seq 重排为 1..N, 并同步换算 surface 替换区间。"""
    old_to_new = {
        event.seq: new_seq for new_seq, event in enumerate(events, start=1) if event.seq is not None
    }
    result: list[Event] = []
    for new_seq, event in enumerate(events, start=1):
        updated = replace(event, seq=new_seq)
        op = updated.surface_op
        if isinstance(op, Replace):
            start = old_to_new.get(op.start_seq)
            end = old_to_new.get(op.end_seq)
            if start is not None and end is not None:
                updated = replace(updated, surface_op=Replace(start_seq=start, end_seq=end))
        result.append(updated)
    repairs.append("补合成结果后把恢复前缀的 seq 重排为 1..N, surface 替换区间同步换算")
    return result


def _recovery_id(call_id: str, used: set[str]) -> str:
    base = f"recover-{call_id}"
    candidate = base
    suffix = 1
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _unclosed_compaction(events: list[Event]) -> bool:
    """文件级检查是否有 compaction/start 之后没有 end 或 summary。"""
    open_transaction = False
    for event in events:
        if event.type == "compaction/start":
            open_transaction = True
        elif event.type in ("compaction/end", "compaction/summary"):
            open_transaction = False
    return open_transaction


type SessionFile = tuple[float, str, Path, int]


def sessions_dir() -> Path:
    return Path.home() / ".tao" / "sessions"


def workspace_path(path: Path | str, *, strict: bool = False) -> Path:
    """macOS 的 resolve 保留输入大小写, 而终端的 getcwd 返回磁盘上的拼写."""
    resolved = Path(path).resolve(strict=strict)
    if sys.platform == "darwin":
        import fcntl

        with contextlib.suppress(OSError):
            fd = os.open(resolved, os.O_DIRECTORY | os.O_EVTONLY)
            try:
                raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
                return Path(os.fsdecode(raw.partition(b"\0")[0]))
            finally:
                os.close(fd)
    return resolved


def workspace_key(path: Path | str) -> str:
    """按存储时的路径拼写计算标识, 也用于校验旧版 Web 的 path.txt."""
    return hashlib.sha256(os.fsencode(os.path.normcase(Path(path)))).hexdigest()[:24]


def workspace_sessions_dir(root: Path, workspace: Path | str) -> Path:
    """会话属于工作目录, 不跟随进程启动目录或端口共享."""
    path = workspace_path(workspace)
    directory = root / "workspaces" / workspace_key(path)
    if sys.platform != "darwin" or (directory.is_dir() and any(directory.iterdir())):
        return directory
    # 旧版 Web 可能已按用户输入的大小写保存了会话, 复用原目录而不移动文件.
    for marker in sorted(directory.parent.glob("*/path.txt")):
        try:
            if marker.parent.is_symlink() or marker.is_symlink():
                continue
            recorded = Path(marker.read_text(encoding="utf-8"))
            if (
                str(recorded).casefold() == str(path).casefold()
                and workspace_key(recorded) == marker.parent.name
                and recorded.samefile(path)
            ):
                return marker.parent
        except (OSError, ValueError):
            continue
    return directory


class SessionBackend(Protocol):
    """路径是会话的逻辑标识. 后端负责原子建头、分配序号和追加."""

    directory: Path

    def lines(self, path: Path) -> list[str]: ...
    def ensure_header(self, path: Path, header: SessionHeader) -> SessionHeader: ...
    def append(self, path: Path, event: Event) -> Event: ...
    def install(self, path: Path, header: SessionHeader, events: list[Event]) -> None: ...
    def files(self, *, archived: bool | None = False) -> list[SessionFile]: ...
    def exists(self, path: Path) -> bool: ...
    def touch(self, path: Path) -> None: ...
    def discard(self, path: Path, *, protect_tasks: bool = False) -> None: ...
    def is_archived(self, path: Path) -> bool: ...
    def set_archived(self, path: Path, archived: bool) -> None: ...


class JsonlBackend:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = (directory or sessions_dir()).expanduser().resolve()
        self._task_cursor: TaskCursor | None = None

    def lines(self, path: Path, *, containing: str = "") -> list[str]:
        """锁内按行读取快照。只查标记时跳过无关长行的解码。"""
        marker = containing.encode()
        with _lock_for(path):
            if not path.exists():
                return []
            with path.open("rb", buffering=128 * 1024) as source:
                return [
                    line
                    for raw in source
                    if not marker or marker in raw
                    for line in raw.decode().splitlines()
                    if not containing or containing in line
                ]

    def ensure_header(self, path: Path, header: SessionHeader) -> SessionHeader:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock_for(path), _writer(path):
            existing = _read_header_line(path)
            if existing is not None:
                return existing
            _append_locked(path, header.to_dict())
            return header

    def append(self, path: Path, event: Event) -> Event:
        with _lock_for(path), _writer(path):
            stored = replace(event, seq=_allocate_seq(path))
            _append_locked(path, stored.to_dict())
            return stored

    def load_tasks(self, path: Path, rebuild: Rebuild) -> TaskSnapshot | None:
        if not path.is_file():
            return None
        with _lock_for(path), _writer(path):
            header = _read_header_line(path)
            if header is None:
                return None
            source = read_snapshot(path, header.id, self._task_cursor)
            if isinstance(source, TaskCursor):
                self._task_cursor = source
                return source.snapshot
            snapshot = rebuild(header.id, source) if source else None
            self._cache_tasks(path, header.id, snapshot)
            return snapshot

    def _cache_tasks(self, path: Path, session_id: str, snapshot: TaskSnapshot | None) -> None:
        # 日志已提交。快照失败时下次按日志恢复, 不让调用者重发。
        with contextlib.suppress(OSError):
            cursor = TaskCursor(path, session_id, log_position(path), snapshot)
            cursor.save()
            self._task_cursor = cursor

    def append_task(
        self, path: Path, event: Event, expected_revision: int, project: Project
    ) -> Event:
        with _lock_for(path), _writer(path):
            header = _read_header_line(path)
            if header is None:
                raise TaskConflict
            source = read_snapshot(path, header.id, self._task_cursor)
            if expected_revision != task_revision(source):
                raise TaskConflict
            stored = replace(event, seq=_allocate_seq(path))
            snapshot = project(stored)
            snapshot.validate_commit(header.id, stored)
            _append_locked(path, stored.to_dict())
            self._cache_tasks(path, header.id, snapshot)
            return stored

    def install(self, path: Path, header: SessionHeader, events: list[Event]) -> None:
        _write_lines(path, [header.to_dict(), *[event.to_dict() for event in events]])

    def files(self, *, archived: bool | None = False) -> list[SessionFile]:
        files: list[SessionFile] = []
        for path in self.directory.glob("*.jsonl"):
            try:
                stat = path.lstat()
                if not S_ISREG(stat.st_mode):
                    continue
                if archived is not None and self.is_archived(path) != archived:
                    continue
            except OSError:
                continue
            files.append((stat.st_mtime, path.name, path, stat.st_size))
        return files

    def exists(self, path: Path) -> bool:
        return path.is_file()

    def touch(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)

    def discard(self, path: Path, *, protect_tasks: bool = False) -> None:
        """删除一个空会话; 只用于自动关闭空会话, 正式会话仍只归档."""
        with LeadStore(self.directory).discard_guard(path), _lock_for(path), _writer(path):
            if protect_tasks and path.is_file() and (header := _read_header_line(path)):
                source = read_snapshot(path, header.id, self._task_cursor)
                if task_revision(source):
                    raise OSError("会话已有任务, 无法清理")
            path.unlink(missing_ok=True)
            task_path(path).unlink(missing_ok=True)
            marker = self._archive_marker(path)
            if marker.is_dir():
                with contextlib.suppress(OSError):
                    marker.rmdir()

    def _archive_marker(self, path: Path) -> Path:
        return path.with_name(path.name + ".archived")

    def is_archived(self, path: Path) -> bool:
        return self._archive_marker(path).is_dir()

    def set_archived(self, path: Path, archived: bool) -> None:
        marker = self._archive_marker(path)
        with LeadStore(self.directory).archive_guard(path), _lock_for(path):
            if not path.is_file():
                raise FileNotFoundError(path)
            if self.is_archived(path) == archived:
                return
            if archived:
                marker.mkdir(exist_ok=True)
            else:
                marker.rmdir()


class SessionStore:
    """一个会话文件。追加写, 当前叶子决定下一次追加挂在哪里。"""

    def __init__(
        self, path: str | Path | None = None, *, cwd: str, backend: SessionBackend | None = None
    ) -> None:
        self.backend = backend if backend is not None else JsonlBackend()
        self.path = (
            Path(path) if path is not None else self.backend.directory / f"{new_session_id()}.jsonl"
        )
        self.cwd = cwd
        self._entries: list[SessionEntry] | None = None
        self._events: list[Event] | None = None
        self._header: SessionHeader | None = None
        self._leaf: str | None = None
        self._lock = threading.RLock()

    def _load(self) -> None:
        if self._entries is not None:
            return
        events: list[Event] = []
        entries: list[SessionEntry] = []
        header: SessionHeader | None = None
        version = 1
        header_at = ""
        previous_id: str | None = None
        if lines := self.backend.lines(self.path):
            for index, line in enumerate(lines, start=1):
                if not line.strip():
                    continue
                data = _as_object(_parse_json(line, index), index, line)
                if header is None:
                    header = _decode_header(data, index, line)
                    version = header.version
                    header_at = header.at
                    continue
                if version >= 4 or _is_event_line(data):
                    event = _decode_event(data, index, line)
                    entry = _event_entry(event, index, line)
                    if entry is not None:
                        entries.append(entry)
                        previous_id = entry.id
                else:
                    event = _migrate_entry(
                        data, index, line, version, previous_id, header_at, len(events) + 1
                    )
                    migrated_entry = event_to_entry(event)
                    assert migrated_entry is not None
                    entries.append(migrated_entry)
                    previous_id = migrated_entry.id
                events.append(event)
        self._header = header
        self._events = events
        self._entries = entries
        self._leaf = entries[-1].id if entries else None

    @property
    def header(self) -> SessionHeader | None:
        self._load()
        return self._header

    def events(self) -> list[Event]:
        """磁盘上的事件序列,含暂不认识的 type; seq 已分配。"""
        self._load()
        assert self._events is not None
        return list(self._events)

    def entries(self) -> list[SessionEntry]:
        self._load()
        assert self._entries is not None
        return list(self._entries)

    def is_empty(self) -> bool:
        """还没有对话内容: 只有系统提示、模型/思考变更、用量或自定义元数据时也算空."""
        self._load()
        assert self._entries is not None
        if any(event.type == "team/task" for event in self._events or ()):
            return False
        return all(
            isinstance(
                entry,
                (
                    ModelChangeEntry,
                    ThinkingLevelChangeEntry,
                    UsageEntry,
                    CustomEntry,
                    SessionInfoEntry,
                ),
            )
            or (
                isinstance(entry, MessageEntry)
                and (
                    isinstance(entry.message, SystemMessage)
                    or (isinstance(entry.message, UserMessage) and entry.message.settings_notice)
                )
            )
            for entry in self._entries
        )

    def recover(self) -> SessionRecovery:
        """显式崩溃恢复入口。只读文件, 不改默认 load 的严格报错行为。

        返回可恢复前缀、修复清单、坏行行号与未闭合压缩标记; 不写盘, 不改
        本实例已加载的状态。调用方决定是否用前缀重建会话。
        """
        events, repairs, bad_line = _recover_events(self.backend.lines(self.path))
        busy = _unclosed_compaction(events)
        if busy:
            repairs.append("检测到未闭合的 compaction/start, 恢复视图标记 busy")
        events = _close_pending_tool_calls(events, repairs)
        return SessionRecovery(events=events, repairs=repairs, busy=busy, bad_line=bad_line)

    def get_entry(self, entry_id: str) -> SessionEntry | None:
        self._load()
        assert self._entries is not None
        for entry in self._entries:
            if entry.id == entry_id:
                return entry
        return None

    @property
    def leaf(self) -> str | None:
        self._load()
        return self._leaf

    def checkout(self, entry_id: str | None) -> None:
        """把下一次追加挂到指定条目后面。不传就是回到最新一条。"""
        self._load()
        if entry_id is not None and self.get_entry(entry_id) is None:
            raise SessionError(f"没有这条条目: {entry_id}")
        self._leaf = entry_id

    def _fresh_id(self) -> str:
        assert self._entries is not None
        used = {entry.id for entry in self._entries}
        for _ in range(100):
            candidate = _new_id()
            if candidate not in used:
                return candidate
        return secrets.token_hex(16)

    def ensure_id(self) -> str:
        """为未发过消息的会话预留稳定身份。"""
        return self.ensure_header().id

    def ensure_header(self) -> SessionHeader:
        """为尚未写入消息的会话分配稳定身份, 不添加历史条目。"""
        with self._lock:
            self._load()
            self._ensure_header()
            assert self._header is not None
            return self._header

    def _ensure_header(self) -> None:
        if self._header is not None:
            return
        ident = session_id_from_path(self.path) or new_session_id()
        header = SessionHeader(id=ident, at=_now_iso(), cwd=self.cwd)
        self._header = self.backend.ensure_header(self.path, header)

    def _record_event(self, event: Event) -> None:
        assert self._events is not None and self._entries is not None
        self._events.append(event)
        entry = event_to_entry(event)
        if entry is None:
            return
        self._entries.append(entry)
        self._leaf = entry.id

    def refresh(self) -> None:
        """外部写者已提交。先成功解码, 再替换旧缓存。"""
        with self._lock:
            previous = self._entries
            branched = previous and self._leaf != previous[-1].id
            fresh = SessionStore(self.path, cwd=self.cwd, backend=self.backend)
            fresh._load()
            if (
                branched
                and fresh.header == self._header
                and (self._leaf is None or fresh.get_entry(self._leaf) is not None)
            ):
                fresh._leaf = self._leaf
            self._entries, self._events = fresh._entries, fresh._events
            self._header, self._leaf = fresh._header, fresh._leaf

    def append_event(self, event: Event, *, task: tuple[int, Project] | None = None) -> Event:
        """通用事件追加口。任务写入带先前版本与投影函数, seq 由后端分配。"""
        with self._lock:
            self._load()
            self._ensure_header()
            prepared = replace(
                event,
                id=self._fresh_id() if event.id == "" else event.id,
                parent_id=self._leaf if event.parent_id is None else event.parent_id,
                at=_now_iso() if event.at == "" else event.at,
            )
            if task is not None and isinstance(self.backend, TaskBackend):
                stored = self.backend.append_task(self.path, prepared, *task)
            else:
                stored = self.backend.append(self.path, prepared)
            self._record_event(stored)
            return stored

    def append_entry(self, entry: SessionEntry) -> SessionEntry:
        """通用条目追加口。id/parent_id/at 由 store 补, 其余字段原样保留。"""
        with self._lock:
            self._load()
            self._ensure_header()
            prepared = replace(entry, id=self._fresh_id(), parent_id=self._leaf, at=_now_iso())
            stored = self.backend.append(self.path, prepared.to_event())
            self._record_event(stored)
            return prepared

    def append_message(self, message: Message) -> MessageEntry:
        entry = MessageEntry(id="", parent_id=None, at="", message=message)
        return cast("MessageEntry", self.append_entry(entry))

    def append_model_change(
        self, provider: str, model_id: str, thinking_level: str | None = None
    ) -> ModelChangeEntry:
        entry = ModelChangeEntry(
            id="",
            parent_id=None,
            at="",
            provider=provider,
            model_id=model_id,
            thinking_level=thinking_level,
        )
        return cast("ModelChangeEntry", self.append_entry(entry))

    def append_thinking_level_change(self, level: str) -> ThinkingLevelChangeEntry:
        entry = ThinkingLevelChangeEntry(id="", parent_id=None, at="", thinking_level=level)
        return cast("ThinkingLevelChangeEntry", self.append_entry(entry))

    def append_usage(
        self,
        usage_kind: str,
        provider: str,
        model: str,
        usage: Usage,
        note: str | None = None,
    ) -> UsageEntry:
        entry = UsageEntry(
            id="",
            parent_id=None,
            at="",
            usage_kind=usage_kind,
            provider=provider,
            model=model,
            usage=usage,
            note=note,
        )
        return cast("UsageEntry", self.append_entry(entry))

    def append_compaction(
        self,
        summary: str,
        first_kept_entry_id: str,
        tokens_before: int,
        *,
        usage: Usage | None = None,
        from_hook: bool = False,
        system_message: SystemMessage | None = None,
        folded: int | None = None,
        tokens_after: int | None = None,
    ) -> CompactionEntry:
        entry = CompactionEntry(
            id="",
            parent_id=None,
            at="",
            summary=summary,
            first_kept_entry_id=first_kept_entry_id,
            tokens_before=tokens_before,
            usage=usage,
            from_hook=from_hook,
            system_message=system_message,
            folded=folded,
            tokens_after=tokens_after,
        )
        return cast("CompactionEntry", self.append_entry(entry))

    def append_branch_summary(
        self,
        from_id: str,
        summary: str,
        details: JsonValue = None,
        usage: Usage | None = None,
        *,
        from_hook: bool = False,
    ) -> BranchSummaryEntry:
        entry = BranchSummaryEntry(
            id="",
            parent_id=None,
            at="",
            from_id=from_id,
            summary=summary,
            details=details,
            usage=usage,
            from_hook=from_hook,
        )
        return cast("BranchSummaryEntry", self.append_entry(entry))

    def append_custom(self, custom_kind: str, data: JsonValue = None) -> CustomEntry:
        entry = CustomEntry(id="", parent_id=None, at="", custom_kind=custom_kind, data=data)
        return cast("CustomEntry", self.append_entry(entry))

    def append_custom_message(
        self,
        custom_kind: str,
        content: str,
        details: JsonValue = None,
        display: bool = False,
    ) -> CustomMessageEntry:
        entry = CustomMessageEntry(
            id="",
            parent_id=None,
            at="",
            custom_kind=custom_kind,
            content=content,
            details=details,
            display=display,
        )
        return cast("CustomMessageEntry", self.append_entry(entry))

    def append_context_edit(
        self, target_id: str, replacement: dict[str, JsonValue] | None
    ) -> ContextEditEntry:
        entry = ContextEditEntry(
            id="", parent_id=None, at="", target_id=target_id, replacement=replacement
        )
        return cast("ContextEditEntry", self.append_entry(entry))

    def _editable_user_message(
        self, target_id: str, *, action: str
    ) -> tuple[list[SessionEntry], int]:
        """校验编辑或回退目标, 返回当前分支与目标下标; 调用方须持锁并已加载。"""
        target = self.get_entry(target_id)
        if target is None:
            raise SessionError(f"没有这条条目: {target_id}")
        if not isinstance(target, MessageEntry) or not isinstance(target.message, UserMessage):
            raise SessionError(f"只能{action}用户消息")
        if not user_turn(target.message):
            raise SessionError(f"注入的通知不能{action}")
        if target_id not in self.context().message_ids:
            raise SessionError(f"这条消息不在当前上下文中, 不能{action}")
        branch = self.branch()
        index = next(i for i, entry in enumerate(branch) if entry.id == target_id)
        return branch, index

    def _drop_context_tail(self, branch: list[SessionEntry], start: int) -> list[ContextEditEntry]:
        """用 context_edit 把分支上目标之后的旧消息从上下文里删掉。"""
        return [
            self.append_context_edit(entry.id, None)
            for entry in branch[start:]
            if isinstance(entry, CustomMessageEntry)
            or (isinstance(entry, MessageEntry) and not isinstance(entry.message, SystemMessage))
        ]

    def edit_user_message(
        self,
        target_id: str,
        content: str | list[TextContent | ImageContent],
        *,
        source_text: str | None = None,
    ) -> list[ContextEditEntry]:
        """原位改写 target_id 这条用户消息, 并把它之后的旧消息从上下文里删掉。

        只追加 context_edit 事件, 不改写已有行: 旧消息仍留在日志里, 但不再进
        上下文与历史。目标必须在当前分支的模型上下文里且是人类发出的消息。
        """
        with self._lock:
            self._load()
            branch, index = self._editable_user_message(target_id, action="重新编辑")
            replacement: dict[str, JsonValue] = {
                "content": (
                    content if isinstance(content, str) else [block.to_dict() for block in content]
                ),
                "source_text": source_text,
            }
            edits = [self.append_context_edit(target_id, replacement)]
            edits.extend(self._drop_context_tail(branch, index + 1))
            return edits

    def rewind_user_message(self, target_id: str) -> list[ContextEditEntry]:
        """回退到 target_id 之前: 删掉这条用户消息与它之后的旧消息。

        与 edit_user_message 一样只追加 context_edit 事件, 旧行留在日志里。
        目标必须在当前分支的模型上下文里且是人类发出的消息。
        """
        with self._lock:
            self._load()
            branch, index = self._editable_user_message(target_id, action="回退")
            edits = [self.append_context_edit(target_id, None)]
            edits.extend(self._drop_context_tail(branch, index + 1))
            return edits

    def add_label(self, target_id: str, label: str | None) -> LabelEntry:
        """给条目起个名字。label 为 None 表示清掉。"""
        self._load()
        if self.get_entry(target_id) is None:
            raise SessionError(f"没有这条条目: {target_id}")
        entry = LabelEntry(id="", parent_id=None, at="", target_id=target_id, label=label)
        return cast("LabelEntry", self.append_entry(entry))

    def set_session_info(self, name: str | None) -> SessionInfoEntry:
        """写会话元数据。名字里的换行会压成空格, 空名字表示清掉。"""
        clean = None if name is None else name.replace("\r", " ").replace("\n", " ").strip() or None
        entry = SessionInfoEntry(id="", parent_id=None, at="", name=clean)
        return cast("SessionInfoEntry", self.append_entry(entry))

    def branch(self, leaf_id: str | None = None) -> list[SessionEntry]:
        """从叶子顺着 parent_id 走回根, 返回正序的分支。"""
        self._load()
        assert self._entries is not None
        by_id = {entry.id: entry for entry in self._entries}
        current = leaf_id if leaf_id is not None else self._leaf
        chain: list[SessionEntry] = []
        while current is not None:
            entry = by_id.get(current)
            if entry is None:
                raise SessionError(f"断链: 找不到 {current}")
            chain.append(entry)
            current = entry.parent_id
        chain.reverse()
        return chain

    def _context_entries(self, branch: list[SessionEntry]) -> list[SessionEntry]:
        """压缩感知的条目选择: 最近一条压缩条目加保留区段, 再拼上其后的条目。"""
        compaction: CompactionEntry | None = None
        compaction_index = -1
        for index, entry in enumerate(branch):
            if isinstance(entry, CompactionEntry):
                compaction = entry
                compaction_index = index
        if compaction is None:
            return list(branch)
        context: list[SessionEntry] = [compaction]
        found_first_kept = False
        for entry in branch[:compaction_index]:
            if entry.id == compaction.first_kept_entry_id:
                found_first_kept = True
            if not found_first_kept:
                continue
            if isinstance(entry, MessageEntry) and isinstance(entry.message, SystemMessage):
                continue
            context.append(entry)
        if not found_first_kept:
            raise SessionError(
                f"压缩条目 {compaction.id} 指向了不存在的条目: {compaction.first_kept_entry_id}"
            )
        context.extend(branch[compaction_index + 1 :])
        return context

    def context_usage(self) -> tuple[int, int] | None:
        """当前分支最近一次会话输入的 token 数和请求窗口, 缺少可靠读数时返回 None。"""
        branch = self.branch()
        ids = {entry.id for entry in branch}
        for event in reversed(self.events()):
            if event.type == "request/header" and (
                event.parent_id is None or event.parent_id in ids
            ):
                header = event.payload
                break
        else:
            return None
        window = header.get("context_window")
        adapter = header.get("adapter")
        if window is None and isinstance(adapter, dict):
            window = adapter.get("context_window")
        if type(window) is not int or window <= 0:
            return None

        route = header.get("provider"), header.get("model")
        used = None
        follows_assistant = False
        for entry in branch:
            if isinstance(entry, (CompactionEntry, ContextEditEntry, ModelChangeEntry)):
                used = entry.tokens_after if isinstance(entry, CompactionEntry) else None
                follows_assistant = False
            elif isinstance(entry, MessageEntry):
                message = entry.message
                if isinstance(message, AssistantMessage) and not follows_assistant:
                    if (message.provider, message.model) == route:
                        used = message.usage.context_tokens or used
                    else:
                        used = None
                follows_assistant = isinstance(message, AssistantMessage)
        return (used, window) if used is not None and used > 0 else None

    def context(self, leaf_id: str | None = None) -> ContextView:
        """沿叶子到根的链回放, 得到下一次请求的消息序列。"""
        branch = self.branch(leaf_id)
        return self._replay_context(self._context_entries(branch))

    def history(self, leaf_id: str | None = None) -> ContextView:
        """给会话导航回放完整分支, 保留编辑和隐藏操作, 不套用模型压缩检查点."""
        return self._replay_context(self.branch(leaf_id), include_summary=False)

    def history_messages(self, leaf_id: str | None = None) -> list[Message]:
        return self.history(leaf_id).messages

    def history_page(
        self,
        leaf_id: str | None = None,
        *,
        limit: int | None = None,
        before: str | None = None,
    ) -> HistoryPage:
        """按轮次切当前历史, 最近一轮优先返回. 切页只切完整轮次."""
        return page_history(self.history(leaf_id), limit=limit, before=before)

    def _replay_context(
        self, entries: list[SessionEntry], *, include_summary: bool = True
    ) -> ContextView:
        edits: dict[str, ContextEditEntry] = {}
        for entry in entries:
            if isinstance(entry, ContextEditEntry):
                edits[entry.target_id] = entry
        system = _SystemReplay()
        messages: list[Message] = []
        message_ids: list[str | None] = []
        marks: list[CompactionMark] = []

        def add(entry_id: str, message: Message) -> None:
            messages.append(message)
            message_ids.append(entry_id)

        summary: str | None = None
        compaction_seen = False
        for entry in entries:
            match entry:
                case MessageEntry():
                    if isinstance(entry.message, SystemMessage):
                        system.apply(entry.message)
                        continue
                    edited = _edited_message(entry.message, edits.get(entry.id))
                    if edited is not None:
                        add(entry.id, edited)
                case CompactionEntry():
                    if not include_summary:
                        marks.append(
                            CompactionMark(
                                id=entry.id,
                                before=len(messages),
                                summary=entry.summary,
                                tokens_before=entry.tokens_before,
                                tokens_after=entry.tokens_after,
                                folded=entry.folded,
                                at=entry.at,
                            )
                        )
                        continue
                    if compaction_seen:
                        continue
                    compaction_seen = True
                    summary = entry.summary
                    if entry.system_message is not None:
                        system.apply(entry.system_message)
                    add(entry.id, build_summary_message(entry.summary))
                case BranchSummaryEntry():
                    add(
                        entry.id,
                        UserMessage(content=f"(branch summary)\n{entry.summary}", timestamp=0),
                    )
                case CustomMessageEntry():
                    edited = _edited_message(
                        UserMessage(content=entry.content, timestamp=0), edits.get(entry.id)
                    )
                    if edited is not None:
                        add(entry.id, edited)
                case _:
                    continue
        head = system.build()
        if head is not None:
            messages.insert(0, head)
            message_ids.insert(0, None)
            if marks:
                marks = [replace(mark, before=mark.before + 1) for mark in marks]
        return ContextView(
            messages=messages,
            summary=summary,
            entries=entries,
            message_ids=message_ids,
            marks=tuple(marks),
        )

    def messages(self, leaf_id: str | None = None) -> list[Message]:
        return list(self.context(leaf_id).messages)

    def legacy_context(self, leaf_id: str | None = None) -> ContextView:
        """context() 的别名, 供回放对账。"""
        return self.context(leaf_id)

    def last_model(self, leaf_id: str | None = None) -> tuple[str, str] | None:
        """分支上最近一次换模型的记录, 没有就是 None。"""
        for entry in reversed(self.branch(leaf_id)):
            if isinstance(entry, ModelChangeEntry):
                return entry.provider, entry.model_id
        return None

    def last_thinking_level(self, leaf_id: str | None = None) -> str | None:
        """分支上最近一次思考档位, 没有就是 None.

        model/thinking 与 model_change 都算. model_change 没记档位时继续往前找,
        不把更早的选择清掉.
        """
        for entry in reversed(self.branch(leaf_id)):
            if isinstance(entry, ThinkingLevelChangeEntry):
                return entry.thinking_level
            if isinstance(entry, ModelChangeEntry) and entry.thinking_level is not None:
                return entry.thinking_level
        return None

    def labels(self) -> dict[str, str]:
        """条目 id 到最新标签的映射。None 或空标签表示清掉。"""
        result: dict[str, str] = {}
        for entry in self.entries():
            if not isinstance(entry, LabelEntry):
                continue
            if entry.label:
                result[entry.target_id] = entry.label
            else:
                result.pop(entry.target_id, None)
        return result

    def tree(self) -> list[TreeNode]:
        """返回整棵树的根节点列表, 每个节点带 children 与解析后的 label。"""
        entries = self.entries()
        labels = self.labels()
        nodes: dict[str, TreeNode] = {}
        for entry in entries:
            nodes[entry.id] = TreeNode(entry=entry, children=[], label=labels.get(entry.id))
        roots: list[TreeNode] = []
        for entry in entries:
            node = nodes[entry.id]
            parent_id = entry.parent_id
            if parent_id is None or parent_id == entry.id or parent_id not in nodes:
                roots.append(node)
            else:
                nodes[parent_id].children.append(node)
        for node in nodes.values():
            node.children.sort(key=lambda child: child.entry.at)
        return roots

    def child_path(self) -> Path:
        directory = self.path.parent / "children"
        if directory.is_symlink():
            raise SessionError("子会话目录不能是符号链接")
        return directory / f"{new_session_id()}.jsonl"

    def _new_session_path(self, tag: str) -> Path:
        suffix = self.path.suffix or ".jsonl"
        stem = re.sub(r"\.fork-[a-f0-9]{32}$", "", self.path.stem)
        return self.path.with_name(f"{stem}.{tag}-{new_session_id()}{suffix}")

    def _install(self, header: SessionHeader, entries: list[SessionEntry]) -> None:
        self._header = header
        self._entries = list(entries)
        self._leaf = entries[-1].id if entries else None
        events = [entry.to_event(seq=seq) for seq, entry in enumerate(entries, start=1)]
        self._events = events
        self.backend.install(self.path, header, events)

    def fork(
        self,
        target_id: str,
        *,
        parent_session: SessionStore | None = None,
        preserve_edits: bool = False,
    ) -> SessionStore:
        """复制 target_id 及之前的分支。preserve_edits 保留其后对这段历史的编辑和隐藏。"""
        self._load()
        if self.get_entry(target_id) is None:
            raise SessionError(f"没有这条条目: {target_id}")
        chain = self.branch(target_id)
        if preserve_edits:
            included = {item.id for item in chain}
            for entry in self.branch()[len(chain) :]:
                if isinstance(entry, ContextEditEntry) and entry.target_id in included:
                    chain.append(replace(entry, parent_id=chain[-1].id))
        path = parent_session.child_path() if parent_session else self._new_session_path("fork")
        store = SessionStore(path, cwd=self.cwd, backend=self.backend)
        header = SessionHeader(
            id=session_id_from_path(path) or new_session_id(), at=_now_iso(), cwd=self.cwd
        )
        store._install(header, chain)
        return store

    def clone(self) -> SessionStore:
        """把当前可见历史复制到一个新会话文件。"""
        leaf = self.leaf
        if leaf is None:
            raise SessionError("空会话不能克隆")
        return self.fork(leaf)


def _history_visible(message: Message) -> bool:
    """会出现在历史里的消息: 跳过系统提示和设置通知."""
    if isinstance(message, SystemMessage):
        return False
    return not (isinstance(message, UserMessage) and message.settings_notice)


def _history_recent_start(messages: Sequence[Message], end: int, limit: int) -> int:
    """从 end 往前取不超过 limit 条可见消息, 但只从用户轮次的起点切开."""
    start: int | None = None
    fallback = end
    total = 0
    for index in range(end - 1, -1, -1):
        message = messages[index]
        if not _history_visible(message):
            continue
        total += 1
        if start is not None and total > limit:
            return start
        # 未遇到用户前即使超限也要继续找轮首。全程无用户才按条数切。
        if start is None and total <= limit:
            fallback = index
        if isinstance(message, UserMessage):
            start = index
            if total >= limit:
                return start
    return fallback if start is None else 0


def page_history(
    view: ContextView, *, limit: int | None = None, before: str | None = None
) -> HistoryPage:
    """把历史视图切成最近一页或 before 游标之前的一页.

    messages 与 message_ids 一一对应; before 是上一页返回的 cursor, 指向
    那一页最老的一条可见消息。limit 限制可见消息条数, 但单轮超过上限时
    整轮保留, 不把工具调用和它的结果拆开。
    """
    messages = view.messages
    ids = view.message_ids
    end = len(messages)
    if before is not None:
        try:
            end = ids.index(before)
        except ValueError:
            raise StaleHistoryCursor(f"没有这条历史游标: {before}") from None
    if limit is None:
        start = 0
    else:
        if limit < 1:
            raise SessionError("limit 必须是正整数")
        start = _history_recent_start(messages, end, limit)
    marks = tuple(
        replace(mark, before=mark.before - start)
        for mark in view.marks
        if start < mark.before <= end or (start == 0 and mark.before == 0)
    )
    page = ContextView(
        messages=messages[start:end],
        summary=view.summary,
        entries=view.entries,
        message_ids=ids[start:end],
        marks=marks,
    )
    has_more = start > 0
    cursor: str | None = None
    if has_more:
        for index in range(start, end):
            if _history_visible(messages[index]) and ids[index] is not None:
                cursor = ids[index]
                break
        if cursor is None:
            raise SessionError("历史分页缺少游标")
    return HistoryPage(view=page, has_more=has_more, cursor=cursor)


__all__ = (
    "CompactionMark",
    "ContextView",
    "HistoryPage",
    "JsonlBackend",
    "SessionBackend",
    "SessionError",
    "SessionFile",
    "SessionRecovery",
    "SessionStore",
    "StaleHistoryCursor",
    "TreeNode",
    "new_session_id",
    "page_history",
    "session_id_from_path",
    "sessions_dir",
    "workspace_key",
    "workspace_path",
    "workspace_sessions_dir",
)
