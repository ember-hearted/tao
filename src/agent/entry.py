"""会话条目。磁盘上的一行一条,追加写,永不修改。

每条有 id 和 parent_id,连起来是一棵树。当前分支的末端叫叶子,
顺着 parent_id 往回走就得到这次请求的全部历史。
分支、恢复、压缩、审计都从这棵树长出来。

磁盘行从 v4 起是事件信封: type/seq/at/id/parent_id/payload。
内存里仍是 11 种条目数据类,Event 只是读写边界。读 v1-v3 的 kind 行时
经迁移转成事件再进同一入口,旧文件不重写。

时间戳有两个,故意的:条目上的 at 是写入时刻,ISO 字符串,人读日志友好;
消息里的 timestamp 是消息生成时刻,毫秒数,程序算间隔方便。

序列化: 条目有 to_dict/from_dict,事件有 to_dict/from_dict,解码错误带行号。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Self, cast

from ai.message import (
    AssistantMessage,
    JsonValue,
    Message,
    SystemMessage,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_from_dict,
)

# 版本号。字段形状一变就要加一。读 v1-v3,写 v4。
CURRENT_SESSION_VERSION: int = 4

# 条目种类的规范集合。测试拿它和分派表对账。
ENTRY_KINDS: tuple[str, ...] = (
    "message",
    "model_change",
    "thinking_level_change",
    "usage",
    "compaction",
    "branch_summary",
    "custom",
    "custom_message",
    "context_edit",
    "label",
    "session_info",
)

# 事件类型的规范集合,按 ADR 0002 的命名空间。测试拿它和分派表对账。
# subagent/descriptor 与 team/task 是 log-only 事件, 不进条目树。
EVENT_TYPES: tuple[str, ...] = (
    "user/message",
    "assistant/message",
    "tool/result",
    "system/message",
    "model/selection",
    "model/thinking",
    "usage/record",
    "compaction/start",
    "compaction/summary",
    "compaction/end",
    "branch/summary",
    "custom/message",
    "context/edit",
    "label",
    "session/info",
    "request/header",
    "run/issue",
    "subagent/descriptor",
    "team/task",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Append:
    """追加铺在表面上,不改已有事件。"""

    kind: Literal["append"] = "append"


@dataclass(frozen=True, slots=True, kw_only=True)
class Replace:
    """用新内容替换[start_seq, end_seq]这一段表面。"""

    start_seq: int
    end_seq: int
    kind: Literal["replace"] = "replace"


# 表面操作。append 是纯追加,replace 覆盖一段 seq。
type SurfaceOp = Append | Replace


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """磁盘上的一行事件。seq 由会话层在写锁内赋值,未落盘前可为 None。"""

    type: str
    # 单调递增序号,由会话层分配。
    seq: int | None
    # 写入时刻,ISO 8601。
    at: str
    # 事件载荷,只放条目自己的字段,不放信封字段。
    payload: dict[str, JsonValue]
    # 条目 id,短随机串即可,同文件内唯一。
    id: str
    # 上一条的 id。为 None 表示这条是根或另一个分支的起点。
    parent_id: str | None
    # 表面操作。非 surface 事件为 None。
    surface_op: SurfaceOp | None = None

    def to_dict(self) -> dict[str, JsonValue]:
        data: dict[str, JsonValue] = {
            "type": self.type,
            "seq": self.seq,
            "at": self.at,
            "id": self.id,
            "parent_id": self.parent_id,
            "payload": self.payload,
        }
        if self.surface_op is not None:
            data["surface_op"] = surface_op_to_dict(self.surface_op)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            type=_expect_str(data, "type", lineno),
            seq=_expect_int(data, "seq", lineno),
            at=_expect_str(data, "at", lineno),
            payload=_expect_object(data, "payload", lineno),
            id=_expect_str(data, "id", lineno),
            parent_id=_optional_str(data, "parent_id", lineno),
            surface_op=_optional_surface_op(data, "surface_op", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class EntryBase:
    """除了文件头,每条条目都有这三个字段。"""

    # 条目 id,短随机串即可,同文件内唯一。
    id: str
    # 上一条的 id。为 None 表示这条是根或另一个分支的起点。
    parent_id: str | None
    # 写入时刻,ISO 8601。
    at: str

    def to_dict(self) -> dict[str, JsonValue]:
        return {"id": self.id, "parent_id": self.parent_id, "at": self.at}

    def to_event(self, *, seq: int | None = None, surface_op: SurfaceOp | None = None) -> Event:
        """转成事件信封。载荷是条目字段去掉信封字段,不手写第二份字段表。"""
        return entry_to_event(self, seq=seq, surface_op=surface_op)


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionHeader:
    """文件第一行。只有元数据,不在树里,因此没有 parent_id。"""

    id: str
    # 创建时刻,ISO 8601。
    at: str
    cwd: str
    # 格式版本。字段形状一变就要加一。
    version: int = CURRENT_SESSION_VERSION
    kind: Literal["header"] = "header"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "kind": self.kind,
            "id": self.id,
            "at": self.at,
            "cwd": self.cwd,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            id=_expect_str(data, "id", lineno),
            at=_expect_str(data, "at", lineno),
            cwd=_expect_str(data, "cwd", lineno),
            version=_int_or(data, "version", CURRENT_SESSION_VERSION, lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageEntry(EntryBase):
    message: Message
    kind: Literal["message"] = "message"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["message"] = self.message.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            message=message_from_dict(_expect_object(data, "message", lineno), lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelChangeEntry(EntryBase):
    """中途换了模型。之后请求用新的,历史里旧消息仍记着当时用的模型。"""

    provider: str
    model_id: str
    thinking_level: str | None = None
    kind: Literal["model_change"] = "model_change"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["provider"] = self.provider
        data["model_id"] = self.model_id
        data["thinking_level"] = self.thinking_level
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            provider=_expect_str(data, "provider", lineno),
            model_id=_expect_str(data, "model_id", lineno),
            thinking_level=_optional_str(data, "thinking_level", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ThinkingLevelChangeEntry(EntryBase):
    thinking_level: str
    kind: Literal["thinking_level_change"] = "thinking_level_change"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["thinking_level"] = self.thinking_level
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            thinking_level=_expect_str(data, "thinking_level", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageEntry(EntryBase):
    usage_kind: str
    provider: str
    model: str
    usage: Usage
    note: str | None = None
    kind: Literal["usage"] = "usage"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["usage_kind"] = self.usage_kind
        data["provider"] = self.provider
        data["model"] = self.model
        data["usage"] = self.usage.to_dict()
        data["note"] = self.note
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            usage_kind=_expect_str(data, "usage_kind", lineno),
            provider=_expect_str(data, "provider", lineno),
            model=_expect_str(data, "model", lineno),
            usage=Usage.from_dict(_expect_object(data, "usage", lineno), lineno),
            note=_optional_str(data, "note", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class CompactionEntry(EntryBase):
    """压缩。旧区段被折叠成 summary。

    first_kept_entry_id 之后的内容原样保留,之前的只留在磁盘上,不再进请求。
    """

    summary: str
    first_kept_entry_id: str
    tokens_before: int
    usage: Usage | None = None
    from_hook: bool = False
    system_message: SystemMessage | None = None
    details: JsonValue = None
    # 折叠掉的历史条数与压缩后的估算 tokens; 供界面显示压缩结果.
    folded: int | None = None
    tokens_after: int | None = None
    kind: Literal["compaction"] = "compaction"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["summary"] = self.summary
        data["first_kept_entry_id"] = self.first_kept_entry_id
        data["tokens_before"] = self.tokens_before
        data["usage"] = self.usage.to_dict() if self.usage is not None else None
        data["from_hook"] = self.from_hook
        data["system_message"] = (
            self.system_message.to_dict() if self.system_message is not None else None
        )
        data["details"] = self.details
        data["folded"] = self.folded
        data["tokens_after"] = self.tokens_after
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            summary=_expect_str(data, "summary", lineno),
            first_kept_entry_id=_expect_str(data, "first_kept_entry_id", lineno),
            tokens_before=_expect_int(data, "tokens_before", lineno),
            usage=_optional_usage(data, "usage", lineno),
            from_hook=_bool_or(data, "from_hook", False, lineno),
            system_message=_optional_system_message(data, "system_message", lineno),
            details=data.get("details"),
            folded=_optional_int(data, "folded", lineno),
            tokens_after=_optional_int(data, "tokens_after", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class BranchSummaryEntry(EntryBase):
    """分支摘要。从 from_id 那条消息分出去的旧区段被折叠。"""

    from_id: str
    summary: str
    details: JsonValue = None
    usage: Usage | None = None
    from_hook: bool = False
    kind: Literal["branch_summary"] = "branch_summary"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["from_id"] = self.from_id
        data["summary"] = self.summary
        data["details"] = self.details
        data["usage"] = self.usage.to_dict() if self.usage is not None else None
        data["from_hook"] = self.from_hook
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            from_id=_expect_str(data, "from_id", lineno),
            summary=_expect_str(data, "summary", lineno),
            details=data.get("details"),
            usage=_optional_usage(data, "usage", lineno),
            from_hook=_bool_or(data, "from_hook", False, lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class CustomEntry(EntryBase):
    """扩展自定义条目。数据形状由 custom_kind 决定。"""

    custom_kind: str
    data: JsonValue
    kind: Literal["custom"] = "custom"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["custom_kind"] = self.custom_kind
        data["data"] = self.data
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            custom_kind=_expect_str(data, "custom_kind", lineno),
            data=data.get("data"),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class CustomMessageEntry(EntryBase):
    """扩展自定义消息。display 决定是否进入界面。"""

    custom_kind: str
    content: str
    details: JsonValue = None
    display: bool = False
    kind: Literal["custom_message"] = "custom_message"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["custom_kind"] = self.custom_kind
        data["content"] = self.content
        data["details"] = self.details
        data["display"] = self.display
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            custom_kind=_expect_str(data, "custom_kind", lineno),
            content=_expect_str(data, "content", lineno),
            details=data.get("details"),
            display=_bool_or(data, "display", False, lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ContextEditEntry(EntryBase):
    """替换或删除目标条目的内容贡献。

    replacement 为 None 表示删除;否则按字段替换。
    """

    target_id: str
    replacement: dict[str, JsonValue] | None = None
    kind: Literal["context_edit"] = "context_edit"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["target_id"] = self.target_id
        data["replacement"] = self.replacement
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            target_id=_expect_str(data, "target_id", lineno),
            replacement=_optional_object(data, "replacement", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class LabelEntry(EntryBase):
    """给树上一个条目起名。label 为 None 表示清掉。"""

    target_id: str
    label: str | None = None
    kind: Literal["label"] = "label"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["target_id"] = self.target_id
        data["label"] = self.label
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            target_id=_expect_str(data, "target_id", lineno),
            label=_optional_str(data, "label", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionInfoEntry(EntryBase):
    """会话元数据。name 为 None 表示清掉。"""

    name: str | None = None
    kind: Literal["session_info"] = "session_info"

    def to_dict(self) -> dict[str, JsonValue]:
        data = EntryBase.to_dict(self)
        data["kind"] = self.kind
        data["name"] = self.name
        return data

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        ident, parent_id, at = _base_fields(data, lineno)
        return cls(
            id=ident,
            parent_id=parent_id,
            at=at,
            name=_optional_str(data, "name", lineno),
        )


type SessionEntry = (
    MessageEntry
    | ModelChangeEntry
    | ThinkingLevelChangeEntry
    | UsageEntry
    | CompactionEntry
    | BranchSummaryEntry
    | CustomEntry
    | CustomMessageEntry
    | ContextEditEntry
    | LabelEntry
    | SessionInfoEntry
)


def entry_to_dict(entry: SessionEntry) -> dict[str, JsonValue]:
    """把一个会话条目转成可 JSON 序列化的字典。"""
    return entry.to_dict()


def entry_from_dict(data: dict[str, JsonValue], lineno: int = 0) -> SessionEntry:
    """从字典解出一个会话条目。解码错误带行号。"""
    match data.get("kind"):
        case "message":
            return MessageEntry.from_dict(data, lineno)
        case "model_change":
            return ModelChangeEntry.from_dict(data, lineno)
        case "thinking_level_change":
            return ThinkingLevelChangeEntry.from_dict(data, lineno)
        case "usage":
            return UsageEntry.from_dict(data, lineno)
        case "compaction":
            return CompactionEntry.from_dict(data, lineno)
        case "branch_summary":
            return BranchSummaryEntry.from_dict(data, lineno)
        case "custom":
            return CustomEntry.from_dict(data, lineno)
        case "custom_message":
            return CustomMessageEntry.from_dict(data, lineno)
        case "context_edit":
            return ContextEditEntry.from_dict(data, lineno)
        case "label":
            return LabelEntry.from_dict(data, lineno)
        case "session_info":
            return SessionInfoEntry.from_dict(data, lineno)
        case other:
            raise _decode_error(lineno, f"未知条目种类: {other!r}")


def entry_to_event(
    entry: EntryBase, *, seq: int | None = None, surface_op: SurfaceOp | None = None
) -> Event:
    return Event(
        type=_entry_event_type(entry),
        seq=seq,
        at=entry.at,
        payload=_entry_payload(entry),
        id=entry.id,
        parent_id=entry.parent_id,
        surface_op=surface_op,
    )


def event_to_entry(event: Event, lineno: int = 0) -> SessionEntry | None:
    """从事件解出条目。未知 type 返回 None,事件本身仍由调用方保留。"""
    kind = _event_kind(event)
    if kind is None:
        return None
    data = dict(event.payload)
    # 信封字段优先于载荷,防止载荷里同名键改写树结构。
    data["id"] = event.id
    data["parent_id"] = event.parent_id
    data["at"] = event.at
    data["kind"] = kind
    return entry_from_dict(data, lineno)


def surface_op_to_dict(op: SurfaceOp) -> dict[str, JsonValue]:
    """把表面操作转成可 JSON 序列化的字典。"""
    match op:
        case Append():
            return {"kind": op.kind}
        case Replace():
            return {"kind": op.kind, "start_seq": op.start_seq, "end_seq": op.end_seq}


def _entry_event_type(entry: EntryBase) -> str:
    """条目种类到事件 type 的映射。消息按角色拆成四种。"""
    match entry:
        case MessageEntry():
            match entry.message:
                case SystemMessage():
                    return "system/message"
                case UserMessage():
                    return "user/message"
                case AssistantMessage():
                    return "assistant/message"
                case ToolResultMessage():
                    return "tool/result"
                case _:
                    raise ValueError(f"未知消息类型: {type(entry.message).__name__}")
        case ModelChangeEntry():
            return "model/selection"
        case ThinkingLevelChangeEntry():
            return "model/thinking"
        case UsageEntry():
            return "usage/record"
        case CompactionEntry():
            return "compaction/summary"
        case BranchSummaryEntry():
            return "branch/summary"
        case CustomEntry() | CustomMessageEntry():
            return "custom/message"
        case ContextEditEntry():
            return "context/edit"
        case LabelEntry():
            return "label"
        case SessionInfoEntry():
            return "session/info"
        case _:
            raise ValueError(f"未知条目类型: {type(entry).__name__}")


def _entry_payload(entry: EntryBase) -> dict[str, JsonValue]:
    """条目字段去掉信封字段就是载荷。已有 to_dict 是唯一字段表。"""
    payload = entry.to_dict()
    for key in ("id", "parent_id", "at", "kind"):
        payload.pop(key, None)
    return payload


def _event_kind(event: Event) -> str | None:
    """事件 type 回到条目 kind。None 表示这条事件不进条目树。"""
    match event.type:
        case "user/message" | "assistant/message" | "tool/result" | "system/message":
            return "message"
        case "model/selection":
            return "model_change"
        case "model/thinking":
            return "thinking_level_change"
        case "usage/record":
            return "usage"
        case "compaction/summary":
            return "compaction"
        case "branch/summary":
            return "branch_summary"
        case "custom/message":
            # custom 与 custom_message 共用一个 type,靠载荷里有没有 content 区分。
            return "custom_message" if "content" in event.payload else "custom"
        case "context/edit":
            return "context_edit"
        case "label":
            return "label"
        case "session/info":
            return "session_info"
        case _:
            return None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionFile:
    """一个会话文件的完整形状:一行文件头,若干行条目。"""

    header: SessionHeader
    entries: list[SessionEntry]

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "header": self.header.to_dict(),
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        entries_value = data.get("entries")
        if not isinstance(entries_value, list):
            raise _decode_error(lineno, "字段 entries 应为列表")
        entries: list[SessionEntry] = []
        for raw in cast(list[JsonValue], entries_value):
            entries.append(entry_from_dict(_as_object(raw, lineno), lineno))
        return cls(
            header=SessionHeader.from_dict(_expect_object(data, "header", lineno), lineno),
            entries=entries,
        )


# 解码辅助只在校验边界做检查.


def _decode_error(lineno: int, reason: str) -> ValueError:
    if lineno:
        return ValueError(f"第 {lineno} 行: {reason}")
    return ValueError(reason)


def _base_fields(data: dict[str, JsonValue], lineno: int) -> tuple[str, str | None, str]:
    return (
        _expect_str(data, "id", lineno),
        _optional_str(data, "parent_id", lineno),
        _expect_str(data, "at", lineno),
    )


def _expect_str(data: dict[str, JsonValue], key: str, lineno: int) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _decode_error(lineno, f"字段 {key} 应为字符串")
    return value


def _optional_str(data: dict[str, JsonValue], key: str, lineno: int) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _decode_error(lineno, f"字段 {key} 应为字符串或 null")
    return value


def _expect_int(data: dict[str, JsonValue], key: str, lineno: int) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _decode_error(lineno, f"字段 {key} 应为整数")
    return value


def _int_or(data: dict[str, JsonValue], key: str, default: int, lineno: int) -> int:
    value = data.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _decode_error(lineno, f"字段 {key} 应为整数")
    return value


def _optional_int(data: dict[str, JsonValue], key: str, lineno: int) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _decode_error(lineno, f"字段 {key} 应为整数或 null")
    return value


def _bool_or(data: dict[str, JsonValue], key: str, default: bool, lineno: int) -> bool:
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise _decode_error(lineno, f"字段 {key} 应为布尔值")
    return value


def _expect_object(data: dict[str, JsonValue], key: str, lineno: int) -> dict[str, JsonValue]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象")
    return cast(dict[str, JsonValue], value)


def _optional_object(
    data: dict[str, JsonValue], key: str, lineno: int
) -> dict[str, JsonValue] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象或 null")
    return cast(dict[str, JsonValue], value)


def _as_object(value: JsonValue, lineno: int) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise _decode_error(lineno, "条目应为对象")
    return cast(dict[str, JsonValue], value)


def _optional_usage(data: dict[str, JsonValue], key: str, lineno: int) -> Usage | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象或 null")
    return Usage.from_dict(cast(dict[str, JsonValue], value), lineno)


def _optional_system_message(
    data: dict[str, JsonValue], key: str, lineno: int
) -> SystemMessage | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象或 null")
    return SystemMessage.from_dict(cast(dict[str, JsonValue], value), lineno)


def _optional_surface_op(data: dict[str, JsonValue], key: str, lineno: int) -> SurfaceOp | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象或 null")
    surface = cast(dict[str, JsonValue], value)
    match surface.get("kind"):
        case "append":
            return Append()
        case "replace":
            return Replace(
                start_seq=_expect_int(surface, "start_seq", lineno),
                end_seq=_expect_int(surface, "end_seq", lineno),
            )
        case other:
            raise _decode_error(lineno, f"未知表面操作: {other!r}")


__all__ = (
    "CURRENT_SESSION_VERSION",
    "ENTRY_KINDS",
    "EVENT_TYPES",
    "Append",
    "BranchSummaryEntry",
    "CompactionEntry",
    "ContextEditEntry",
    "CustomEntry",
    "CustomMessageEntry",
    "EntryBase",
    "Event",
    "LabelEntry",
    "MessageEntry",
    "ModelChangeEntry",
    "Replace",
    "SessionEntry",
    "SessionFile",
    "SessionHeader",
    "SessionInfoEntry",
    "SurfaceOp",
    "ThinkingLevelChangeEntry",
    "UsageEntry",
    "entry_from_dict",
    "entry_to_dict",
    "entry_to_event",
    "event_to_entry",
    "surface_op_to_dict",
)
