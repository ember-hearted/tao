"""线协议: 把循环事件翻成前端协议的事件, 并按名字登记翻译器与帧格式.

本模块只放具体协议. learn/v1 把十种循环事件映射成固定的线事件名; 未来的 AG-UI
适配只需在这里新增一个 WireFormat 并登记, 循环与 HTTP 层不改.

id 由 ai.sse 的 EventBuffer 在发布时分配, 翻译器不决定顺序.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ai.event import (
    AgentEnd,
    AgentEvent,
    AgentStart,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    ToolExecutionUpdate,
    TurnEnd,
    TurnStart,
)
from ai.message import JsonValue, Message, TextContent, ToolResultMessage
from ai.sse import EventTranslator, SseFormatter, SseJsonFormatter, WireEvent
from ai.tool import ToolResult

# 默认线协议名. 服务端不传 ?format= 时用它.
DEFAULT_FORMAT = "learn/v1"


@dataclass(frozen=True, slots=True, kw_only=True)
class WireFormat:
    """一个协议名对应的一套翻译器与帧格式."""

    name: str
    translator: EventTranslator
    formatter: SseFormatter


def _result_text(result: ToolResult) -> str:
    """工具结果的纯文本部分. 图片与非文本块不进状态行."""
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def _message_start(message: Message) -> WireEvent:
    """消息开始的负载: 所有消息带 role, 工具结果多带调用 id 与工具名."""
    data: dict[str, JsonValue] = {"role": message.role}
    if isinstance(message, ToolResultMessage):
        data["tool_call_id"] = message.tool_call_id
        data["tool_name"] = message.tool_name
    return WireEvent(type="message_start", data=data)


class LearnTranslator:
    """learn/v1 的翻译器. 事件名固定为十种循环事件的语义名.

    message_update 同时带 delta 与 thinking 两个键, 每次只有一个是非空文本,
    前端因此不用猜这次增量属于哪一类. 工具事件用 tool_start/tool_update/
    tool_end, 一轮收尾用 turn_end.
    """

    format_name = DEFAULT_FORMAT

    def translate(self, event: AgentEvent) -> WireEvent:
        match event:
            case AgentStart():
                return WireEvent(type="agent_start", data={})
            case TurnStart():
                return WireEvent(type="turn_start", data={"turn": event.turn})
            case MessageStart():
                return _message_start(event.message)
            case MessageUpdate():
                return WireEvent(
                    type="message_update",
                    data={"delta": event.delta, "thinking": event.thinking_delta or ""},
                )
            case MessageEnd():
                return WireEvent(
                    type="message_end",
                    data={"role": event.message.role, "message": event.message.to_dict()},
                )
            case ToolExecutionStart():
                return WireEvent(
                    type="tool_start",
                    data={
                        "id": event.tool_call_id,
                        "name": event.tool_name,
                        "args": event.args,
                    },
                )
            case ToolExecutionUpdate():
                return WireEvent(
                    type="tool_update",
                    data={
                        "id": event.tool_call_id,
                        "name": event.tool_name,
                        "text": _result_text(event.partial_result),
                    },
                )
            case ToolExecutionEnd():
                return WireEvent(
                    type="tool_end",
                    data={
                        "id": event.tool_call_id,
                        "name": event.tool_name,
                        "status": "error" if event.result.is_error else "ok",
                        "text": _result_text(event.result),
                    },
                )
            case TurnEnd():
                return WireEvent(
                    type="turn_end",
                    data={
                        "turn": event.turn,
                        "stop_reason": event.message.stop_reason,
                        "error": event.message.error_message,
                    },
                )
            case AgentEnd():
                return WireEvent(type="agent_end", data={"message_count": len(event.messages)})


def _learn_format() -> WireFormat:
    return WireFormat(
        name=DEFAULT_FORMAT, translator=LearnTranslator(), formatter=SseJsonFormatter()
    )


_FORMATS: dict[str, Callable[[], WireFormat]] = {DEFAULT_FORMAT: _learn_format}


def register_format(name: str, factory: Callable[[], WireFormat]) -> None:
    """按名字登记一套线协议. 同名覆盖先登记的; 供未来的 AG-UI 适配接进来."""
    _FORMATS[name] = factory


def format_names() -> tuple[str, ...]:
    """已登记的协议名, 按字典序. 给服务端校验 ?format= 用."""
    return tuple(sorted(_FORMATS))


def create_format(name: str) -> WireFormat:
    """按名字造一套线协议. 未知名字报错并列出可选值."""
    factory = _FORMATS.get(name)
    if factory is None:
        available = ", ".join(format_names())
        raise ValueError(f"未知的 SSE 格式: {name}; 可选 {available}")
    return factory()


__all__ = (
    "DEFAULT_FORMAT",
    "LearnTranslator",
    "WireFormat",
    "create_format",
    "format_names",
    "register_format",
)
