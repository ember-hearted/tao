"""SSE 传输层与 tao/v1 线协议自检: 帧格式, id 分配, 十种事件的映射与协议注册表.

前两组用 ai.sse 的通用协议与缓冲, 后两组用 app.web.formats 的具体线协议.
跑法 (在仓库根目录): uv run pytest tests/test_sse.py -q --no-cov
"""

from __future__ import annotations

import json
import unittest
from typing import cast

from ai.event import (
    AgentEnd,
    AgentEvent,
    AgentStart,
    MessageEnd,
    MessageReset,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    ToolExecutionUpdate,
    TurnEnd,
    TurnStart,
)
from ai.message import (
    AssistantMessage,
    JsonValue,
    StopReason,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.sse import EventBuffer, SseJsonFormatter, WireEvent
from ai.tool import ToolResult
from app.web import formats
from app.web.formats import (
    DEFAULT_FORMAT,
    TaoTranslator,
    WireFormat,
    create_format,
    format_names,
    register_format,
)


def assistant(
    text: str = "",
    *,
    stop_reason: StopReason = "stop",
    error: str | None = None,
) -> AssistantMessage:
    """一条定稿助手消息, 只带一个文本块."""
    return AssistantMessage(
        content=[TextContent(text=text)] if text else [],
        provider="faux",
        model="faux-1",
        usage=Usage(),
        stop_reason=stop_reason,
        timestamp=1,
        error_message=error,
    )


def tool_result(text: str, *, is_error: bool = False) -> ToolResult:
    return ToolResult(content=[TextContent(text=text)], is_error=is_error)


class FrameTest(unittest.TestCase):
    def test_frame_has_id_event_and_data_lines(self) -> None:
        frame = SseJsonFormatter().frame(7, "message_update", {"delta": "你好"})
        self.assertEqual(
            frame.decode("utf-8"),
            'id: 7\nevent: message_update\ndata: {"delta":"你好"}\n\n',
        )

    def test_frame_sorts_keys_so_replays_are_stable(self) -> None:
        formatter = SseJsonFormatter()
        data: dict[str, JsonValue] = {"name": "read", "id": "call-1"}
        self.assertEqual(
            formatter.frame(1, "tool_start", data),
            b'id: 1\nevent: tool_start\ndata: {"id":"call-1","name":"read"}\n\n',
        )


class TranslatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.translator = TaoTranslator()

    def test_agent_and_turn_start(self) -> None:
        self.assertEqual(self.translator.translate(AgentStart()).type, "agent_start")
        wire = self.translator.translate(TurnStart(turn=2))
        self.assertEqual(wire.type, "turn_start")
        self.assertEqual(wire.data, {"turn": 2})

    def test_message_start_has_role_and_tool_identity(self) -> None:
        user = UserMessage(content="你好", timestamp=1)
        wire = self.translator.translate(MessageStart(message=user))
        self.assertEqual(wire.type, "message_start")
        self.assertEqual(wire.data, {"role": "user"})
        result = ToolResultMessage(
            tool_call_id="call-1",
            tool_name="read",
            content=[TextContent(text="内容")],
            is_error=False,
            timestamp=2,
        )
        wire = self.translator.translate(MessageStart(message=result))
        self.assertEqual(
            wire.data,
            {"role": "toolResult", "tool_call_id": "call-1", "tool_name": "read"},
        )

    def test_message_update_carries_text_and_thinking(self) -> None:
        text = self.translator.translate(
            MessageUpdate(message=assistant("你"), delta="你", thinking_delta=None)
        )
        self.assertEqual(text.type, "message_update")
        self.assertEqual(text.data, {"delta": "你", "thinking": ""})
        thinking = self.translator.translate(
            MessageUpdate(message=assistant(), delta="", thinking_delta="想")
        )
        self.assertEqual(thinking.data, {"delta": "", "thinking": "想"})

    def test_message_reset_translates_to_empty_wire_event(self) -> None:
        wire = self.translator.translate(MessageReset())
        self.assertEqual((wire.type, wire.data), ("message_reset", {}))

    def test_message_end_keeps_the_final_message(self) -> None:
        message = assistant("定稿")
        wire = self.translator.translate(MessageEnd(message=message))
        self.assertEqual(wire.type, "message_end")
        payload = cast(dict[str, JsonValue], wire.data["message"])
        self.assertEqual(payload["role"], "assistant")
        self.assertEqual(wire.data["role"], "assistant")

    def test_tool_start_update_and_end(self) -> None:
        start = self.translator.translate(
            ToolExecutionStart(tool_call_id="c1", tool_name="read", args={"path": "a.txt"})
        )
        self.assertEqual(start.data, {"id": "c1", "name": "read", "args": {"path": "a.txt"}})
        update = self.translator.translate(
            ToolExecutionUpdate(
                tool_call_id="c1",
                tool_name="read",
                args={},
                partial_result=tool_result("中途"),
            )
        )
        self.assertEqual(update.type, "tool_update")
        self.assertEqual(update.data["text"], "中途")
        end = self.translator.translate(
            ToolExecutionEnd(tool_call_id="c1", tool_name="read", result=tool_result("全文"))
        )
        self.assertEqual(end.type, "tool_end")
        self.assertEqual(end.data, {"id": "c1", "name": "read", "status": "ok", "text": "全文"})
        failed = self.translator.translate(
            ToolExecutionEnd(
                tool_call_id="c1",
                tool_name="read",
                result=tool_result("坏了", is_error=True),
            )
        )
        self.assertEqual(failed.data["status"], "error")
        stopped = self.translator.translate(
            ToolExecutionEnd(
                tool_call_id="c2",
                tool_name="bash",
                result=ToolResult(
                    content=[], duration_ms=320, details={"code": "TOOL_ABORTED"}, is_error=True
                ),
            )
        )
        self.assertEqual(stopped.data["duration_ms"], 320)
        self.assertIs(stopped.data["stopped"], True)
        self.assertNotIn("details", stopped.data)

    def test_turn_end(self) -> None:
        wire = self.translator.translate(TurnEnd(message=assistant("答"), tool_results=[], turn=3))
        self.assertEqual(wire.type, "turn_end")
        self.assertEqual(wire.data, {"turn": 3, "stop_reason": "stop", "error": None})

    def test_turn_end_without_turn_index_and_with_error(self) -> None:
        wire = self.translator.translate(
            TurnEnd(
                message=assistant(error="已中止", stop_reason="aborted"),
                tool_results=[],
            )
        )
        self.assertEqual(wire.data, {"turn": None, "stop_reason": "aborted", "error": "已中止"})

    def test_agent_end_counts_messages(self) -> None:
        wire = self.translator.translate(AgentEnd(messages=[assistant("一"), assistant("二")]))
        self.assertEqual(wire.type, "agent_end")
        self.assertEqual(wire.data, {"message_count": 2})

    def test_all_ten_events_translate_to_json(self) -> None:
        user = UserMessage(content="问", timestamp=1)
        events: list[AgentEvent] = [
            AgentStart(),
            TurnStart(turn=1),
            MessageStart(message=user),
            MessageUpdate(message=assistant("答"), delta="答"),
            MessageEnd(message=assistant("答")),
            ToolExecutionStart(tool_call_id="c1", tool_name="read", args={}),
            ToolExecutionUpdate(
                tool_call_id="c1",
                tool_name="read",
                args={},
                partial_result=tool_result("半"),
            ),
            ToolExecutionEnd(tool_call_id="c1", tool_name="read", result=tool_result("全")),
            TurnEnd(message=assistant("答"), tool_results=[]),
            AgentEnd(messages=[assistant("答")]),
        ]
        for event in events:
            wire = self.translator.translate(event)
            self.assertIsNone(wire.id)
            self.assertIsInstance(json.loads(json.dumps(wire.data, ensure_ascii=False)), dict)


class RegistryTest(unittest.TestCase):
    def test_default_format_is_registered(self) -> None:
        self.assertIn(DEFAULT_FORMAT, format_names())
        wire_format = create_format(DEFAULT_FORMAT)
        self.assertEqual(wire_format.name, DEFAULT_FORMAT)
        self.assertIsInstance(wire_format.translator, TaoTranslator)
        self.assertIsInstance(wire_format.formatter, SseJsonFormatter)

    def test_unknown_format_lists_available_names(self) -> None:
        with self.assertRaises(ValueError) as caught:
            create_format("nope")
        self.assertIn("nope", str(caught.exception))
        self.assertIn(DEFAULT_FORMAT, str(caught.exception))

    def test_register_format_extends_the_registry(self) -> None:
        def factory() -> WireFormat:
            return WireFormat(
                name="test-format",
                translator=TaoTranslator(),
                formatter=SseJsonFormatter(),
            )

        register_format("test-format", factory)
        try:
            self.assertIn("test-format", format_names())
            self.assertEqual(create_format("test-format").name, "test-format")
        finally:
            formats._FORMATS.pop("test-format", None)


class BufferTest(unittest.TestCase):
    def test_publish_assigns_increasing_ids_and_replays_since(self) -> None:
        buffer = EventBuffer()
        first = buffer.publish(WireEvent(type="agent_start", data={}))
        second = buffer.publish(WireEvent(type="agent_end", data={"message_count": 0}))
        self.assertEqual((first.id, second.id), (1, 2))
        self.assertEqual(buffer.latest_id, 2)
        self.assertEqual([event.id for event in buffer.events_since(1)], [2])
        self.assertEqual([event.id for event in buffer.events_since(0)], [1, 2])
        self.assertEqual(buffer.events_since(2), [])

    def test_wait_wakes_on_publish_and_close(self) -> None:
        buffer = EventBuffer()
        self.assertFalse(buffer.wait_for_events(0, 0.01))
        buffer.publish(WireEvent(type="agent_start", data={}))
        self.assertTrue(buffer.wait_for_events(0, 0.01))
        self.assertFalse(buffer.closed)
        buffer.close()
        self.assertTrue(buffer.closed)
        self.assertTrue(buffer.wait_for_events(99, 0.01))
        buffer.close()

    def test_publish_after_close_is_an_error(self) -> None:
        buffer = EventBuffer()
        buffer.close()
        with self.assertRaises(RuntimeError):
            buffer.publish(WireEvent(type="agent_end", data={}))

    def test_draft_is_cleared_on_message_reset(self) -> None:
        buffer = EventBuffer()
        buffer.publish(WireEvent(type="message_start", data={"role": "assistant"}))
        buffer.publish(WireEvent(type="message_update", data={"delta": "旧", "thinking": "想"}))
        self.assertEqual(buffer.draft(), {"text": "旧", "thinking": "想"})
        buffer.publish(WireEvent(type="message_reset", data={}))
        self.assertEqual(buffer.draft(), {})

    def test_buffer_keeps_only_the_latest_events(self) -> None:
        buffer = EventBuffer(2)
        for index in range(3):
            buffer.publish(WireEvent(type="message_update", data={"delta": str(index)}))
        self.assertEqual([event.id for event in buffer.events_since(0)], [2, 3])


if __name__ == "__main__":
    unittest.main()
