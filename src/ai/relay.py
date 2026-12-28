"""循环事件只编码一次. 连接协议消费相同的帧和重放游标."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from ai.event import (
    AgentEnd,
    AgentEvent,
    AgentStart,
    MessageEnd,
    MessageReset,
    MessageStart,
    MessageUpdate,
    RunIssue,
    ToolArgsProgress,
    ToolExecutionEnd,
    ToolExecutionStart,
    ToolExecutionUpdate,
    TurnEnd,
    TurnStart,
)
from ai.message import JsonValue, Message, TextContent, ToolResultMessage
from ai.sse import WireEvent
from ai.tool import ToolResult


def _result_text(result: ToolResult) -> str:
    """工具结果的纯文本部分. 图片与非文本块不进状态行."""
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def tool_metrics(result: ToolResult | ToolResultMessage) -> dict[str, JsonValue]:
    """实时流与历史共用执行信息, 不透传工具私有 details."""
    fields: dict[str, JsonValue] = {}
    if result.duration_ms is not None:
        fields["duration_ms"] = result.duration_ms
    if isinstance(result.details, dict) and result.details.get("code") == "TOOL_ABORTED":
        fields["stopped"] = True
    return fields


def _message_start(message: Message) -> WireEvent:
    """消息开始的负载: 所有消息带 role, 工具结果多带调用 id 与工具名."""
    data: dict[str, JsonValue] = {"role": message.role}
    if isinstance(message, ToolResultMessage):
        data["tool_call_id"] = message.tool_call_id
        data["tool_name"] = message.tool_name
    return WireEvent(type="message_start", data=data)


class TaoTranslator:
    """tao/v1 的翻译器. 工具参数生成进度独立于执行事件.

    message_update 同时带 delta 与 thinking 两个键, 每次只有一个是非空文本,
    前端因此不用猜这次增量属于哪一类. 工具事件用 tool_start/tool_update/
    tool_end, 一轮收尾用 turn_end.
    """

    format_name = "tao/v1"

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
            case MessageReset():
                return WireEvent(type="message_reset", data={})
            case RunIssue():
                return WireEvent(type=event.type, data=event.to_dict())
            case ToolArgsProgress():
                return WireEvent(
                    type=event.type,
                    data={"index": event.index, "name": event.name, "bytes": event.bytes},
                )
            case MessageEnd():
                return WireEvent(
                    type="message_end",
                    data={
                        "role": event.message.role,
                        "message": event.message.to_dict(),
                        **({"entry_id": event.entry_id} if event.entry_id else {}),
                    },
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
                        **tool_metrics(event.result),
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


class RelayEncoder(TaoTranslator):
    def __init__(self) -> None:
        self._thread = uuid4().hex
        self._run = ""
        self._message = ""

    def encode(self, event: AgentEvent, thread: str | None) -> WireEvent:
        if isinstance(event, AgentStart):
            self._run = uuid4().hex
            self._message = ""
        if isinstance(event, MessageStart):
            self._message = uuid4().hex
        return replace(
            self.translate(event),
            thread_id=thread or self._thread,
            run_id=self._run,
            message_id=self._message,
        )
