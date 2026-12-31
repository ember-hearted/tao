"""消息类型。模型看到的东西只有这四种。

判别字段是 role。Python 没有编译期的穷尽检查,所以这里把角色的规范集合
写成 MESSAGE_ROLES,由测试断言“每种角色都有处理分支”。往联合里加第五种消息
却忘了加分支时,那个断言会失败。

序列化: 每个内容块与消息都有 to_dict/from_dict。解码错误带行号,便于会话回放时
定位坏行。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self, cast

if TYPE_CHECKING:
    from .tool import ToolDeclaration

# 能 JSON 序列化的值。工具详情和事件负载都用它。
type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]

# 一次请求为什么结束。deferred 表示留给后续轮次继续。
type StopReason = Literal["pending", "stop", "length", "toolUse", "error", "aborted", "deferred"]

# 消息角色的规范集合。测试拿它和分派表对账。
MESSAGE_ROLES: tuple[str, ...] = ("system", "user", "assistant", "toolResult")


@dataclass(frozen=True, slots=True, kw_only=True)
class TextContent:
    text: str
    type: Literal["text"] = "text"

    def to_dict(self) -> dict[str, JsonValue]:
        return {"type": self.type, "text": self.text}

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(text=_expect_str(data, "text", lineno))


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageContent:
    """图片内容块。base64 数据加 MIME 类型。"""

    data: str
    mime_type: str
    type: Literal["image"] = "image"

    def to_dict(self) -> dict[str, JsonValue]:
        return {"type": self.type, "data": self.data, "mime_type": self.mime_type}

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            data=_expect_str(data, "data", lineno),
            mime_type=_expect_str(data, "mime_type", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ThinkingContent:
    """思考内容块。thinking 是给模型看的,thinking_signature 是供应商回放凭据。"""

    thinking: str
    thinking_signature: str | None = None
    redacted: bool = False
    type: Literal["thinking"] = "thinking"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "type": self.type,
            "thinking": self.thinking,
            "thinking_signature": self.thinking_signature,
            "redacted": self.redacted,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            thinking=_expect_str(data, "thinking", lineno),
            thinking_signature=_optional_str(data, "thinking_signature", lineno),
            redacted=_bool_or(data, "redacted", False, lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    """助手要求调用一次工具。作为助手内容块存在。"""

    id: str
    name: str
    arguments: JsonObject
    arguments_error: str | None = None
    type: Literal["toolCall"] = "toolCall"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "type": self.type,
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments,
            "arguments_error": self.arguments_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            id=_expect_str(data, "id", lineno),
            name=_expect_str(data, "name", lineno),
            arguments=_expect_object(data, "arguments", lineno),
            arguments_error=_optional_str(data, "arguments_error", lineno),
        )


# 助手内容: 文本、思考、工具调用可以混排。
type AssistantContent = TextContent | ThinkingContent | ToolCall
# 工具结果内容: 文本与图片可以混排。
type ToolResultContent = TextContent | ImageContent


@dataclass(frozen=True, slots=True, kw_only=True)
class Usage:
    """一次请求花了多少。字段缺失表示上游没报。"""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total_tokens: int = 0
    cost_total: float | None = None
    reasoning: int | None = None

    @property
    def context_tokens(self) -> int:
        """本次请求的输入用量含缓存, 上游只报总量时扣掉输出。"""
        return self.input + self.cache_read + self.cache_write or max(
            0, self.total_tokens - self.output
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "input": self.input,
            "output": self.output,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "total_tokens": self.total_tokens,
            "cost_total": self.cost_total,
            "reasoning": self.reasoning,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            input=_int_or(data, "input", 0, lineno),
            output=_int_or(data, "output", 0, lineno),
            cache_read=_int_or(data, "cache_read", 0, lineno),
            cache_write=_int_or(data, "cache_write", 0, lineno),
            total_tokens=_int_or(data, "total_tokens", 0, lineno),
            cost_total=_optional_float(data, "cost_total", lineno),
            reasoning=_optional_int(data, "reasoning", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class UserMessage:
    """用户消息。文本与图片可以混排。"""

    content: str | list[TextContent | ImageContent]
    timestamp: int
    role: Literal["user"] = "user"
    source_text: str | None = None
    queue_id: str | None = None
    settings_notice: bool = False
    lead_mail: JsonValue = None

    @property
    def original_text(self) -> str:
        """优先取展开前的用户原文, 纯图片消息没有文字。"""
        if self.source_text is not None:
            return self.source_text
        if isinstance(self.content, str):
            return self.content
        return "\n".join(block.text for block in self.content if isinstance(block, TextContent))

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "role": self.role,
            **({"source_text": self.source_text} if self.source_text is not None else {}),
            **({"lead_mail": self.lead_mail} if self.lead_mail else {}),
            **({"settings_notice": True} if self.settings_notice else {}),
            **({"queue_id": self.queue_id} if self.queue_id else {}),
            "content": self.content
            if isinstance(self.content, str)
            else [block.to_dict() for block in self.content],
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            source_text=_optional_str(data, "source_text", lineno),
            queue_id=_optional_str(data, "queue_id", lineno),
            lead_mail=data.get("lead_mail"),
            settings_notice=_bool_or(data, "settings_notice", False, lineno),
            content=_user_content_from_dict(data.get("content"), lineno),
            timestamp=_expect_int(data, "timestamp", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RunIssue:
    """一次请求的可展示故障。attempt 是计划或已执行的重试次数, 不含首发。"""

    phase: Literal["retrying", "failed"]
    code: str
    message: str
    attempt: int = 0
    max_retries: int = 0
    delay_ms: int = 0
    status: int | None = None
    type: Literal["run_issue"] = "run_issue"

    @property
    def description(self) -> str:
        reason = self.message.rstrip("。")
        if self.status is not None:
            reason += f" (HTTP {self.status})"
        if self.phase == "retrying":
            wait = f"等待 {self.delay_ms / 1000:g} 秒" if self.delay_ms else "立即重试"
            return f"{reason}。重试 {self.attempt}/{self.max_retries} · {wait}"
        count = f"已重试 {self.attempt} 次。" if self.attempt else ""
        if self.code in {"AUTH", "CONFIG", "REQUEST"}:
            hint = "请检查模型设置后重试。"
        elif self.code in {
            "SERVER",
            "TIMEOUT",
            "TRANSPORT",
            "RATE_LIMIT",
            "EMPTY_RESPONSE",
            "PROTOCOL",
        }:
            hint = "可稍后发送“继续”或切换模型。"
        else:
            hint = ""
        return f"{reason}。{count}{hint}"

    def to_dict(self) -> JsonObject:
        return {
            "phase": self.phase,
            "code": self.code,
            "message": self.message,
            "description": self.description,
            "attempt": self.attempt,
            "max_retries": self.max_retries,
            "delay_ms": self.delay_ms,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: JsonObject, lineno: int = 0) -> Self:
        phase = _expect_str(data, "phase", lineno)
        if phase not in ("retrying", "failed"):
            raise _decode_error(lineno, "未知的错误阶段")
        return cls(
            phase=phase,
            code=_expect_str(data, "code", lineno),
            message=_expect_str(data, "message", lineno),
            attempt=_expect_int(data, "attempt", lineno),
            max_retries=_expect_int(data, "max_retries", lineno),
            delay_ms=_expect_int(data, "delay_ms", lineno),
            status=_optional_int(data, "status", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class AssistantMessage:
    """助手消息。内容块可带思考与工具调用。"""

    content: list[AssistantContent]
    provider: str
    model: str
    usage: Usage
    stop_reason: StopReason
    timestamp: int
    error_message: str | None = None
    issue: RunIssue | None = None
    duration_ms: int | None = None
    first_token_ms: int | None = None
    role: Literal["assistant"] = "assistant"
    alignment: bool = False

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "role": self.role,
            "content": [block.to_dict() for block in self.content],
            "provider": self.provider,
            "model": self.model,
            **({"alignment": True} if self.alignment else {}),
            "usage": self.usage.to_dict(),
            "stop_reason": self.stop_reason,
            "timestamp": self.timestamp,
            "error_message": self.error_message,
            **({"issue": self.issue.to_dict()} if self.issue is not None else {}),
            **({"duration_ms": self.duration_ms} if self.duration_ms is not None else {}),
            **({"first_token_ms": self.first_token_ms} if self.first_token_ms is not None else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            alignment=_bool_or(data, "alignment", False, lineno),
            content=_assistant_content_from_dict(data.get("content"), lineno),
            provider=_expect_str(data, "provider", lineno),
            model=_expect_str(data, "model", lineno),
            usage=Usage.from_dict(_expect_object(data, "usage", lineno), lineno),
            stop_reason=_stop_reason_from_dict(data, lineno),
            timestamp=_expect_int(data, "timestamp", lineno),
            error_message=_optional_str(data, "error_message", lineno),
            issue=RunIssue.from_dict(_expect_object(data, "issue", lineno), lineno)
            if data.get("issue") is not None
            else None,
            duration_ms=_optional_int(data, "duration_ms", lineno),
            first_token_ms=_optional_int(data, "first_token_ms", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolResultMessage:
    """工具结果消息。文本与图片可以混排,靠 tool_call_id 配回调用。"""

    tool_call_id: str
    tool_name: str
    content: list[ToolResultContent]
    is_error: bool
    timestamp: int
    details: JsonValue | None = None
    duration_ms: int | None = None
    usage: Usage | None = None
    role: Literal["toolResult"] = "toolResult"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "role": self.role,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "content": [block.to_dict() for block in self.content],
            "is_error": self.is_error,
            "timestamp": self.timestamp,
            "details": self.details,
            "duration_ms": self.duration_ms,
            "usage": self.usage.to_dict() if self.usage is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            tool_call_id=_expect_str(data, "tool_call_id", lineno),
            tool_name=_expect_str(data, "tool_name", lineno),
            content=_tool_result_content_from_dict(data.get("content"), lineno),
            is_error=_bool_or(data, "is_error", False, lineno),
            timestamp=_expect_int(data, "timestamp", lineno),
            details=data.get("details"),
            duration_ms=_optional_int(data, "duration_ms", lineno),
            usage=_optional_usage(data, "usage", lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SystemMessage:
    """系统消息。带段补丁、工具增删与整份替换标记。

    sections: None 表示删除该段。tools_added/tools_removed 表示工具集变化。
    complete: True 表示本条正文是整份提示, 回放时先清空此前正文与段。
    旧会话行没有 complete 字段, 解码按 False 处理。
    """

    content: str | list[TextContent]
    timestamp: int
    sections: dict[str, str | None] | None = None
    tools_added: list[ToolDeclaration] | None = None
    tools_removed: list[str] | None = None
    complete: bool = False
    role: Literal["system"] = "system"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "role": self.role,
            "content": self.content
            if isinstance(self.content, str)
            else [block.to_dict() for block in self.content],
            "timestamp": self.timestamp,
            "sections": cast(JsonValue, self.sections),
            "tools_added": None
            if self.tools_added is None
            else [declaration.to_dict() for declaration in self.tools_added],
            "tools_removed": cast(JsonValue, self.tools_removed),
            "complete": self.complete,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            content=_system_content_from_dict(data.get("content"), lineno),
            timestamp=_expect_int(data, "timestamp", lineno),
            sections=_optional_sections(data, "sections", lineno),
            tools_added=_optional_tool_declarations(data, "tools_added", lineno),
            tools_removed=_optional_str_list(data, "tools_removed", lineno),
            complete=_bool_or(data, "complete", False, lineno),
        )


# 一层的联合。加新角色时同时更新 MESSAGE_ROLES, 测试会强迫补上分派分支。
type Message = SystemMessage | UserMessage | AssistantMessage | ToolResultMessage
type AgentMessage = Message


def message_to_dict(message: Message) -> dict[str, JsonValue]:
    """把一条消息转成可 JSON 序列化的字典。"""
    return message.to_dict()


def message_from_dict(data: dict[str, JsonValue], lineno: int = 0) -> Message:
    """从字典解出一条消息。解码错误带行号。"""
    role = data.get("role")
    match role:
        case "system":
            return SystemMessage.from_dict(data, lineno)
        case "user":
            return UserMessage.from_dict(data, lineno)
        case "assistant":
            return AssistantMessage.from_dict(data, lineno)
        case "toolResult":
            return ToolResultMessage.from_dict(data, lineno)
        case _:
            raise _decode_error(lineno, f"未知消息角色: {role!r}")


# 解码辅助只在校验边界做检查.

_STOP_REASONS: tuple[str, ...] = (
    "pending",
    "stop",
    "length",
    "toolUse",
    "error",
    "aborted",
    "deferred",
)


def _decode_error(lineno: int, reason: str) -> ValueError:
    if lineno:
        return ValueError(f"第 {lineno} 行: {reason}")
    return ValueError(reason)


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


def _optional_float(data: dict[str, JsonValue], key: str, lineno: int) -> float | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _decode_error(lineno, f"字段 {key} 应为数字或 null")
    return float(value)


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


def _stop_reason_from_dict(data: dict[str, JsonValue], lineno: int) -> StopReason:
    value = _expect_str(data, "stop_reason", lineno)
    if value not in _STOP_REASONS:
        raise _decode_error(lineno, f"stop_reason 值非法: {value!r}")
    return cast(StopReason, value)


def _as_object(value: JsonValue, lineno: int) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise _decode_error(lineno, "内容块应为对象")
    return cast(dict[str, JsonValue], value)


def _user_content_from_dict(
    value: JsonValue, lineno: int
) -> str | list[TextContent | ImageContent]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        raise _decode_error(lineno, "用户内容应为字符串或内容块列表")
    blocks: list[TextContent | ImageContent] = []
    for raw in cast(list[JsonValue], value):
        blocks.append(_text_or_image_block_from_dict(raw, lineno))
    return blocks


def _text_or_image_block_from_dict(value: JsonValue, lineno: int) -> TextContent | ImageContent:
    block = _as_object(value, lineno)
    match block.get("type"):
        case "text":
            return TextContent.from_dict(block, lineno)
        case "image":
            return ImageContent.from_dict(block, lineno)
        case other:
            raise _decode_error(lineno, f"未知内容块类型: {other!r}")


def _assistant_content_from_dict(value: JsonValue, lineno: int) -> list[AssistantContent]:
    if not isinstance(value, list):
        raise _decode_error(lineno, "助手内容应为内容块列表")
    blocks: list[AssistantContent] = []
    for raw in cast(list[JsonValue], value):
        block = _as_object(raw, lineno)
        match block.get("type"):
            case "text":
                blocks.append(TextContent.from_dict(block, lineno))
            case "thinking":
                blocks.append(ThinkingContent.from_dict(block, lineno))
            case "toolCall":
                blocks.append(ToolCall.from_dict(block, lineno))
            case other:
                raise _decode_error(lineno, f"未知助手内容块类型: {other!r}")
    return blocks


def _tool_result_content_from_dict(value: JsonValue, lineno: int) -> list[ToolResultContent]:
    if not isinstance(value, list):
        raise _decode_error(lineno, "工具结果内容应为内容块列表")
    blocks: list[ToolResultContent] = []
    for raw in cast(list[JsonValue], value):
        blocks.append(_text_or_image_block_from_dict(raw, lineno))
    return blocks


def _system_content_from_dict(value: JsonValue, lineno: int) -> str | list[TextContent]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        raise _decode_error(lineno, "系统内容应为字符串或文本块列表")
    blocks: list[TextContent] = []
    for raw in cast(list[JsonValue], value):
        block = _as_object(raw, lineno)
        if block.get("type") != "text":
            raise _decode_error(lineno, "系统内容只支持文本块")
        blocks.append(TextContent.from_dict(block, lineno))
    return blocks


def _optional_sections(
    data: dict[str, JsonValue], key: str, lineno: int
) -> dict[str, str | None] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象或 null")
    sections: dict[str, str | None] = {}
    for name, text in cast(dict[str, JsonValue], value).items():
        if text is not None and not isinstance(text, str):
            raise _decode_error(lineno, f"字段 {key}[{name}] 应为字符串或 null")
        sections[name] = text
    return sections


def _optional_usage(data: dict[str, JsonValue], key: str, lineno: int) -> Usage | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象或 null")
    return Usage.from_dict(cast(dict[str, JsonValue], value), lineno)


def _optional_tool_declarations(
    data: dict[str, JsonValue], key: str, lineno: int
) -> list[ToolDeclaration] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise _decode_error(lineno, f"字段 {key} 应为列表或 null")
    from .tool import ToolDeclaration

    declarations: list[ToolDeclaration] = []
    for raw in cast(list[JsonValue], value):
        declarations.append(ToolDeclaration.from_dict(_as_object(raw, lineno), lineno))
    return declarations


def _optional_str_list(data: dict[str, JsonValue], key: str, lineno: int) -> list[str] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise _decode_error(lineno, f"字段 {key} 应为列表或 null")
    result: list[str] = []
    for item in cast(list[JsonValue], value):
        if not isinstance(item, str):
            raise _decode_error(lineno, f"字段 {key} 的元素应为字符串")
        result.append(item)
    return result
