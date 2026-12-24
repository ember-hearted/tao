"""投影层自检。

覆盖: 具名投影的折叠与纯度、空日志、surface 四种消息、system 段补丁、
replace 影子替换的区间完整与工具配对校验、未知事件跳过、分支选择,
以及新投影与旧 legacy_context() 在现有会话夹具上的逐条黄金对照。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.entry import Append, Event, Replace
from agent.projection import (
    AdapterDefaults,
    HeaderReason,
    ProjectionError,
    ProjectionRegistry,
    RequestHeader,
    RequestHeaderProjection,
    SessionView,
    SurfaceEntry,
    SurfaceProjection,
    SurfaceState,
)
from agent.session import SessionStore
from ai.message import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_to_dict,
)
from ai.tool import JsonSchemaObject, ToolDeclaration


def read_tool() -> ToolDeclaration:
    properties: dict[str, JsonValue] = {"path": {"type": "string"}}
    return ToolDeclaration(
        name="read",
        description="读文件",
        parameters=JsonSchemaObject(properties=properties),
    )


def replace_event(
    kind: str, start_seq: int, end_seq: int, message: Message, *, seq: int | None = None
) -> Event:
    return Event(
        type=kind,
        seq=seq,
        at="",
        payload={"message": message_to_dict(message)},
        id="",
        parent_id=None,
        surface_op=Replace(start_seq=start_seq, end_seq=end_seq),
    )


def surface_event(
    kind: str,
    seq: int | None,
    message: Message,
    *,
    parent_id: str | None = None,
) -> Event:
    return Event(
        type=kind,
        seq=seq,
        at="t",
        payload={"message": message_to_dict(message)},
        id=f"e{seq}",
        parent_id=parent_id,
    )


def compaction_event(
    first_kept_entry_id: str,
    summary: str,
    *,
    system_message: SystemMessage | None = None,
) -> Event:
    payload: dict[str, JsonValue] = {
        "summary": summary,
        "first_kept_entry_id": first_kept_entry_id,
        "tokens_before": 0,
        "usage": None,
        "from_hook": False,
        "system_message": system_message.to_dict() if system_message is not None else None,
        "details": None,
    }
    return Event(
        type="compaction/summary",
        seq=None,
        at="t",
        payload=payload,
        id="",
        parent_id=None,
    )


def transaction_event(kind: str, *, parent_id: str | None = None) -> Event:
    return Event(type=kind, seq=None, at="t", payload={}, id="", parent_id=parent_id)


def header_event(header: RequestHeader, *, parent_id: str | None = None) -> Event:
    return Event(
        type="request/header",
        seq=None,
        at="t",
        payload=header.to_dict(),
        id="",
        parent_id=parent_id,
    )


def header(reason: HeaderReason = "initial", model: str = "m1") -> RequestHeader:
    return RequestHeader(
        provider="p",
        model=model,
        tools=("read",),
        reason=reason,
        temperature=0.2,
        max_tokens=64,
        context_window=4096,
    )


class ProjectionProtocolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def test_registry_folds_named_projection_into_initial_state(self) -> None:
        registry = ProjectionRegistry()
        surface = SurfaceProjection()
        registry.register(surface)
        self.assertEqual(registry.fold([]), {"surface": SurfaceState()})
        self.assertEqual(surface.name, "surface")
        self.assertEqual(surface.initial(), SurfaceState())

    def test_fold_is_pure_and_does_not_touch_events(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        events = store.events()
        before = list(events)
        registry = ProjectionRegistry()
        registry.register(SurfaceProjection())

        first = registry.fold(events)
        second = registry.fold(events)
        self.assertEqual(first, second)
        self.assertEqual(events, before)

    def test_empty_log_projects_to_empty_view(self) -> None:
        view = SessionView.from_events([])
        self.assertEqual(view.messages, [])
        self.assertIsNone(view.header)
        self.assertEqual(view.labels, {})
        self.assertEqual(view.usage, [])

    def test_append_events_keep_event_order(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="二")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.append_message(UserMessage(content="三", timestamp=3))
        view = SessionView.from_events(store.events())
        self.assertEqual(
            view.messages,
            [
                UserMessage(content="一", timestamp=1),
                AssistantMessage(
                    content=[TextContent(text="二")],
                    provider="p",
                    model="m",
                    usage=Usage(),
                    stop_reason="stop",
                    timestamp=2,
                ),
                UserMessage(content="三", timestamp=3),
            ],
        )

    def test_append_surface_op_extends_surface(self) -> None:
        projection = SurfaceProjection()
        event = Event(
            type="user/message",
            seq=1,
            at="t",
            payload={"message": message_to_dict(UserMessage(content="一", timestamp=1))},
            id="e1",
            parent_id=None,
            surface_op=Append(),
        )
        state = projection.apply(projection.initial(), event)
        self.assertEqual([(entry.start_seq, entry.end_seq) for entry in state.entries], [(1, 1)])

    def test_unknown_event_is_skipped_without_seq_or_payload(self) -> None:
        projection = SurfaceProjection()
        state = projection.initial()
        unknown = Event(type="future/thing", seq=None, at="t", payload={}, id="u", parent_id=None)
        self.assertIs(projection.apply(state, unknown), state)

    def test_transaction_event_without_seq_still_marks_busy(self) -> None:
        projection = SurfaceProjection()
        state = projection.apply(projection.initial(), transaction_event("compaction/start"))
        self.assertTrue(state.busy)
        self.assertEqual(state.vacant, ())

    def test_surface_event_without_seq_is_rejected(self) -> None:
        projection = SurfaceProjection()
        event = surface_event("user/message", None, UserMessage(content="x", timestamp=1))
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(projection.initial(), event)
        self.assertIn("seq", str(caught.exception))

    def test_missing_message_payload_is_rejected(self) -> None:
        projection = SurfaceProjection()
        event = Event(type="user/message", seq=1, at="t", payload={}, id="e1", parent_id=None)
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(projection.initial(), event)
        self.assertIn("message", str(caught.exception))

    def test_bad_message_payload_is_rejected(self) -> None:
        projection = SurfaceProjection()
        bad: dict[str, JsonValue] = {"role": "user", "content": 12, "timestamp": 1}
        event = Event(
            type="user/message",
            seq=1,
            at="t",
            payload={"message": bad},
            id="e1",
            parent_id=None,
        )
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(projection.initial(), event)
        self.assertIn("解码失败", str(caught.exception))

    def test_broken_known_event_cannot_decide_leaf(self) -> None:
        broken = Event(type="user/message", seq=1, at="t", payload={}, id="e1", parent_id=None)
        registry = ProjectionRegistry()
        registry.register(SurfaceProjection())
        with self.assertRaises(ProjectionError) as caught:
            registry.fold([broken])
        self.assertIn("叶子", str(caught.exception))

    def test_missing_leaf_in_branch_is_rejected(self) -> None:
        event = surface_event("user/message", 1, UserMessage(content="一", timestamp=1))
        registry = ProjectionRegistry()
        registry.register(SurfaceProjection())
        with self.assertRaises(ProjectionError) as caught:
            registry.fold([event], leaf="missing")
        self.assertIn("断链", str(caught.exception))

    def test_default_leaf_ignores_unknown_tail_event(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_event(
            Event(
                type="future/thing",
                seq=None,
                at="",
                payload={"kept": True},
                id="",
                parent_id=None,
            )
        )
        view = SessionView.from_events(store.events())
        self.assertEqual([cast(UserMessage, message).content for message in view.messages], ["一"])


class RequestHeaderProjectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def test_header_projection_folds_the_latest_header(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_event(header_event(header("initial", "m1")))
        store.append_event(header_event(header("series", "m2")))

        view = SessionView.from_events(store.events())
        self.assertEqual(view.header, header("series", "m2"))
        self.assertEqual(RequestHeaderProjection().name, "header")

    def test_header_is_global_log_not_branch_scoped(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="一", timestamp=1))
        store.append_event(header_event(header("initial", "m1")))
        store.checkout(first.id)
        store.append_event(header_event(header("series", "m2")))

        view = SessionView.from_events(store.events())
        self.assertEqual(view.header, header("series", "m2"))
        self.assertEqual([cast(UserMessage, message).content for message in view.messages], ["一"])

    def test_header_event_is_not_a_surface_message(self) -> None:
        store = self.store()
        store.append_event(header_event(header("initial", "m1")))
        store.append_message(UserMessage(content="一", timestamp=1))

        view = SessionView.from_events(store.events())
        self.assertIsNotNone(view.header)
        self.assertEqual([cast(UserMessage, message).content for message in view.messages], ["一"])

    def test_header_with_adapter_and_optional_fields_round_trips(self) -> None:
        original = RequestHeader(
            provider="deepseek",
            model="deepseek-chat",
            tools=("read", "bash"),
            reason="change",
            temperature=None,
            max_tokens=None,
            context_window=None,
            adapter=AdapterDefaults(
                protocol="openai",
                context_window=128_000,
                max_output=8_192,
                tools=True,
                vision=False,
            ),
        )
        self.assertEqual(RequestHeader.from_dict(original.to_dict()), original)

    def test_header_with_bad_payload_is_rejected(self) -> None:
        valid = header().to_dict()
        cases: dict[str, dict[str, JsonValue]] = {
            "provider": {**valid, "provider": 1},
            "model": {key: value for key, value in valid.items() if key != "model"},
            "tools_type": {**valid, "tools": "read"},
            "tools_item": {**valid, "tools": [1]},
            "reason": {**valid, "reason": "later"},
            "temperature": {**valid, "temperature": "hot"},
            "max_tokens": {**valid, "max_tokens": "64"},
            "context_window": {**valid, "context_window": True},
            "adapter_type": {**valid, "adapter": "openai"},
            "adapter_field": {
                **valid,
                "adapter": {
                    "protocol": "openai",
                    "context_window": 1,
                    "max_output": 1,
                    "tools": "yes",
                    "vision": False,
                },
            },
            "adapter_field_int": {
                **valid,
                "adapter": {
                    "protocol": "openai",
                    "context_window": "wide",
                    "max_output": 1,
                    "tools": True,
                    "vision": False,
                },
            },
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                event = Event(
                    type="request/header",
                    seq=1,
                    at="t",
                    payload=payload,
                    id="h1",
                    parent_id=None,
                )
                with self.assertRaises(ProjectionError):
                    SessionView.from_events([event])


class SurfaceReplaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def contents(self, store: SessionStore) -> list[str | list[TextContent | ImageContent]]:
        view = SessionView.from_events(store.events())
        return [cast(UserMessage, message).content for message in view.messages]

    def test_replace_shadows_a_range(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        store.append_message(UserMessage(content="三", timestamp=3))
        store.append_event(
            replace_event("user/message", 1, 2, UserMessage(content="替换一二", timestamp=9))
        )
        self.assertEqual(self.contents(store), ["替换一二", "三"])

        projection = SurfaceProjection()
        state = projection.initial()
        for event in store.events():
            state = projection.apply(state, event)
        self.assertEqual(
            [(entry.start_seq, entry.end_seq) for entry in state.entries], [(1, 2), (3, 3)]
        )

    def test_replacing_the_replacement_shadows_again(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        store.append_event(
            replace_event("user/message", 1, 1, UserMessage(content="第一次", timestamp=9))
        )
        store.append_event(
            replace_event("user/message", 1, 2, UserMessage(content="第二次", timestamp=10))
        )
        self.assertEqual(self.contents(store), ["第二次"])

    def test_replace_system_message_rebuilds_head(self) -> None:
        store = self.store()
        store.append_message(SystemMessage(content="系统", timestamp=0))
        store.append_message(UserMessage(content="问", timestamp=1))
        store.append_event(
            replace_event("user/message", 1, 1, UserMessage(content="不再是系统", timestamp=9))
        )
        self.assertEqual(self.contents(store), ["不再是系统", "问"])
        view = SessionView.from_events(store.events())
        self.assertFalse(any(isinstance(message, SystemMessage) for message in view.messages))

    def test_replace_rejects_inverted_range(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_event(
            replace_event("user/message", 3, 1, UserMessage(content="坏", timestamp=2))
        )
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("start_seq", str(caught.exception))

    def test_replace_rejects_interval_outside_surface(self) -> None:
        store = self.store()
        store.append_event(
            replace_event("user/message", 1, 1, UserMessage(content="坏", timestamp=1))
        )
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("不在当前表面", str(caught.exception))

    def test_replace_rejects_incomplete_interval(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        store.append_event(
            replace_event("user/message", 1, 3, UserMessage(content="坏", timestamp=3))
        )
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("不完整", str(caught.exception))

    def test_replace_rejects_partial_entry(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        store.append_event(
            replace_event("user/message", 1, 2, UserMessage(content="合并", timestamp=3))
        )
        store.append_event(
            replace_event("user/message", 1, 1, UserMessage(content="切开", timestamp=4))
        )
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("切开了条目", str(caught.exception))

    def test_replace_rejects_gap_in_surface(self) -> None:
        state = SurfaceState(
            entries=[
                SurfaceEntry(
                    start_seq=1,
                    end_seq=1,
                    message=UserMessage(content="一", timestamp=1),
                ),
                SurfaceEntry(
                    start_seq=3,
                    end_seq=3,
                    message=UserMessage(content="三", timestamp=3),
                ),
            ]
        )
        event = replace_event("user/message", 1, 3, UserMessage(content="坏", timestamp=4), seq=4)
        with self.assertRaises(ProjectionError) as caught:
            SurfaceProjection().apply(state, event)
        self.assertIn("断开", str(caught.exception))

    def tool_store(self) -> SessionStore:
        store = self.store()
        store.append_message(UserMessage(content="问", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[
                    ToolCall(id="c1", name="read", arguments={"path": "a.txt"}),
                ],
                provider="p",
                model="m",
                usage=Usage(input=1),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="alpha")],
                is_error=False,
                timestamp=3,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="答")],
                provider="p",
                model="m",
                usage=Usage(output=2),
                stop_reason="stop",
                timestamp=4,
            )
        )
        return store

    def test_replace_cannot_split_tool_call_from_result(self) -> None:
        store = self.tool_store()
        store.append_event(
            replace_event("user/message", 2, 2, UserMessage(content="只换调用", timestamp=9))
        )
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("拆开了工具调用", str(caught.exception))

    def test_replace_cannot_split_result_from_call(self) -> None:
        store = self.tool_store()
        store.append_event(
            replace_event("user/message", 3, 3, UserMessage(content="只换结果", timestamp=9))
        )
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("拆开了工具调用", str(caught.exception))

    def test_replace_tolerates_tool_call_without_result(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="问", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[ToolCall(id="c1", name="read", arguments={"path": "a.txt"})],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        store.append_message(UserMessage(content="插话", timestamp=3))
        store.append_event(
            replace_event("user/message", 3, 3, UserMessage(content="替换插话", timestamp=9))
        )
        messages = SessionView.from_events(store.events()).messages
        self.assertEqual(cast(UserMessage, messages[0]).content, "问")
        self.assertEqual(cast(UserMessage, messages[2]).content, "替换插话")

    def test_replace_tool_call_and_result_together(self) -> None:
        store = self.tool_store()
        store.append_event(
            replace_event("user/message", 2, 3, UserMessage(content="压缩这一轮", timestamp=9))
        )
        messages = SessionView.from_events(store.events()).messages
        self.assertEqual(cast(UserMessage, messages[0]).content, "问")
        self.assertEqual(cast(UserMessage, messages[1]).content, "压缩这一轮")
        self.assertEqual(cast(AssistantMessage, messages[2]).content, [TextContent(text="答")])


class CompactionProjectionTest(unittest.TestCase):
    """压缩事件折进表面: 摘要替换前缀、first_kept、工具配对与未闭合事务."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def contents(self, store: SessionStore) -> list[str]:
        view = SessionView.from_events(store.events())
        return [cast(str, cast(UserMessage, message).content) for message in view.messages]

    def test_summary_replaces_prefix_and_keeps_first_kept(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_event(compaction_event(entries[2].id, "前面聊了 m1 m2"))

        view = SessionView.from_events(store.events())
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages],
            ["(previous conversation summary)\n前面聊了 m1 m2", "m3", "m4"],
        )
        self.assertFalse(view.busy)

    def test_summary_with_checkpoint_rebuilds_system_head(self) -> None:
        store = self.store()
        store.append_message(SystemMessage(content="旧提示", timestamp=0))
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 4)
        ]
        checkpoint = SystemMessage(content="", timestamp=0, sections={"preamble": "压缩时的提示"})
        store.append_event(compaction_event(entries[1].id, "摘要", system_message=checkpoint))

        view = SessionView.from_events(store.events())
        head = cast(SystemMessage, view.messages[0])
        self.assertEqual(head.sections, {"preamble": "压缩时的提示"})
        self.assertNotIn("旧提示", head.content)

    def test_summary_retreats_so_tool_pair_is_not_split(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="问", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[ToolCall(id="c1", name="read", arguments={"path": "a.txt"})],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        result = store.append_message(
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="alpha")],
                is_error=False,
                timestamp=3,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=4,
            )
        )
        # 压缩区间原本落在调用与结果之间, 投影回退到调用消息之前.
        store.append_event(compaction_event(result.id, "摘要"))

        messages = SessionView.from_events(store.events()).messages
        self.assertEqual(
            cast(UserMessage, messages[0]).content,
            "(previous conversation summary)\n摘要",
        )
        call = cast(AssistantMessage, messages[1])
        self.assertTrue(
            any(isinstance(block, ToolCall) and block.id == "c1" for block in call.content)
        )
        self.assertEqual(cast(ToolResultMessage, messages[2]).tool_call_id, "c1")

    def test_multiple_compactions_keep_only_latest_summary(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_event(compaction_event(entries[2].id, "旧摘要"))
        last = store.append_message(UserMessage(content="m5", timestamp=5))
        store.append_event(compaction_event(last.id, "新摘要"))

        contents = self.contents(store)
        self.assertEqual(contents, ["(previous conversation summary)\n新摘要", "m5"])

    def test_replace_then_summary_does_not_duplicate_summary(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_event(
            replace_event("user/message", 1, 2, UserMessage(content="阶段 2 摘要", timestamp=9))
        )
        store.append_event(compaction_event(entries[2].id, "压缩摘要"))

        contents = self.contents(store)
        self.assertEqual(contents, ["(previous conversation summary)\n压缩摘要", "m3", "m4"])
        self.assertNotIn("阶段 2 摘要", contents)

    def test_replace_after_summary_replaces_kept_region(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_event(compaction_event(entries[2].id, "摘要"))
        store.append_event(
            replace_event("user/message", 3, 3, UserMessage(content="改写", timestamp=9))
        )

        self.assertEqual(
            self.contents(store),
            ["(previous conversation summary)\n摘要", "改写", "m4"],
        )

    def test_unclosed_start_marks_busy_and_keeps_following_event(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="m1", timestamp=1))
        start = store.append_event(transaction_event("compaction/start"))
        store.append_event(
            surface_event(
                "user/message",
                99,
                UserMessage(content="后续", timestamp=9),
                parent_id=start.id,
            )
        )

        view = SessionView.from_events(store.events())
        self.assertTrue(view.busy)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages],
            ["m1", "后续"],
        )

    def test_start_then_end_clears_busy(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="m1", timestamp=1))
        start = store.append_event(transaction_event("compaction/start"))
        end = store.append_event(transaction_event("compaction/end", parent_id=start.id))
        store.append_event(
            surface_event(
                "user/message",
                99,
                UserMessage(content="后续", timestamp=9),
                parent_id=end.id,
            )
        )

        view = SessionView.from_events(store.events())
        self.assertFalse(view.busy)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages],
            ["m1", "后续"],
        )

    def projection_state(self, store: SessionStore) -> tuple[SurfaceProjection, SurfaceState]:
        projection = SurfaceProjection()
        state = projection.initial()
        for event in store.events():
            state = projection.apply(state, event)
        return projection, state

    def test_summary_without_seq_is_rejected(self) -> None:
        store = self.store()
        entry = store.append_message(UserMessage(content="m1", timestamp=1))
        projection, state = self.projection_state(store)
        bad = Event(
            type="compaction/summary",
            seq=None,
            at="t",
            payload={"summary": "摘要", "first_kept_entry_id": entry.id},
            id="bad",
            parent_id=None,
        )
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(state, bad)
        self.assertIn("seq", str(caught.exception))

    def test_summary_without_summary_payload_is_rejected(self) -> None:
        store = self.store()
        entry = store.append_message(UserMessage(content="m1", timestamp=1))
        projection, state = self.projection_state(store)
        bad = Event(
            type="compaction/summary",
            seq=99,
            at="t",
            payload={"first_kept_entry_id": entry.id},
            id="bad",
            parent_id=None,
        )
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(state, bad)
        self.assertIn("summary", str(caught.exception))

    def test_summary_without_first_kept_is_rejected(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="m1", timestamp=1))
        projection, state = self.projection_state(store)
        bad = Event(
            type="compaction/summary",
            seq=99,
            at="t",
            payload={"summary": "摘要"},
            id="bad",
            parent_id=None,
        )
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(state, bad)
        self.assertIn("first_kept_entry_id", str(caught.exception))

    def test_summary_with_missing_first_kept_entry_is_rejected(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="m1", timestamp=1))
        store.append_event(compaction_event("missing", "摘要"))
        with self.assertRaises(ProjectionError) as caught:
            SessionView.from_events(store.events())
        self.assertIn("不存在的条目", str(caught.exception))

    def test_summary_with_bad_system_message_is_rejected(self) -> None:
        store = self.store()
        entry = store.append_message(UserMessage(content="m1", timestamp=1))
        projection, state = self.projection_state(store)
        bad: dict[str, JsonValue] = {"role": "system", "content": 12, "timestamp": 1}
        event = Event(
            type="compaction/summary",
            seq=99,
            at="t",
            payload={
                "summary": "摘要",
                "first_kept_entry_id": entry.id,
                "system_message": bad,
            },
            id="bad",
            parent_id=None,
        )
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(state, event)
        self.assertIn("system_message", str(caught.exception))

    def test_summary_with_non_object_system_message_is_rejected(self) -> None:
        store = self.store()
        entry = store.append_message(UserMessage(content="m1", timestamp=1))
        projection, state = self.projection_state(store)
        event = Event(
            type="compaction/summary",
            seq=99,
            at="t",
            payload={
                "summary": "摘要",
                "first_kept_entry_id": entry.id,
                "system_message": "坏",
            },
            id="bad",
            parent_id=None,
        )
        with self.assertRaises(ProjectionError) as caught:
            projection.apply(state, event)
        self.assertIn("system_message", str(caught.exception))


class GoldenSessionViewTest(unittest.TestCase):
    def test_compaction_plain_text_matches_legacy(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_compaction(
            summary="前面聊了 m1 m2",
            first_kept_entry_id=entries[2].id,
            tokens_before=120,
        )

        view = self.assert_golden(store)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages],
            ["(previous conversation summary)\n前面聊了 m1 m2", "m3", "m4"],
        )

    def test_compaction_with_system_checkpoint_matches_legacy(self) -> None:
        store = self.store()
        store.append_message(
            SystemMessage(content="系统提示", timestamp=0, sections={"preamble": "旧"})
        )
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 4)
        ]
        checkpoint = SystemMessage(content="", timestamp=9, sections={"preamble": "压缩时"})
        store.append_compaction(
            summary="摘要",
            first_kept_entry_id=entries[1].id,
            tokens_before=80,
            system_message=checkpoint,
        )

        view = self.assert_golden(store)
        head = cast(SystemMessage, view.messages[0])
        self.assertEqual(head.sections, {"preamble": "压缩时"})

    def test_compaction_tool_call_matches_legacy(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="读一下", timestamp=1))
        call = store.append_message(
            AssistantMessage(
                content=[ToolCall(id="c1", name="read", arguments={"path": "a.txt"})],
                provider="p",
                model="m",
                usage=Usage(input=10, output=5),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="alpha")],
                is_error=False,
                timestamp=3,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="读完")],
                provider="p",
                model="m",
                usage=Usage(output=2),
                stop_reason="stop",
                timestamp=4,
            )
        )
        store.append_compaction(
            summary="前面只留了调用",
            first_kept_entry_id=call.id,
            tokens_before=60,
        )

        view = self.assert_golden(store)
        assistant = cast(AssistantMessage, view.messages[1])
        self.assertTrue(
            any(isinstance(block, ToolCall) and block.id == "c1" for block in assistant.content)
        )
        self.assertEqual(cast(ToolResultMessage, view.messages[2]).tool_call_id, "c1")

    def test_multiple_compactions_match_legacy(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_compaction(
            summary="旧摘要", first_kept_entry_id=entries[2].id, tokens_before=100
        )
        last = store.append_message(UserMessage(content="m5", timestamp=5))
        store.append_compaction(summary="新摘要", first_kept_entry_id=last.id, tokens_before=40)

        view = self.assert_golden(store)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages],
            ["(previous conversation summary)\n新摘要", "m5"],
        )

    def test_context_edit_matches_legacy(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="旧内容", timestamp=1))
        second = store.append_message(UserMessage(content="要删掉", timestamp=2))
        store.append_context_edit(first.id, {"content": "新内容"})
        store.append_context_edit(second.id, None)

        view = self.assert_golden(store)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages], ["新内容"]
        )

    def test_user_context_edit_source_text_matches_legacy(self) -> None:
        store = self.store()
        first = store.append_message(
            UserMessage(content="旧内容", source_text="旧原文", timestamp=1)
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="要删掉")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.edit_user_message(first.id, [TextContent(text="新内容")], source_text="新原文")

        view = self.assert_golden(store)
        edited = cast(UserMessage, view.messages[0])
        self.assertEqual(edited.source_text, "新原文")
        self.assertEqual(edited.content, [TextContent(text="新内容")])
        self.assertEqual(len(view.messages), 1)

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def assert_golden(self, store: SessionStore) -> SessionView:
        legacy = store.legacy_context()
        view = SessionView.from_events(store.events())
        self.assertEqual(len(view.messages), len(legacy.messages))
        for projected, expected in zip(view.messages, legacy.messages, strict=True):
            self.assertEqual(projected, expected)
        self.assertIsNone(view.header)
        self.assertEqual(view.labels, {})
        self.assertEqual(view.usage, [])
        return view

    def test_empty_log_matches_legacy(self) -> None:
        store = self.store()
        self.assertEqual(SessionView.from_events(store.events()).messages, [])
        self.assert_golden(store)

    def test_plain_text_replay_matches_legacy(self) -> None:
        store = self.store()
        store.append_message(
            SystemMessage(content="系统提示", timestamp=0, sections={"preamble": "开场"})
        )
        store.append_message(UserMessage(content="你好", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="回答")],
                provider="p",
                model="m",
                usage=Usage(input=10, output=5, total_tokens=15),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.append_message(UserMessage(content="再见", timestamp=3))

        view = self.assert_golden(store)
        head = cast(SystemMessage, view.messages[0])
        self.assertEqual(head.content, "系统提示")
        self.assertEqual(head.sections, {"preamble": "开场"})
        self.assertEqual(cast(UserMessage, view.messages[1]).content, "你好")

    def test_tool_call_and_result_match_legacy(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="读一下", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[
                    TextContent(text="我读"),
                    ToolCall(id="c1", name="read", arguments={"path": "a.txt"}),
                ],
                provider="p",
                model="m",
                usage=Usage(input=10, output=5),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="alpha")],
                is_error=False,
                timestamp=3,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="读完")],
                provider="p",
                model="m",
                usage=Usage(output=2),
                stop_reason="stop",
                timestamp=4,
            )
        )

        view = self.assert_golden(store)
        assistant = cast(AssistantMessage, view.messages[1])
        self.assertEqual(assistant.usage, Usage(input=10, output=5))
        self.assertEqual(assistant.timestamp, 2)
        result = cast(ToolResultMessage, view.messages[2])
        self.assertEqual(result.tool_call_id, "c1")
        self.assertEqual(result.content, [TextContent(text="alpha")])

    def test_system_section_patches_match_legacy(self) -> None:
        store = self.store()
        store.append_message(
            SystemMessage(
                content="base",
                timestamp=0,
                sections={"preamble": "一", "rules": "旧规则"},
            )
        )
        store.append_message(UserMessage(content="问", timestamp=1))
        store.append_message(
            SystemMessage(
                content="追加",
                timestamp=2,
                sections={"preamble": None, "rules": "新规则"},
                tools_added=[read_tool()],
            )
        )
        store.append_message(SystemMessage(content="", timestamp=3, tools_removed=["read"]))

        view = self.assert_golden(store)
        head = cast(SystemMessage, view.messages[0])
        self.assertEqual(head.content, "base\n\n追加")
        self.assertEqual(head.sections, {"rules": "新规则"})
        self.assertIsNone(head.tools_added)
        self.assertEqual(cast(UserMessage, view.messages[1]).content, "问")

    def test_branch_checkout_matches_legacy(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        store.append_message(UserMessage(content="b", timestamp=2))
        store.checkout(first.id)
        store.append_message(UserMessage(content="c", timestamp=3))

        view = self.assert_golden(store)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages], ["a", "c"]
        )

    def test_unknown_event_in_session_is_skipped(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_event(
            Event(
                type="future/thing",
                seq=None,
                at="",
                payload={"kept": {"a": 1}},
                id="",
                parent_id=None,
            )
        )
        store.append_message(UserMessage(content="三", timestamp=3))

        view = self.assert_golden(store)
        self.assertEqual(
            [cast(UserMessage, message).content for message in view.messages], ["一", "三"]
        )


if __name__ == "__main__":
    unittest.main()
