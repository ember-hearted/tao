"""事件日志 v4 自检。

覆盖: 信封往返、11 种条目产生的事件类型、seq 单调、v3 旧行迁移、
新旧回放逐条相等、未知 type 保留并跳过、坏行报错带行号、表面操作往返。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from ai.message import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_to_dict,
)
from ai.tool import JsonSchemaObject, ToolDeclaration
from runtime.entry import (
    CURRENT_SESSION_VERSION,
    ENTRY_KINDS,
    EVENT_TYPES,
    Append,
    Event,
    MessageEntry,
    ModelChangeEntry,
    Replace,
    SessionEntry,
    UsageEntry,
    entry_to_dict,
    event_to_entry,
)
from runtime.session import SessionError, SessionStore


def read_tool() -> ToolDeclaration:
    properties: dict[str, JsonValue] = {"path": {"type": "string"}}
    return ToolDeclaration(
        name="read",
        description="读文件",
        parameters=JsonSchemaObject(properties=properties),
    )


def write_v4_file(path: Path, *events: dict[str, JsonValue]) -> None:
    header = {
        "kind": "header",
        "version": CURRENT_SESSION_VERSION,
        "id": "h",
        "at": "2026-12-09T00:00:00Z",
        "cwd": "C:/repo",
    }
    lines = [json.dumps(header), *[json.dumps(event) for event in events]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class EventEnvelopeTest(unittest.TestCase):
    def test_event_envelope_round_trip(self) -> None:
        message = UserMessage(content="你好", timestamp=1)
        event = Event(
            type="user/message",
            seq=3,
            at="2026-12-09T00:00:00Z",
            payload={"message": message_to_dict(message)},
            id="e1",
            parent_id="e0",
            surface_op=Replace(start_seq=1, end_seq=2),
        )
        data = event.to_dict()
        self.assertEqual(data["type"], "user/message")
        self.assertEqual(data["seq"], 3)
        self.assertEqual(data["surface_op"], {"kind": "replace", "start_seq": 1, "end_seq": 2})
        back = Event.from_dict(cast(dict[str, JsonValue], json.loads(json.dumps(data))))
        self.assertEqual(back, event)

        appended = Event(
            type="custom/message",
            seq=4,
            at="2026-12-09T00:00:00Z",
            payload={"custom_kind": "ext", "content": "x"},
            id="e2",
            parent_id="e1",
            surface_op=Append(),
        )
        self.assertEqual(
            Event.from_dict(cast(dict[str, JsonValue], json.loads(json.dumps(appended.to_dict())))),
            appended,
        )

    def test_unknown_surface_op_reports_line_number(self) -> None:
        data: dict[str, JsonValue] = {
            "type": "user/message",
            "seq": 1,
            "at": "t",
            "id": "e",
            "parent_id": None,
            "payload": {},
            "surface_op": {"kind": "bogus"},
        }
        with self.assertRaises(ValueError) as caught:
            Event.from_dict(data, lineno=7)
        self.assertIn("7", str(caught.exception))
        self.assertIn("bogus", str(caught.exception))


class EventLogStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def legacy_store(self, name: str) -> SessionStore:
        return SessionStore(self.root / name, cwd="C:/repo")

    def test_every_entry_kind_round_trips_through_events(self) -> None:
        store = self.store()
        written: list[SessionEntry] = []
        written.append(
            store.append_message(
                SystemMessage(
                    content="系统提示",
                    timestamp=0,
                    sections={"preamble": "开场", "rules": None},
                    tools_added=[read_tool()],
                    tools_removed=["old"],
                )
            )
        )
        written.append(
            store.append_message(
                UserMessage(
                    content=[
                        TextContent(text="看图"),
                        ImageContent(data="QUJD", mime_type="image/png"),
                    ],
                    timestamp=1,
                )
            )
        )
        written.append(
            store.append_message(
                AssistantMessage(
                    content=[
                        TextContent(text="我读一下"),
                        ToolCall(id="c1", name="read", arguments={"path": "a.txt"}),
                    ],
                    provider="prov",
                    model="model-1",
                    usage=Usage(input=10, output=5),
                    stop_reason="toolUse",
                    timestamp=2,
                )
            )
        )
        written.append(
            store.append_message(
                ToolResultMessage(
                    tool_call_id="c1",
                    tool_name="read",
                    content=[TextContent(text="alpha")],
                    is_error=False,
                    timestamp=3,
                )
            )
        )
        written.append(store.append_model_change("prov", "model-2", thinking_level="high"))
        written.append(store.append_thinking_level_change("low"))
        written.append(
            store.append_usage("turn", "prov", "model-2", Usage(input=1, output=2), note="备注")
        )
        written.append(
            store.append_compaction(
                summary="摘要",
                first_kept_entry_id=written[0].id,
                tokens_before=120,
                usage=Usage(input=3),
                from_hook=True,
                system_message=SystemMessage(content="检查点", timestamp=9),
            )
        )
        written.append(
            store.append_branch_summary(
                from_id=written[1].id, summary="旧分支", details={"reason": "换路"}
            )
        )
        written.append(store.append_custom("ext", {"state": 1}))
        written.append(
            store.append_custom_message("ext", "扩展消息", details={"k": "v"}, display=True)
        )
        written.append(store.append_context_edit(written[1].id, {"content": "替换后的内容"}))
        written.append(store.add_label(written[0].id, "起点"))
        written.append(store.set_session_info("会话名称"))

        reopened = self.store()
        entries = reopened.entries()
        events = reopened.events()
        self.assertEqual({entry.kind for entry in entries}, set(ENTRY_KINDS))
        self.assertEqual(entries, written)
        self.assertEqual(len(events), len(written))
        self.assertEqual([event.seq for event in events], list(range(1, len(events) + 1)))
        self.assertEqual([event.id for event in events], [entry.id for entry in entries])
        self.assertEqual(
            [event.parent_id for event in events], [entry.parent_id for entry in entries]
        )
        expected_types = {
            "system/message",
            "user/message",
            "assistant/message",
            "tool/result",
            "model/selection",
            "model/thinking",
            "usage/record",
            "compaction/summary",
            "branch/summary",
            "custom/message",
            "context/edit",
            "label",
            "session/info",
        }
        self.assertEqual({event.type for event in events}, expected_types)
        self.assertTrue({event.type for event in events} <= set(EVENT_TYPES))
        for event, entry in zip(events, entries, strict=True):
            self.assertEqual(event_to_entry(event), entry)

    def test_append_event_keeps_envelope_and_assigns_seq(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="一", timestamp=1))
        event = Event(
            type="user/message",
            seq=None,
            at="",
            payload={"message": message_to_dict(UserMessage(content="二", timestamp=2))},
            id="manual",
            parent_id=first.id,
            surface_op=Replace(start_seq=1, end_seq=1),
        )
        stored = store.append_event(event)
        self.assertEqual(stored.seq, 2)
        self.assertEqual(stored.id, "manual")
        self.assertEqual(stored.parent_id, first.id)
        self.assertTrue(stored.at.endswith("Z"))
        self.assertEqual(stored.surface_op, Replace(start_seq=1, end_seq=1))
        self.assertEqual(store.events(), [*store.events()[:1], stored])
        reopened = self.store()
        self.assertEqual(reopened.events(), store.events())
        self.assertEqual(reopened.events()[-1].surface_op, Replace(start_seq=1, end_seq=1))
        self.assertEqual([message.content for message in reopened.messages()], ["一", "二"])

    def test_seq_is_monotonic_across_stores(self) -> None:
        first = self.store()
        second = self.store()
        self.assertEqual(first.entries(), [])
        self.assertEqual(second.entries(), [])
        first.append_message(UserMessage(content="一", timestamp=1))
        second.append_message(UserMessage(content="二", timestamp=2))
        first.append_message(UserMessage(content="三", timestamp=3))
        reopened = self.store()
        self.assertEqual([event.seq for event in reopened.events()], [1, 2, 3])
        self.assertEqual(len(reopened.entries()), 3)

    def test_v3_rows_migrate_to_events_and_replay_equal(self) -> None:
        first = MessageEntry(
            id="m1", parent_id=None, at="t1", message=UserMessage(content="旧", timestamp=1)
        )
        change = ModelChangeEntry(
            id="m2", parent_id="m1", at="t2", provider="prov", model_id="model-1"
        )
        usage = UsageEntry(
            id="m3",
            parent_id="m2",
            at="t3",
            usage_kind="turn",
            provider="prov",
            model="model-1",
            usage=Usage(input=1, output=2),
        )
        header: dict[str, JsonValue] = {
            "kind": "header",
            "version": 3,
            "id": "h",
            "at": "2026-12-08T00:00:00Z",
            "cwd": "C:/repo",
        }
        self.path.write_text(
            "\n".join(
                json.dumps(line)
                for line in (
                    header,
                    entry_to_dict(first),
                    entry_to_dict(change),
                    entry_to_dict(usage),
                )
            )
            + "\n",
            encoding="utf-8",
        )

        store = self.store()
        loaded_header = store.header
        assert loaded_header is not None
        self.assertEqual(loaded_header.version, 3)
        self.assertEqual(store.entries(), [first, change, usage])
        events = store.events()
        self.assertEqual(
            [event.type for event in events],
            ["user/message", "model/selection", "usage/record"],
        )
        self.assertEqual([event.seq for event in events], [1, 2, 3])
        for event, entry in zip(events, [first, change, usage], strict=True):
            self.assertEqual(event_to_entry(event), entry)
        self.assertEqual([message.content for message in store.messages()], ["旧"])

        added = store.append_message(UserMessage(content="新", timestamp=4))
        appended = cast("dict[str, object]", json.loads(self.path.read_text().splitlines()[-1]))
        self.assertEqual(appended["type"], "user/message")
        self.assertEqual(appended["seq"], 4)
        self.assertEqual(appended["parent_id"], "m3")
        self.assertEqual(added.parent_id, "m3")

        reopened = self.store()
        self.assertEqual([event.seq for event in reopened.events()], [1, 2, 3, 4])
        self.assertEqual([message.content for message in reopened.messages()], ["旧", "新"])

    def test_v3_and_v4_replay_are_equal(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        store.append_model_change("prov", "model-1")
        entries = store.entries()
        messages = store.messages()

        v3_header: dict[str, JsonValue] = {
            "kind": "header",
            "version": 3,
            "id": "legacy",
            "at": "2026-12-08T00:00:00Z",
            "cwd": "C:/repo",
        }
        legacy_path = self.root / "legacy.jsonl"
        legacy_path.write_text(
            "\n".join(
                json.dumps(line)
                for line in (v3_header, *[entry_to_dict(entry) for entry in entries])
            )
            + "\n",
            encoding="utf-8",
        )
        legacy = SessionStore(legacy_path, cwd="C:/repo")
        self.assertEqual(legacy.entries(), entries)
        self.assertEqual(legacy.messages(), messages)
        self.assertEqual(legacy.legacy_context().entries, entries)
        self.assertEqual(
            [event.type for event in legacy.events()],
            ["user/message", "user/message", "model/selection"],
        )

        replayed = [event_to_entry(event) for event in store.events()]
        self.assertEqual(replayed, entries)
        self.assertEqual([event.seq for event in store.events()], [1, 2, 3])

    def test_unknown_type_is_preserved_and_skipped(self) -> None:
        known = Event(
            type="user/message",
            seq=1,
            at="t1",
            payload={"message": message_to_dict(UserMessage(content="已知", timestamp=1))},
            id="k1",
            parent_id=None,
        )
        unknown: dict[str, JsonValue] = {
            "type": "future/thing",
            "seq": 2,
            "at": "t2",
            "id": "u1",
            "parent_id": "k1",
            "payload": {"kept": {"a": 1}},
        }
        declared_but_unmapped: dict[str, JsonValue] = {
            "type": "compaction/start",
            "seq": 3,
            "at": "t3",
            "id": "u2",
            "parent_id": "k1",
            "payload": {"kept": [1, 2]},
        }
        write_v4_file(self.path, known.to_dict(), unknown, declared_but_unmapped)

        store = self.store()
        events = store.events()
        self.assertEqual(len(events), 3)
        self.assertEqual(events[1].type, "future/thing")
        self.assertEqual(events[1].payload, {"kept": {"a": 1}})
        self.assertEqual(events[2].type, "compaction/start")
        self.assertEqual([event.seq for event in events], [1, 2, 3])
        self.assertEqual(len(store.entries()), 1)
        self.assertEqual([message.content for message in store.messages()], ["已知"])

        stored = store.append_event(
            Event(
                type="future/thing",
                seq=None,
                at="t4",
                payload={"kept": True},
                id="u3",
                parent_id="k1",
            )
        )
        self.assertIsNone(event_to_entry(stored))
        self.assertEqual(store.leaf, "k1")
        reopened = self.store()
        self.assertEqual(reopened.events()[-1], stored)
        self.assertEqual(len(reopened.entries()), 1)

    def test_bad_event_row_reports_line_number(self) -> None:
        broken: dict[str, JsonValue] = {
            "type": "user/message",
            "seq": 2,
            "at": "t",
            "id": "e",
            "parent_id": None,
        }
        write_v4_file(self.path, broken)
        with self.assertRaises(SessionError) as caught:
            self.store().events()
        message = str(caught.exception)
        self.assertIn("第 2 行", message)
        self.assertIn("payload", message)


if __name__ == "__main__":
    unittest.main()
