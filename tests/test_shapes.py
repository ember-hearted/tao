"""A0 形状自检。

跑法(在仓库根目录)。

    uv run pytest tests/test_shapes.py -q

它证明四件事。

1 每种消息、每个内容块、每个事件、每种条目都真的构造得出来,字段不多不少。
2 序列化成 JSON 再读回来,形状不变。形状必须能落盘,否则存储层无处安放。
3 每一条联合的规范集合都有对应的处理分支。往联合里加一种却忘了加分支,这里失败。
4 工具能按 Protocol 的形状跑起来,且工具结果靠 tool_call_id 配回调用。

第 3 条是 Python 版的穷尽检查。TypeScript 靠编译器,Python 靠这张对账表。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import unittest
from collections.abc import Callable
from typing import Any, Literal

from agent.entry import (
    ENTRY_KINDS,
    BranchSummaryEntry,
    CompactionEntry,
    ContextEditEntry,
    CustomEntry,
    CustomMessageEntry,
    LabelEntry,
    MessageEntry,
    ModelChangeEntry,
    SessionHeader,
    SessionInfoEntry,
    ThinkingLevelChangeEntry,
    UsageEntry,
    entry_from_dict,
)
from ai.event import (
    EVENT_TYPES,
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
from ai.message import (
    MESSAGE_ROLES,
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_from_dict,
)
from ai.stream import StreamRequest, tool_declarations
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolDeclaration,
    ToolResult,
)

# ---- 样本 ----


def sample_messages() -> list[Message]:
    return [
        SystemMessage(
            content="你在一个本地仓库里工作。",
            timestamp=1,
            sections={"preamble": "你是助手", "cwd": "/repo"},
            tools_added=[
                ToolDeclaration(
                    name="read",
                    description="读一个文本文件的指定行。",
                    parameters=JsonSchemaObject(
                        properties={"path": {"type": "string"}},
                        required=("path",),
                    ),
                )
            ],
            tools_removed=["bash"],
            complete=True,
        ),
        UserMessage(
            content=[
                TextContent(text="看一下 read.py"),
                ImageContent(data="AAAA", mime_type="image/png"),
            ],
            timestamp=2,
        ),
        AssistantMessage(
            content=[
                ThinkingContent(thinking="先看文件。", thinking_signature="sig"),
                TextContent(text="我读一下。"),
                ToolCall(id="call_1", name="read", arguments={"path": "read.py"}),
            ],
            stop_reason="toolUse",
            usage=Usage(
                input=12,
                output=8,
                cache_read=3,
                cache_write=2,
                total_tokens=20,
                cost_total=0.001,
                reasoning=1,
            ),
            provider="faux",
            model="faux-1",
            timestamp=3,
        ),
        ToolResultMessage(
            tool_call_id="call_1",
            tool_name="read",
            content=[
                TextContent(text="1\timport ..."),
                ImageContent(data="BBBB", mime_type="image/png"),
            ],
            is_error=False,
            timestamp=4,
            details={"lines": 1},
            duration_ms=5,
            usage=Usage(input=3, output=1),
        ),
    ]


def sample_events(messages: list[Message]) -> list[AgentEvent]:
    assistant = messages[2]
    assert isinstance(assistant, AssistantMessage)
    call = next(block for block in assistant.content if isinstance(block, ToolCall))
    return [
        AgentStart(),
        TurnStart(turn=1),
        MessageStart(message=assistant),
        RunIssue(phase="retrying", code="TIMEOUT", message="读取超时", attempt=1, max_retries=2),
        MessageUpdate(message=assistant, delta="我读", thinking_delta="先想"),
        MessageReset(),
        ToolArgsProgress(index=0, name="read", bytes=12),
        MessageEnd(message=assistant),
        ToolExecutionStart(tool_call_id=call.id, tool_name=call.name, args=call.arguments),
        ToolExecutionUpdate(
            tool_call_id=call.id,
            tool_name=call.name,
            args=call.arguments,
            partial_result=ToolResult(content=[TextContent(text="读到 1 行")]),
        ),
        ToolExecutionEnd(
            tool_call_id=call.id,
            tool_name=call.name,
            result=ToolResult(content=[TextContent(text="ok")]),
        ),
        TurnEnd(turn=1, message=assistant, tool_results=[]),
        AgentEnd(messages=messages),
    ]


def sample_entries(user: Message, assistant: Message) -> list[Any]:
    return [
        MessageEntry(id="e1", parent_id=None, at="2026-12-08T06:00:01Z", message=user),
        MessageEntry(id="e2", parent_id="e1", at="2026-12-08T06:00:02Z", message=assistant),
        ModelChangeEntry(
            id="e3",
            parent_id="e2",
            at="2026-12-08T06:00:03Z",
            provider="faux",
            model_id="faux-2",
            thinking_level="low",
        ),
        ThinkingLevelChangeEntry(
            id="e4",
            parent_id="e3",
            at="2026-12-08T06:00:04Z",
            thinking_level="high",
        ),
        UsageEntry(
            id="e5",
            parent_id="e4",
            at="2026-12-08T06:00:05Z",
            usage_kind="request",
            provider="faux",
            model="faux-2",
            usage=Usage(input=1, output=2),
            note="ok",
        ),
        CompactionEntry(
            id="e6",
            parent_id="e5",
            at="2026-12-08T06:10:00Z",
            summary="用户要求读 read.py。",
            first_kept_entry_id="e2",
            tokens_before=48000,
            usage=Usage(input=1, output=2),
            from_hook=False,
            system_message=None,
        ),
        BranchSummaryEntry(
            id="e7",
            parent_id="e6",
            at="2026-12-08T06:20:00Z",
            from_id="e1",
            summary="分支摘要",
            details={"x": 1},
            from_hook=False,
        ),
        CustomEntry(
            id="e8",
            parent_id="e7",
            at="2026-12-08T06:30:00Z",
            custom_kind="note",
            data={"k": "v"},
        ),
        CustomMessageEntry(
            id="e9",
            parent_id="e8",
            at="2026-12-08T06:40:00Z",
            custom_kind="display",
            content="hello",
            details=None,
            display=True,
        ),
        ContextEditEntry(
            id="e10",
            parent_id="e9",
            at="2026-12-08T06:50:00Z",
            target_id="e2",
            replacement={"content": None},
        ),
        LabelEntry(
            id="e11",
            parent_id="e10",
            at="2026-12-08T07:00:00Z",
            target_id="e2",
            label="checkpoint",
        ),
        SessionInfoEntry(
            id="e12",
            parent_id="e11",
            at="2026-12-08T07:10:00Z",
            name="session 1",
        ),
    ]


# ---- 运行期分派表。缺一种,下面的对账测试立刻失败 ----


def describe_message(message: Message) -> str:
    match message:
        case SystemMessage():
            return f"系统提示 {_content_length(message.content)} 字"
        case UserMessage():
            return f"用户说 {_content_length(message.content)} 字"
        case AssistantMessage():
            calls = sum(1 for b in message.content if isinstance(b, ToolCall))
            return f"助手 {calls} 次调用,结束原因 {message.stop_reason}"
        case ToolResultMessage():
            return f"工具 {message.tool_name} {'失败' if message.is_error else '成功'}"
        case _:
            raise AssertionError(f"没有分支处理这种消息: {type(message).__name__}")


def describe_event(event: AgentEvent) -> str:
    match event:
        case AgentStart():
            return "开始"
        case TurnStart():
            return f"第 {event.turn} 轮"
        case MessageStart():
            return f"消息开始 {event.message.role}"
        case MessageUpdate():
            return f"增量 {event.delta or event.thinking_delta}"
        case MessageReset():
            return "消息重置"
        case RunIssue():
            return event.description
        case ToolArgsProgress():
            return f"生成 {event.name} 参数 {event.bytes} 字节"
        case MessageEnd():
            return f"消息结束 {event.message.role}"
        case ToolExecutionStart():
            return f"工具开始 {event.tool_name}"
        case ToolExecutionUpdate():
            return f"工具进度 {event.tool_call_id}"
        case ToolExecutionEnd():
            return f"工具结束 {event.tool_name}"
        case TurnEnd():
            return f"第 {event.turn} 轮结束,工具结果 {len(event.tool_results)} 个"
        case AgentEnd():
            return f"结束,产生 {len(event.messages)} 条消息"
        case _:
            raise AssertionError(f"没有分支处理这种事件: {type(event).__name__}")


def describe_entry(entry: Any) -> str:
    match entry:
        case MessageEntry():
            return f"{entry.id} 消息 {entry.message.role}"
        case ModelChangeEntry():
            return f"{entry.id} 换到 {entry.model_id}"
        case ThinkingLevelChangeEntry():
            return f"{entry.id} 思考档 {entry.thinking_level}"
        case UsageEntry():
            return f"{entry.id} 用量 {entry.usage_kind}"
        case CompactionEntry():
            return f"{entry.id} 压缩,保留自 {entry.first_kept_entry_id}"
        case BranchSummaryEntry():
            return f"{entry.id} 分支摘要 {entry.from_id}"
        case CustomEntry():
            return f"{entry.id} 自定义 {entry.custom_kind}"
        case CustomMessageEntry():
            return f"{entry.id} 自定义消息 {entry.custom_kind}"
        case ContextEditEntry():
            return f"{entry.id} 编辑 {entry.target_id}"
        case LabelEntry():
            return f"{entry.id} 标签 {entry.label}"
        case SessionInfoEntry():
            return f"{entry.id} 会话 {entry.name}"
        case _:
            raise AssertionError(f"没有分支处理这种条目: {type(entry).__name__}")


MESSAGE_HANDLERS: dict[str, Callable[[Message], str]] = {
    "system": describe_message,
    "user": describe_message,
    "assistant": describe_message,
    "toolResult": describe_message,
}
EVENT_HANDLERS: dict[str, Callable[[AgentEvent], str]] = {
    "agent_start": describe_event,
    "turn_start": describe_event,
    "message_start": describe_event,
    "run_issue": describe_event,
    "message_update": describe_event,
    "message_reset": describe_event,
    "tool_args_progress": describe_event,
    "message_end": describe_event,
    "tool_execution_start": describe_event,
    "tool_execution_update": describe_event,
    "tool_execution_end": describe_event,
    "turn_end": describe_event,
    "agent_end": describe_event,
}
ENTRY_HANDLERS: dict[str, Callable[[Any], str]] = {
    "message": describe_entry,
    "model_change": describe_entry,
    "thinking_level_change": describe_entry,
    "usage": describe_entry,
    "compaction": describe_entry,
    "branch_summary": describe_entry,
    "custom": describe_entry,
    "custom_message": describe_entry,
    "context_edit": describe_entry,
    "label": describe_entry,
    "session_info": describe_entry,
}


def _content_length(content: str | list[Any]) -> int:
    if isinstance(content, str):
        return len(content)
    return sum(len(block.text) for block in content if isinstance(block, TextContent))


# ---- 一个工具,按形状实现 ----


class NoAbort:
    """测试用的中止信号。永远不中止。"""

    aborted = False

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


class ReadTool:
    """最小只读工具。字段与 Tool 协议对齐,不继承。"""

    name = "read"
    label = "读文件"
    description = "读一个文本文件的指定行。要改文件前先读。"
    parameters = JsonSchemaObject(
        properties={"path": {"type": "string", "description": "相对或绝对路径"}},
        required=("path",),
        additional_properties=False,
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = "read 读文件内容,改文件前先用它"

    def prepare_arguments(self, args: Any) -> dict[str, Any]:
        return {"path": args["path"]}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, Any],
        context: ToolContext,
        on_update: Callable[[ToolResult], None] | None = None,
    ) -> ToolResult:
        del tool_call_id, on_update
        if context.signal.aborted:
            return ToolResult(content=[TextContent(text="已中止")], is_error=True)
        return ToolResult(
            content=[TextContent(text=f"读到 {params['path']},工作目录 {context.cwd}")],
            is_error=False,
        )


# ---- 测试 ----


class ShapeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.messages = sample_messages()
        self.events = sample_events(self.messages)
        self.entries = sample_entries(self.messages[1], self.messages[2])

    def test_message_roles_are_all_constructible_and_handled(self) -> None:
        seen = {message.role for message in self.messages}
        self.assertEqual(seen, set(MESSAGE_ROLES), "构造出的角色和规范集合不一致")
        self.assertEqual(set(MESSAGE_HANDLERS), set(MESSAGE_ROLES), "分派表缺角色")
        for message in self.messages:
            self.assertTrue(describe_message(message))

    def test_message_content_blocks_round_trip(self) -> None:
        blocks = [
            TextContent(text="hello"),
            ImageContent(data="AAAA", mime_type="image/png"),
            ThinkingContent(thinking="想", thinking_signature="sig", redacted=False),
            ToolCall(id="c1", name="read", arguments={"path": "a.py"}),
        ]
        for block in blocks:
            data = block.to_dict()
            back = type(block).from_dict(data)
            self.assertEqual(back, block, f"{type(block).__name__} 往返变了")

    def test_messages_json_round_trip(self) -> None:
        for message in self.messages:
            data = message.to_dict()
            text = json.dumps(data, ensure_ascii=False)
            back = message_from_dict(json.loads(text))
            self.assertEqual(back, message, f"{message.role} 往返变了")

    def test_stop_reason_includes_deferred(self) -> None:
        message = AssistantMessage(
            content=[TextContent(text="等等")],
            provider="faux",
            model="faux-1",
            usage=Usage(),
            stop_reason="deferred",
            timestamp=1,
        )
        self.assertEqual(message.stop_reason, "deferred")

    def test_usage_fields(self) -> None:
        usage = Usage(
            input=1,
            output=2,
            cache_read=3,
            cache_write=4,
            total_tokens=10,
            cost_total=0.5,
            reasoning=6,
        )
        data = usage.to_dict()
        self.assertEqual(data["cache_read"], 3)
        self.assertEqual(data["cache_write"], 4)
        self.assertEqual(data["total_tokens"], 10)
        self.assertEqual(data["cost_total"], 0.5)
        self.assertEqual(data["reasoning"], 6)
        self.assertEqual(Usage.from_dict(data), usage)

    def test_system_message_sections_and_tools_round_trip(self) -> None:
        original = self.messages[0]
        assert isinstance(original, SystemMessage)
        data = original.to_dict()
        back = SystemMessage.from_dict(data)
        self.assertEqual(back, original)
        self.assertEqual(back.sections, {"preamble": "你是助手", "cwd": "/repo"})
        assert back.tools_added is not None
        self.assertEqual(back.tools_added[0].name, "read")
        self.assertEqual(back.tools_removed, ["bash"])
        self.assertTrue(back.complete)

    def test_system_message_complete_defaults_false_for_old_rows(self) -> None:
        legacy_data: dict[str, JsonValue] = {"content": "旧提示", "timestamp": 1}
        legacy = SystemMessage.from_dict(legacy_data)
        self.assertFalse(legacy.complete)

        forced = SystemMessage(content="新提示", timestamp=2, complete=True)
        self.assertEqual(SystemMessage.from_dict(forced.to_dict()), forced)

    def test_tool_declaration_constrained_sampling_round_trip(self) -> None:
        declaration = ToolDeclaration(
            name="read",
            description="读文件",
            parameters=JsonSchemaObject(properties={"path": {"type": "string"}}),
            constrained_sampling={"type": "json_schema", "strict": "prefer"},
        )
        data = declaration.to_dict()
        back = ToolDeclaration.from_dict(data)
        self.assertEqual(back, declaration)
        assert isinstance(back.constrained_sampling, dict)
        self.assertEqual(back.constrained_sampling["type"], "json_schema")

    def test_tool_result_structured_fields(self) -> None:
        result = ToolResult(
            content=[TextContent(text="ok")],
            is_error=False,
            details={"lines": 1},
            structured_content={"value": 2},
            usage=Usage(input=1, output=1),
            terminate=False,
        )
        self.assertEqual(result.details, {"lines": 1})
        self.assertEqual(result.structured_content, {"value": 2})
        assert result.usage is not None
        self.assertEqual(result.usage.input, 1)
        self.assertFalse(result.terminate)

    def test_tool_call_links_to_result(self) -> None:
        assistant = self.messages[2]
        result = self.messages[3]
        assert isinstance(assistant, AssistantMessage)
        assert isinstance(result, ToolResultMessage)
        call = next(block for block in assistant.content if isinstance(block, ToolCall))
        self.assertEqual(call.id, result.tool_call_id)

    def test_tool_executes_against_protocol_shape(self) -> None:
        tool = ReadTool()
        context = ToolContext(cwd="/repo", signal=NoAbort())
        result = asyncio.run(tool.execute("call_1", {"path": "read.py"}, context))
        self.assertFalse(result.is_error)
        block = result.content[0]
        assert isinstance(block, TextContent)
        self.assertEqual(block.text, "读到 read.py,工作目录 /repo")
        self.assertTrue(tool.read_only)
        self.assertEqual(tool.prepare_arguments({"path": "a.py"}), {"path": "a.py"})

    def test_tool_declarations_from_registry(self) -> None:
        declarations = tool_declarations({"read": ReadTool()})
        self.assertEqual(len(declarations), 1)
        self.assertEqual(declarations[0].name, "read")

    def test_event_types_are_all_constructible_and_handled(self) -> None:
        seen = [event.type for event in self.events]
        self.assertEqual(seen, list(EVENT_TYPES), "事件顺序与规范集合不一致")
        self.assertEqual(set(EVENT_HANDLERS), set(EVENT_TYPES), "分派表缺事件")
        for event in self.events:
            self.assertTrue(describe_event(event))

    def test_message_update_carries_thinking_delta(self) -> None:
        assistant = self.messages[2]
        assert isinstance(assistant, AssistantMessage)
        update = MessageUpdate(message=assistant, delta="我读", thinking_delta="先想")
        fields = {field.name for field in dataclasses.fields(update)}
        self.assertEqual(fields, {"message", "delta", "thinking_delta", "type"})
        self.assertEqual(update.thinking_delta, "先想")
        self.assertIsNone(MessageUpdate(message=assistant, delta="我读").thinking_delta)
        payload = dataclasses.asdict(update)
        self.assertEqual(payload["thinking_delta"], "先想")

    def test_event_payloads_are_json_safe(self) -> None:
        for event in self.events:
            text = json.dumps(dataclasses.asdict(event), ensure_ascii=False)
            self.assertIn(event.type, text)
            if isinstance(event, ToolExecutionUpdate):
                self.assertEqual(event.tool_call_id, "call_1")
                partial = event.partial_result.content[0]
                assert isinstance(partial, TextContent)
                self.assertEqual(partial.text, "读到 1 行")
            if isinstance(event, MessageUpdate):
                self.assertEqual(event.thinking_delta, "先想")

    def test_entry_kinds_are_all_constructible_and_handled(self) -> None:
        seen = {entry.kind for entry in self.entries}
        self.assertEqual(seen, set(ENTRY_KINDS), "构造出的条目种类和规范集合不一致")
        self.assertEqual(set(ENTRY_HANDLERS), set(ENTRY_KINDS), "分派表缺条目种类")
        for entry in self.entries:
            self.assertTrue(describe_entry(entry))

    def test_entries_json_round_trip(self) -> None:
        for entry in self.entries:
            data = entry.to_dict()
            text = json.dumps(data, ensure_ascii=False)
            back = entry_from_dict(json.loads(text))
            self.assertEqual(back, entry, f"{entry.id} 往返变了")

    def test_entry_tree_is_walkable(self) -> None:
        by_id = {entry.id: entry for entry in self.entries}
        self.assertIsNone(by_id["e1"].parent_id, "根条目的 parent_id 应为 None")
        current = self.entries[-1]
        walked = [current.id]
        while current.parent_id is not None:
            current = by_id[current.parent_id]
            walked.append(current.id)
        self.assertEqual(
            walked,
            ["e12", "e11", "e10", "e9", "e8", "e7", "e6", "e5", "e4", "e3", "e2", "e1"],
            "顺着 parent_id 走不回根",
        )

    def test_session_header_version_and_not_in_tree(self) -> None:
        header = SessionHeader(id="s1", at="2026-12-08T06:00:00Z", cwd="/repo")
        data = header.to_dict()
        self.assertEqual(data["kind"], "header")
        self.assertEqual(data["version"], 4)
        self.assertNotIn("parent_id", data, "文件头不该有 parent_id")

    def test_stream_request_shape(self) -> None:
        request = StreamRequest(
            messages=self.messages,
            tools=[
                ToolDeclaration(
                    name="read",
                    description="读文件",
                    parameters=JsonSchemaObject(properties={}),
                )
            ],
        )
        fields = {field.name for field in dataclasses.fields(request)}
        self.assertEqual(
            fields,
            {
                "messages",
                "tools",
                "tool_choice",
                "temperature",
                "max_tokens",
                "thinking_level",
                "session_id",
                "api_key",
                "cancelled",
            },
            "StreamRequest 字段集合变了",
        )
        self.assertIsNone(request.tool_choice)
        self.assertNotIn("system", fields, "StreamRequest 不该再有 system 字段")
        self.assertEqual(request.messages[0].role, "system")

    def test_decode_error_carries_line_number(self) -> None:
        with self.assertRaises(ValueError) as caught:
            entry_from_dict({"kind": "nope"}, lineno=7)
        self.assertIn("7", str(caught.exception))

    def test_decode_stream_request_error_carries_line_number(self) -> None:
        with self.assertRaises(ValueError) as caught:
            message_from_dict({"role": "nope"}, lineno=9)
        self.assertIn("9", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
