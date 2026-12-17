"""线协议: 把循环事件翻成前端协议的事件, 并按名字登记翻译器与帧格式.

每条连接独立把同一组中继事件编码为 tao/v1 或 AG-UI.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from ai.message import JsonValue
from ai.relay import TaoTranslator as TaoTranslator
from ai.sse import EventTranslator, SseFormatter, SseJsonFormatter, WireEvent

# 默认线协议名. 服务端不传 ?format= 时用它.
DEFAULT_FORMAT = "ag-ui"


@dataclass(frozen=True, slots=True, kw_only=True)
class WireFormat:
    """一个协议名对应的一套翻译器与帧格式."""

    name: str
    translator: EventTranslator
    formatter: SseFormatter
    encode_event: Callable[[WireEvent], bytes] | None = None

    def frame(self, event: WireEvent) -> bytes:
        assert event.id is not None
        if self.encode_event is not None:
            return self.encode_event(event)
        return self.formatter.frame(event.id, event.type, event.data)


class AgUiFormatter:
    format_name = "ag-ui"

    def frames(self, event: WireEvent) -> bytes:
        assert event.id is not None
        items = self._events(event)
        result = bytearray()
        for i, data in enumerate(items):
            # 一个源事件拆成多帧时, 最后一帧才提交断点.
            if i == len(items) - 1:
                result.extend(f"id: {event.id}\n".encode())
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            result.extend(f"event: {data['type']}\ndata: {payload}\n\n".encode())
        return bytes(result)

    def _events(self, event: WireEvent) -> list[dict[str, JsonValue]]:
        d = event.data
        mid = event.message_id
        call = d.get("id")
        match event.type:
            case "agent_start" | "agent_end":
                kind = "RUN_STARTED" if event.type == "agent_start" else "RUN_FINISHED"
                return [{"type": kind, "threadId": event.thread_id, "runId": event.run_id}]
            case "run_error":
                return [{"type": "RUN_ERROR", "message": d.get("message")}]
            case "turn_start" | "turn_end":
                kind = "STEP_STARTED" if event.type == "turn_start" else "STEP_FINISHED"
                return [{"type": kind, "stepName": f"turn-{d['turn']}"}]
            case "message_start" if d.get("role") == "assistant":
                return [{"type": "TEXT_MESSAGE_START", "messageId": mid, "role": "assistant"}]
            case "message_update" if d.get("delta"):
                return [{"type": "TEXT_MESSAGE_CONTENT", "messageId": mid, "delta": d["delta"]}]
            case "message_end" if d.get("role") == "assistant":
                return [{"type": "TEXT_MESSAGE_END", "messageId": mid}]
            case "tool_start":
                return [
                    {"type": "TOOL_CALL_START", "toolCallId": call, "toolCallName": d["name"]},
                    {
                        "type": "TOOL_CALL_ARGS",
                        "toolCallId": call,
                        "delta": json.dumps(d["args"], ensure_ascii=False),
                    },
                    {"type": "TOOL_CALL_END", "toolCallId": call},
                ]
            case "tool_end":
                return [
                    {
                        "type": "TOOL_CALL_RESULT",
                        "toolCallId": call,
                        "messageId": f"{event.run_id}-{call}",
                        "role": "tool",
                        "content": d["text"],
                    }
                ]
            case _:
                return [{"type": "CUSTOM", "name": event.type, "value": d}]


def _tao_format() -> WireFormat:
    return WireFormat(name="tao/v1", translator=TaoTranslator(), formatter=SseJsonFormatter())


_FORMATS: dict[str, Callable[[], WireFormat]] = {
    "tao/v1": _tao_format,
    "ag-ui": lambda: WireFormat(
        name="ag-ui",
        translator=TaoTranslator(),
        formatter=SseJsonFormatter(),
        encode_event=AgUiFormatter().frames,
    ),
}


def register_format(name: str, factory: Callable[[], WireFormat]) -> None:
    """按名字登记一套线协议. 同名覆盖先登记的."""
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
    "TaoTranslator",
    "WireFormat",
    "create_format",
    "format_names",
    "register_format",
)
