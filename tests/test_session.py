"""b4 会话层自检。

覆盖: 11 种条目往返、v1/v2 迁移、fsync 后重启可读、同文件并发追加不交错、
段补丁与工具增删回放、压缩检查点、context_edit、fork/clone/tree/labels、
损坏行报错带行号, 以及真正跨进程的续跑。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.entry import (
    ENTRY_KINDS,
    ContextEditEntry,
    CustomEntry,
    Event,
    ModelChangeEntry,
    Replace,
    SessionEntry,
)
from agent.projection import SessionView
from agent.session import (
    MessageEntry,
    SessionError,
    SessionStore,
    StaleHistoryCursor,
    new_session_id,
    session_id_from_path,
)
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


def read_tool() -> ToolDeclaration:
    properties: dict[str, JsonValue] = {"path": {"type": "string"}}
    return ToolDeclaration(
        name="read",
        description="读文件",
        parameters=JsonSchemaObject(properties=properties),
    )


class SessionStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def test_all_entry_kinds_round_trip(self) -> None:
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
                        TextContent(text="看这张图"),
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
                    usage=Usage(input=10, output=5, cache_read=3, cache_write=1, total_tokens=19),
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
                    content=[
                        TextContent(text="alpha"),
                        ImageContent(data="REVG", mime_type="image/png"),
                    ],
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

        self.assertEqual({entry.kind for entry in written}, set(ENTRY_KINDS))
        self.assertEqual(self.store().entries(), written)
        header = self.store().header
        self.assertIsNotNone(header)
        assert header is not None
        self.assertEqual(header.version, 4)

    def test_generic_append_entry_fills_base_fields(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        custom = store.append_entry(
            CustomEntry(id="", parent_id=None, at="", custom_kind="ext", data={"x": 1})
        )
        self.assertNotEqual(custom.id, "")
        self.assertEqual(custom.parent_id, first.id)
        self.assertTrue(custom.at.endswith("Z"))
        self.assertEqual(len(custom.id), 8)

    def test_header_is_first_line_with_version_4(self) -> None:
        self.store().append_message(UserMessage(content="hi", timestamp=1))
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        header = cast("dict[str, object]", json.loads(lines[0]))
        self.assertEqual(header["kind"], "header")
        self.assertEqual(header["version"], 4)
        self.assertEqual(header["cwd"], "C:/repo")
        event = cast("dict[str, object]", json.loads(lines[1]))
        self.assertEqual(event["type"], "user/message")
        self.assertEqual(event["seq"], 1)
        self.assertIsNone(event["parent_id"])
        payload = cast("dict[str, object]", event["payload"])
        message = cast("dict[str, object]", payload["message"])
        self.assertEqual(message["role"], "user")
        self.assertEqual(len(cast(str, event["id"])), 8)

    def test_v1_migration_fills_tree_fields_deterministically(self) -> None:
        header_at = "2026-12-08T00:00:00Z"
        header = {
            "kind": "header",
            "id": "h1",
            "at": header_at,
            "cwd": "C:/repo",
        }
        first = {
            "kind": "message",
            "message": message_to_dict(UserMessage(content="一", timestamp=1)),
        }
        second = {
            "kind": "message",
            "message": message_to_dict(UserMessage(content="二", timestamp=2)),
        }
        self.path.write_text(
            "\n".join(json.dumps(line) for line in (header, first, second)) + "\n",
            encoding="utf-8",
        )

        store = self.store()
        entries = store.entries()
        self.assertEqual([entry.id for entry in entries], ["v1-2", "v1-3"])
        self.assertEqual([entry.parent_id for entry in entries], [None, "v1-2"])
        self.assertEqual([entry.at for entry in entries], [header_at, header_at])
        self.assertEqual([message.content for message in store.messages()], ["一", "二"])
        loaded_header = store.header
        assert loaded_header is not None
        self.assertEqual(loaded_header.version, 1)

        store.append_message(UserMessage(content="三", timestamp=3))
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertIsNone(cast("dict[str, object]", json.loads(lines[0])).get("version"))
        appended = cast("dict[str, object]", json.loads(lines[-1]))
        self.assertEqual(appended["type"], "user/message")
        self.assertEqual(appended["seq"], 3)
        self.assertEqual(appended["parent_id"], "v1-3")

        reopened = self.store()
        self.assertEqual([message.content for message in reopened.messages()], ["一", "二", "三"])

    def test_v2_reads_legacy_model_key_and_appends_v3_entries(self) -> None:
        header = {
            "kind": "header",
            "version": 2,
            "id": "h2",
            "at": "2026-12-08T00:00:00Z",
            "cwd": "C:/repo",
        }
        first = {
            "kind": "message",
            "id": "a",
            "parent_id": None,
            "at": "t1",
            "message": message_to_dict(UserMessage(content="旧", timestamp=1)),
        }
        change = {
            "kind": "model_change",
            "id": "b",
            "parent_id": "a",
            "at": "t2",
            "provider": "prov",
            "model": "legacy-model",
        }
        self.path.write_text(
            "\n".join(json.dumps(line) for line in (header, first, change)) + "\n",
            encoding="utf-8",
        )

        store = self.store()
        entries = store.entries()
        self.assertIsInstance(entries[1], ModelChangeEntry)
        model_entry = cast(ModelChangeEntry, entries[1])
        self.assertEqual(model_entry.model_id, "legacy-model")
        self.assertEqual(store.last_model(), ("prov", "legacy-model"))

        store.append_usage("turn", "prov", "legacy-model", Usage(input=4, output=2))
        reopened = self.store()
        loaded_header = reopened.header
        assert loaded_header is not None
        self.assertEqual(loaded_header.version, 2)
        self.assertEqual(len(reopened.entries()), 3)

    def test_fsync_then_restart_reads_everything(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        self.assertTrue(self.path.read_bytes().endswith(b"\n"))

        reopened = self.store()
        self.assertEqual([message.content for message in reopened.messages()], ["一", "二"])

    def test_concurrent_appends_do_not_interleave(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="start", timestamp=0))
        writers = [self.store() for _ in range(6)]
        for writer in writers:
            self.assertEqual(len(writer.entries()), 1)
        errors: list[BaseException] = []

        def worker(writer: SessionStore, index: int) -> None:
            try:
                for step in range(10):
                    writer.append_message(
                        UserMessage(content=f"{index}-{step}-" + "x" * 40, timestamp=step)
                    )
            except BaseException as error:  # 线程里的异常要带回主线程断言
                errors.append(error)

        threads = [
            threading.Thread(target=worker, args=(writer, index))
            for index, writer in enumerate(writers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1 + 1 + 60)
        for line in lines:
            json.loads(line)
        reopened = self.store()
        self.assertEqual(len(reopened.entries()), 61)

    def test_system_section_patches_and_tool_changes_are_replayed(self) -> None:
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

        messages = self.store().messages()
        self.assertIsInstance(messages[0], SystemMessage)
        head = cast(SystemMessage, messages[0])
        self.assertEqual(head.content, "base\n\n追加")
        self.assertEqual(head.sections, {"rules": "新规则"})
        self.assertIsNone(head.tools_added)
        self.assertEqual([message.content for message in messages[1:]], ["问"])

    def test_compaction_replays_system_message_then_summary(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        checkpoint = SystemMessage(
            content="检查点提示",
            timestamp=9,
            sections={"preamble": "压缩时的提示"},
            tools_added=[read_tool()],
        )
        store.append_compaction(
            summary="前面聊了 m1 m2",
            first_kept_entry_id=entries[2].id,
            tokens_before=120,
            system_message=checkpoint,
        )

        messages = self.store().messages()
        self.assertEqual(len(messages), 4)
        self.assertIsInstance(messages[0], SystemMessage)
        head = cast(SystemMessage, messages[0])
        self.assertEqual(head.content, "检查点提示")
        self.assertEqual(head.sections, {"preamble": "压缩时的提示"})
        self.assertEqual(len(head.tools_added or []), 1)
        self.assertEqual(
            cast(UserMessage, messages[1]).content,
            "(previous conversation summary)\n前面聊了 m1 m2",
        )
        tail = [cast(UserMessage, message).content for message in messages[2:]]
        self.assertEqual(tail, ["m3", "m4"])
        self.assertEqual(len(store.branch()), 5)

    def test_only_latest_compaction_contributes_to_context(self) -> None:
        store = self.store()
        entries = [
            store.append_message(UserMessage(content=f"m{index}", timestamp=index))
            for index in range(1, 5)
        ]
        store.append_compaction(
            summary="旧摘要", first_kept_entry_id=entries[2].id, tokens_before=10
        )
        store.append_message(UserMessage(content="m5", timestamp=5))
        store.append_compaction(
            summary="新摘要", first_kept_entry_id=entries[3].id, tokens_before=20
        )

        messages = store.messages()
        self.assertIsInstance(messages[0], UserMessage)
        self.assertEqual(
            cast(UserMessage, messages[0]).content,
            "(previous conversation summary)\n新摘要",
        )
        self.assertEqual(
            [cast(UserMessage, message).content for message in messages[1:]], ["m4", "m5"]
        )

    def test_context_edit_replaces_and_deletes(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="旧内容", timestamp=1))
        second = store.append_message(UserMessage(content="要删掉", timestamp=2))
        store.append_context_edit(first.id, {"content": "新内容"})
        store.append_context_edit(second.id, None)

        messages = self.store().messages()
        self.assertEqual([cast(UserMessage, message).content for message in messages], ["新内容"])

    def test_edit_user_message_replaces_in_place_and_drops_tail(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="旧问题", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="旧回答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.append_message(UserMessage(content="追问", timestamp=3))
        store.append_message(UserMessage(content="注入通知", timestamp=4, settings_notice=True))

        edits = store.edit_user_message(first.id, "新问题", source_text="新原文")
        self.assertEqual(edits[0].target_id, first.id)
        self.assertEqual(edits[0].replacement, {"content": "新问题", "source_text": "新原文"})
        self.assertEqual(len(edits), 4)

        reloaded = self.store()
        view = reloaded.history()
        self.assertEqual(view.message_ids, [first.id])
        message = view.messages[0]
        self.assertIsInstance(message, UserMessage)
        self.assertEqual(cast(UserMessage, message).content, "新问题")
        self.assertEqual(cast(UserMessage, message).source_text, "新原文")
        self.assertEqual(
            [cast(UserMessage, item).content for item in reloaded.messages()], ["新问题"]
        )
        # 旧行仍在日志里, 只是不再进入上下文与历史.
        self.assertIn(
            "旧回答",
            json.dumps([entry.to_dict() for entry in reloaded.entries()], ensure_ascii=False),
        )

    def test_edit_user_message_rejects_ineligible_targets(self) -> None:
        store = self.store()
        notice = store.append_message(
            UserMessage(content="通知", timestamp=1, settings_notice=True)
        )
        store.append_message(UserMessage(content="问题", timestamp=2))
        reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="回答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=3,
            )
        )
        for target in (notice.id, reply.id, "missing"):
            with self.assertRaises(SessionError):
                store.edit_user_message(target, "新内容")
        compacted = SessionStore(self.root / "c.jsonl", cwd="C:/repo")
        old = compacted.append_message(UserMessage(content="更早的问题", timestamp=4))
        kept = compacted.append_message(UserMessage(content="保留的问题", timestamp=5))
        compacted.append_compaction(summary="旧摘要", first_kept_entry_id=kept.id, tokens_before=10)
        compacted.append_message(UserMessage(content="最新", timestamp=6))
        with self.assertRaises(SessionError):
            compacted.edit_user_message(old.id, "新内容")
        compacted.edit_user_message(kept.id, "改过的问题")
        self.assertEqual(
            [cast(UserMessage, item).content for item in compacted.messages()],
            ["(previous conversation summary)\n旧摘要", "改过的问题"],
        )

    def test_rewind_user_message_drops_target_and_tail(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="第一问", timestamp=1))
        first_reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="第一答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        second = store.append_message(UserMessage(content="第二问", timestamp=3))
        second_reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="第二答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=4,
            )
        )
        custom = store.append_custom_message("note", "自定义消息")
        system = store.append_message(SystemMessage(content="系统提示", timestamp=5))

        edits = store.rewind_user_message(second.id)
        self.assertEqual(
            [(edit.target_id, edit.replacement) for edit in edits],
            [(second.id, None), (second_reply.id, None), (custom.id, None)],
        )
        self.assertNotIn(system.id, [edit.target_id for edit in edits])

        reloaded = self.store()
        view = reloaded.history()
        self.assertIn(first.id, view.message_ids)
        self.assertIn(first_reply.id, view.message_ids)
        self.assertNotIn(second.id, view.message_ids)
        self.assertNotIn(second_reply.id, view.message_ids)
        self.assertEqual(
            [
                message.content
                for message in reloaded.messages()
                if isinstance(message, UserMessage)
            ],
            ["第一问"],
        )
        # 旧行仍留在日志里, 只追加 context_edit 墓碑.
        raw = self.path.read_text(encoding="utf-8")
        self.assertIn("第二问", raw)
        self.assertIn("第二答", raw)
        tombstones = [entry for entry in reloaded.entries() if isinstance(entry, ContextEditEntry)]
        self.assertEqual(len(tombstones), 3)
        self.assertTrue(all(entry.replacement is None for entry in tombstones))

    def test_rewind_user_message_rejects_ineligible_targets(self) -> None:
        store = self.store()
        notice = store.append_message(
            UserMessage(content="通知", timestamp=1, settings_notice=True)
        )
        injected = store.append_message(
            UserMessage(content="source=subagent name=x\n内部结果", timestamp=2)
        )
        store.append_message(UserMessage(content="问题", timestamp=3))
        reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="回答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=4,
            )
        )
        for target in (notice.id, injected.id, reply.id, "missing"):
            with self.assertRaises(SessionError):
                store.rewind_user_message(target)

    def test_rewind_user_message_respects_compaction_boundary(self) -> None:
        compacted = SessionStore(self.root / "c.jsonl", cwd="C:/repo")
        old = compacted.append_message(UserMessage(content="更早的问题", timestamp=4))
        kept = compacted.append_message(UserMessage(content="保留的问题", timestamp=5))
        kept_reply = compacted.append_message(
            AssistantMessage(
                content=[TextContent(text="保留的回答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=6,
            )
        )
        compacted.append_compaction(summary="旧摘要", first_kept_entry_id=kept.id, tokens_before=10)
        latest = compacted.append_message(UserMessage(content="最新", timestamp=7))

        with self.assertRaises(SessionError):
            compacted.rewind_user_message(old.id)
        edits = compacted.rewind_user_message(kept.id)
        self.assertEqual([edit.target_id for edit in edits], [kept.id, kept_reply.id, latest.id])
        self.assertEqual(
            [cast(UserMessage, item).content for item in compacted.messages()],
            ["(previous conversation summary)\n旧摘要"],
        )

    def test_fork_clone_tree_and_labels(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        second = store.append_message(UserMessage(content="b", timestamp=2))
        store.add_label(second.id, "检查点")
        store.set_session_info("会话一")

        self.assertEqual(store.labels(), {second.id: "检查点"})
        roots = store.tree()
        self.assertEqual(len(roots), 1)
        root = roots[0]
        self.assertEqual(root.entry.id, first.id)
        self.assertEqual([child.entry.id for child in root.children], [second.id])
        self.assertEqual(second.id, root.children[0].entry.id)
        self.assertEqual(root.children[0].label, "检查点")

        forked = store.fork(second.id)
        self.assertNotEqual(forked.path, store.path)
        self.assertTrue(forked.path.exists())
        self.assertEqual([entry.id for entry in forked.branch()], [first.id, second.id])
        self.assertEqual(forked.leaf, second.id)
        child = forked.append_message(UserMessage(content="新分支", timestamp=3))
        self.assertEqual(child.parent_id, second.id)
        self.assertEqual(len(store.entries()), 4)

        cloned = store.clone()
        self.assertNotEqual(cloned.path, forked.path)
        source_ids = [entry.id for entry in store.branch()]
        self.assertEqual([entry.id for entry in cloned.branch()], source_ids)
        self.assertEqual(cloned.leaf, store.leaf)
        self.assertEqual(cloned.labels(), store.labels())

    def test_branch_projection_is_root_to_leaf(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        second = store.append_message(UserMessage(content="b", timestamp=2))
        third = store.append_message(UserMessage(content="c", timestamp=3))
        self.assertEqual(store.branch(), [first, second, third])
        self.assertEqual(store.leaf, third.id)
        self.assertEqual(store.branch(second.id), [first, second])

    def test_checkout_creates_two_branches_in_one_file(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        second = store.append_message(UserMessage(content="b", timestamp=2))
        store.checkout(first.id)
        third = store.append_message(UserMessage(content="c", timestamp=3))

        self.assertEqual(third.parent_id, first.id)
        self.assertEqual([entry.id for entry in store.branch(second.id)], [first.id, second.id])
        self.assertEqual([entry.id for entry in store.branch(third.id)], [first.id, third.id])
        self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), 4)

    def test_last_model_from_branch(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        change = store.append_model_change("prov", "model-1")
        store.append_message(UserMessage(content="b", timestamp=2))
        self.assertEqual(change.provider, "prov")
        self.assertEqual(store.last_model(), ("prov", "model-1"))
        self.assertIsNone(store.last_model(first.id))

    def test_new_session_id_links_file_name_and_header(self) -> None:
        ident = new_session_id()
        self.assertRegex(ident, r"^[0-9a-f]{32}$")
        self.assertNotEqual(ident, new_session_id())

        path = self.root / f"20261210-143000-{ident}.jsonl"
        store = SessionStore(path, cwd="C:/repo")
        store.append_message(UserMessage(content="hi", timestamp=1))
        header = store.header
        assert header is not None
        self.assertEqual(header.id, ident)
        self.assertEqual(header.id, session_id_from_path(path))

    def test_old_file_name_keeps_a_random_session_id(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="hi", timestamp=1))
        header = store.header
        assert header is not None
        self.assertIsNone(session_id_from_path(self.path))
        self.assertRegex(header.id, r"^[0-9a-f]{32}$")

    def test_fork_and_child_paths_carry_their_own_session_id(self) -> None:
        store = self.store()
        first = store.append_message(UserMessage(content="a", timestamp=1))
        forked = store.fork(first.id)
        forked_header = forked.header
        assert forked_header is not None
        self.assertEqual(forked_header.id, session_id_from_path(forked.path))
        self.assertNotEqual(forked_header.id, store.header.id if store.header else "")

        child_path = store.child_path()
        self.assertEqual(session_id_from_path(child_path), child_path.stem)
        self.assertRegex(child_path.stem, r"^[0-9a-f]{32}$")

    def test_session_id_from_path_accepts_known_name_shapes(self) -> None:
        ident = "a" * 32
        for name in (
            f"20261210-143000-{ident}.jsonl",
            f"s.fork-{ident}.jsonl",
            f"s.scout-{ident}.jsonl",
            f"schedule-sch-1-20261210-143000-{ident}.jsonl",
            f"children/{ident}.jsonl",
            f"{ident}.jsonl",
        ):
            with self.subTest(name=name):
                self.assertEqual(session_id_from_path(name), ident)

    def test_session_id_from_path_rejects_names_without_tail_id(self) -> None:
        for name in (
            "20261210-143000.jsonl",
            "20261210-143000-1.jsonl",
            "renamed.jsonl",
            "s.jsonl",
            f"{'a' * 31}.jsonl",
            f"{'a' * 33}.jsonl",
        ):
            with self.subTest(name=name):
                self.assertIsNone(session_id_from_path(name))

    def test_history_pages_keep_whole_turns_and_tool_pairs(self) -> None:
        store = self.store()
        store.append_message(SystemMessage(content="系统提示", timestamp=0))
        users: list[MessageEntry] = []
        for turn in range(1, 4):
            users.append(store.append_message(UserMessage(content=f"第{turn}问", timestamp=turn)))
            call = ToolCall(id=f"call-{turn}", name="read", arguments={"path": "a.txt"})
            store.append_message(
                AssistantMessage(
                    content=[TextContent(text=f"第{turn}答"), call],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(),
                    stop_reason="toolUse",
                    timestamp=turn,
                )
            )
            store.append_message(
                ToolResultMessage(
                    tool_call_id=call.id,
                    tool_name="read",
                    content=[TextContent(text="内容")],
                    is_error=False,
                    timestamp=turn,
                )
            )
        full = store.history()
        first = store.history_page(limit=4)
        # 最近一轮有 3 条可见消息; 再加一轮会超过 limit, 所以只切最近一轮.
        visible = [m for m in first.view.messages if not isinstance(m, SystemMessage)]
        self.assertEqual(
            [type(m).__name__ for m in visible],
            ["UserMessage", "AssistantMessage", "ToolResultMessage"],
        )
        first_id = next(ident for ident in first.view.message_ids if ident is not None)
        self.assertEqual(first_id, users[2].id)
        self.assertTrue(first.has_more)
        self.assertEqual(first.cursor, users[2].id)
        second = store.history_page(limit=4, before=first.cursor)
        visible = [m for m in second.view.messages if not isinstance(m, SystemMessage)]
        self.assertEqual(
            [type(m).__name__ for m in visible],
            ["UserMessage", "AssistantMessage", "ToolResultMessage"],
        )
        second_id = next(ident for ident in second.view.message_ids if ident is not None)
        self.assertEqual(second_id, users[1].id)
        self.assertTrue(second.has_more)
        self.assertEqual(second.cursor, users[1].id)
        third = store.history_page(limit=4, before=second.cursor)
        visible = [m for m in third.view.messages if not isinstance(m, SystemMessage)]
        self.assertEqual(
            [type(m).__name__ for m in visible],
            ["UserMessage", "AssistantMessage", "ToolResultMessage"],
        )
        third_id = next(ident for ident in third.view.message_ids if ident is not None)
        self.assertEqual(third_id, users[0].id)
        self.assertFalse(third.has_more)
        self.assertIsNone(third.cursor)
        pages = [*third.view.messages, *second.view.messages, *first.view.messages]
        self.assertEqual(pages, full.messages)
        ids = [*third.view.message_ids, *second.view.message_ids, *first.view.message_ids]
        # 只有合成的系统头没有来源 id, 翻开后仍只有一个.
        self.assertEqual(
            [ident for ident in ids if ident is not None],
            [ident for ident in full.message_ids if ident is not None],
        )

    def test_history_page_single_turn_larger_than_limit_stays_whole(self) -> None:
        store = self.store()
        user = store.append_message(UserMessage(content="问", timestamp=1))
        for index in range(5):
            store.append_message(
                AssistantMessage(
                    content=[TextContent(text=str(index))],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(),
                    stop_reason="stop",
                    timestamp=index + 2,
                )
            )
        page = store.history_page(limit=2)
        visible = [m for m in page.view.messages if not isinstance(m, SystemMessage)]
        self.assertEqual(
            [type(m).__name__ for m in visible],
            ["UserMessage", *(["AssistantMessage"] * 5)],
        )
        page_ids = [ident for ident in page.view.message_ids if ident is not None]
        self.assertEqual(page_ids[0], user.id)
        self.assertFalse(page.has_more)
        self.assertIsNone(page.cursor)

    def test_history_page_rejects_bad_cursor_and_limit(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="问", timestamp=1))
        with self.assertRaisesRegex(StaleHistoryCursor, "游标"):
            store.history_page(limit=2, before="missing")
        # 回退删掉旧消息后, 旧页给出的游标就指向不存在的条目。
        user = store.append_message(UserMessage(content="再问", timestamp=2))
        page = store.history_page(limit=1)
        self.assertEqual(page.cursor, user.id)
        store.rewind_user_message(user.id)
        with self.assertRaisesRegex(StaleHistoryCursor, "游标"):
            store.history_page(limit=1, before=page.cursor)
        with self.assertRaisesRegex(SessionError, "limit"):
            store.history_page(limit=0)


class CorruptFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def test_invalid_json_reports_line_number_and_fragment(self) -> None:
        self.store().append_message(UserMessage(content="a", timestamp=1))
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("这不是 JSON\n")
        with self.assertRaises(SessionError) as caught:
            self.store().messages()
        message = str(caught.exception)
        self.assertIn("第 3 行", message)
        self.assertIn("这不是 JSON", message)

    def test_unknown_kind_reports_line_number_and_fragment(self) -> None:
        header = {
            "kind": "header",
            "version": 3,
            "id": "h",
            "at": "2026-12-08T00:00:00Z",
            "cwd": "C:/repo",
        }
        bogus = {"kind": "bogus", "id": "x", "parent_id": None, "at": "t"}
        self.path.write_text(json.dumps(header) + "\n" + json.dumps(bogus) + "\n", encoding="utf-8")
        with self.assertRaises(SessionError) as caught:
            self.store().entries()
        message = str(caught.exception)
        self.assertIn("第 2 行", message)
        self.assertIn("bogus", message)

    def test_broken_chain_raises(self) -> None:
        header = {
            "kind": "header",
            "version": 3,
            "id": "h",
            "at": "2026-12-08T00:00:00Z",
            "cwd": "C:/repo",
        }
        entry = {
            "kind": "message",
            "id": "e1",
            "parent_id": "missing",
            "at": "2026-12-08T00:00:01Z",
            "message": {"role": "user", "content": "a", "timestamp": 1},
        }
        self.path.write_text(json.dumps(header) + "\n" + json.dumps(entry) + "\n", encoding="utf-8")
        with self.assertRaises(SessionError) as caught:
            self.store().messages()
        self.assertIn("断链", str(caught.exception))


class RecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd="C:/repo")

    def test_recover_closes_dangling_tool_call_with_synthetic_result(self) -> None:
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

        report = self.store().recover()
        self.assertTrue(report.repairs)
        self.assertTrue(any("c1" in repair for repair in report.repairs))
        self.assertIsNone(report.bad_line)
        self.assertFalse(report.busy)
        self.assertEqual(len(report.events), 4)

        messages = SessionView.from_events(report.events).messages
        self.assertEqual(len(messages), 4)
        self.assertIsInstance(messages[1], AssistantMessage)
        result = cast(ToolResultMessage, messages[2])
        self.assertEqual(result.tool_call_id, "c1")
        self.assertTrue(result.is_error)
        self.assertIn("未执行", cast(TextContent, result.content[0]).text)
        self.assertEqual(cast(UserMessage, messages[3]).content, "插话")

    def test_recover_keeps_prefix_at_bad_line_and_reports_number(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("这不是 JSON\n")

        report = self.store().recover()
        self.assertEqual(report.bad_line, 4)
        self.assertEqual(len(report.events), 2)
        self.assertTrue(any("第 4 行" in repair for repair in report.repairs))
        with self.assertRaises(SessionError) as caught:
            self.store().messages()
        self.assertIn("第 4 行", str(caught.exception))

    def test_recover_marks_unclosed_compaction_busy(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="m1", timestamp=1))
        store.append_event(
            Event(type="compaction/start", seq=None, at="", payload={}, id="", parent_id=None)
        )

        report = self.store().recover()
        self.assertTrue(report.busy)
        self.assertTrue(any("compaction/start" in repair for repair in report.repairs))
        self.assertIsNone(report.bad_line)

    def test_recover_closes_finished_transaction_without_repair(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="m1", timestamp=1))
        start = store.append_event(
            Event(type="compaction/start", seq=None, at="", payload={}, id="", parent_id=None)
        )
        store.append_event(
            Event(
                type="compaction/end",
                seq=None,
                at="",
                payload={},
                id="",
                parent_id=start.id,
            )
        )

        report = self.store().recover()
        self.assertFalse(report.busy)
        self.assertEqual(report.repairs, [])

    def test_recover_normal_session_has_no_repairs(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="答")],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.append_event(
            Event(
                type="request/header",
                seq=None,
                at="",
                payload={"provider": "p", "model": "m", "tools": [], "reason": "initial"},
                id="",
                parent_id=None,
            )
        )

        report = self.store().recover()
        self.assertEqual(report.repairs, [])
        self.assertFalse(report.busy)
        self.assertIsNone(report.bad_line)
        self.assertEqual(report.events, store.events())

    def test_recover_missing_file_returns_empty_prefix(self) -> None:
        report = SessionStore(Path(self._tmp.name) / "missing.jsonl", cwd="C:/repo").recover()
        self.assertEqual(report.events, [])
        self.assertEqual(report.repairs, [])
        self.assertIsNone(report.bad_line)
        self.assertFalse(report.busy)

    def test_recover_reports_bad_header_line(self) -> None:
        self.path.write_text("坏头\n", encoding="utf-8")
        report = self.store().recover()
        self.assertEqual(report.bad_line, 1)
        self.assertEqual(report.events, [])
        self.assertTrue(any("第 1 行" in repair for repair in report.repairs))

    def test_recover_ignores_blank_lines(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
        store.append_message(UserMessage(content="二", timestamp=2))
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("\n\n")
        report = self.store().recover()
        self.assertEqual(report.repairs, [])
        self.assertEqual(len(report.events), 2)

    def test_recover_matched_tool_pair_needs_no_synthetic_result(self) -> None:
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
        store.append_message(
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="alpha")],
                is_error=False,
                timestamp=3,
            )
        )

        report = self.store().recover()
        self.assertEqual(report.repairs, [])
        self.assertEqual(len(report.events), 3)

    def test_recover_avoids_synthetic_id_collision(self) -> None:
        store = self.store()
        store.append_event(
            Event(
                type="session/info",
                seq=None,
                at="",
                payload={"name": "占用"},
                id="recover-c1",
                parent_id=None,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[ToolCall(id="c1", name="read", arguments={"path": "a.txt"})],
                provider="p",
                model="m",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=1,
            )
        )

        report = self.store().recover()
        synthetic = next(event for event in report.events if event.type == "tool/result")
        self.assertEqual(synthetic.id, "recover-c1-1")

    def test_recover_migrates_old_entries_and_renumbers_after_synthesis(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="一", timestamp=1))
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
        store.append_message(UserMessage(content="二", timestamp=3))
        store.append_event(
            Event(
                type="user/message",
                seq=None,
                at="",
                payload={"message": message_to_dict(UserMessage(content="合并", timestamp=9))},
                id="",
                parent_id=None,
                surface_op=Replace(start_seq=1, end_seq=3),
            )
        )

        report = self.store().recover()
        self.assertTrue(any("重排" in repair for repair in report.repairs))
        self.assertEqual(report.events[1].seq, 2)
        self.assertEqual(len(report.events), 5)
        messages = SessionView.from_events(report.events).messages
        self.assertEqual([cast(UserMessage, message).content for message in messages], ["合并"])

    def test_recover_reads_v1_file(self) -> None:
        header_at = "2026-12-08T00:00:00Z"
        header = {"kind": "header", "id": "h1", "at": header_at, "cwd": "C:/repo"}
        first = {
            "kind": "message",
            "message": message_to_dict(UserMessage(content="旧", timestamp=1)),
        }
        self.path.write_text(
            "\n".join(json.dumps(line) for line in (header, first)) + "\n",
            encoding="utf-8",
        )

        report = self.store().recover()
        self.assertEqual(report.repairs, [])
        self.assertEqual(len(report.events), 1)
        self.assertEqual(report.events[0].type, "user/message")


class ProcessBoundaryTest(unittest.TestCase):
    def test_second_process_sees_first_process_messages(self) -> None:
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "cross.jsonl")
            write_code = (
                "import sys\n"
                "from agent.session import SessionStore\n"
                "from ai.message import UserMessage\n"
                "store = SessionStore(sys.argv[1], cwd='C:/repo')\n"
                "store.append_message(UserMessage(content='跨进程', timestamp=1))\n"
                "print(len(store.messages()))\n"
            )
            read_code = (
                "import sys\n"
                "from agent.session import SessionStore\n"
                "store = SessionStore(sys.argv[1], cwd='C:/repo')\n"
                "messages = store.messages()\n"
                "print(len(messages), messages[0].content)\n"
            )
            written = subprocess.run(
                [sys.executable, "-c", write_code, path],
                capture_output=True,
                text=True,
                check=True,
            )
            read_back = subprocess.run(
                [sys.executable, "-c", read_code, path],
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(written.stdout.strip(), "1")
        self.assertEqual(read_back.stdout.strip(), "1 跨进程")


if __name__ == "__main__":
    unittest.main()
