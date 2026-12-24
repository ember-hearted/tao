"""项目上下文以 user 角色 system-reminder 注入, 并随文件变化刷新.

覆盖: 首次注入与顺序、内容相同不重复、变化重注入、删除注入 removal、
会话重开沿用历史指纹、压缩后清指纹并下轮重注入.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import unittest
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.prompt import (
    PROJECT_CONTEXT_NONE_HASH,
    project_context_bundle,
    project_context_hash,
)
from agent.runtime import Runtime
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import Message, UserMessage
from ai.providers.faux import FauxStep, FauxStream


def fixed_clock(start: int = 1_000) -> Callable[[], int]:
    counter = itertools.count(start)
    return lambda: next(counter)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


def project_reminders(messages: Sequence[Message]) -> list[str]:
    """消息序列里项目上下文的 user 角色提醒正文."""
    reminders: list[str] = []
    for message in messages:
        if not isinstance(message, UserMessage):
            continue
        if not isinstance(message.content, str):
            continue
        if message.content.startswith('<system-reminder kind="project-context"'):
            reminders.append(message.content)
    return reminders


def user_texts(messages: Sequence[Message]) -> list[str]:
    return [
        message.content
        for message in messages
        if isinstance(message, UserMessage) and isinstance(message.content, str)
    ]


class ProjectContextBundleTest(unittest.TestCase):
    def test_bundle_is_rendered_context_and_sha256(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("仓库规则: 先读再改", encoding="utf-8")
            bundle = project_context_bundle(str(root))
            self.assertIn("<project_context>", bundle.text)
            self.assertIn("先读再改", bundle.text)
            self.assertEqual(
                bundle.hash,
                hashlib.sha256(bundle.text.encode("utf-8")).hexdigest(),
            )

    def test_bundle_is_empty_without_files(self) -> None:
        with TemporaryDirectory() as tmp:
            bundle = project_context_bundle(tmp)
            self.assertEqual(bundle.text, "")
            self.assertEqual(
                bundle.hash,
                hashlib.sha256(b"").hexdigest(),
            )


class ProjectContextInjectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, stream: FauxStream, session: SessionStore | None = None) -> Runtime:
        return Runtime(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="你是测试助手",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            session=session,
        )

    def test_first_run_injects_user_reminder_before_user_text(self) -> None:
        (self.root / "AGENTS.md").write_text("仓库规则: 先读再改", encoding="utf-8")
        stream = FauxStream([FauxStep(text="答")])
        agent = self.build(stream)
        asyncio.run(collect(agent.run("第一问")))

        messages = stream.requests[0].messages
        reminders = project_reminders(messages)
        self.assertEqual(len(reminders), 1)
        self.assertIn("<project_context>", reminders[0])
        self.assertIn("先读再改", reminders[0])
        self.assertIn('hash="', reminders[0])
        self.assertLess(
            user_texts(messages).index(reminders[0]), user_texts(messages).index("第一问")
        )

        system = messages[0]
        self.assertIn("preamble", getattr(system, "sections", None) or {})
        self.assertNotIn("<project_context>", agent.prompt_text)
        self.assertNotIn("先读再改", agent.prompt_text)
        # 内存事件流里也留下了提醒, 供下一轮比对.
        self.assertEqual(len(project_reminders(agent.messages)), 1)

    def test_unchanged_context_is_not_reinjected(self) -> None:
        (self.root / "AGENTS.md").write_text("仓库规则: 先读再改", encoding="utf-8")
        stream = FauxStream([FauxStep(text="一"), FauxStep(text="二")])
        agent = self.build(stream)
        asyncio.run(collect(agent.run("第一问")))
        asyncio.run(collect(agent.run("第二问")))

        self.assertEqual(len(project_reminders(stream.requests[1].messages)), 1)
        self.assertEqual(len(project_reminders(agent.messages)), 1)
        self.assertEqual(
            user_texts(agent.messages),
            [
                project_reminders(agent.messages)[0],
                "第一问",
                "第二问",
            ],
        )

    def test_changed_context_is_reinjected(self) -> None:
        (self.root / "AGENTS.md").write_text("旧规则: 用中文", encoding="utf-8")
        stream = FauxStream([FauxStep(text="一"), FauxStep(text="二")])
        agent = self.build(stream)
        asyncio.run(collect(agent.run("第一问")))

        (self.root / "AGENTS.md").write_text("新规则: 用英文", encoding="utf-8")
        asyncio.run(collect(agent.run("第二问")))

        reminders = project_reminders(stream.requests[1].messages)
        self.assertEqual(len(reminders), 2)
        self.assertIn("旧规则: 用中文", reminders[0])
        self.assertIn("新规则: 用英文", reminders[1])
        self.assertNotIn("新规则: 用英文", agent.prompt_text)

    def test_removed_context_injects_removal_notice(self) -> None:
        context_file = self.root / "AGENTS.md"
        context_file.write_text("仓库规则: 先读再改", encoding="utf-8")
        stream = FauxStream([FauxStep(text="一"), FauxStep(text="二")])
        agent = self.build(stream)
        asyncio.run(collect(agent.run("第一问")))

        context_file.unlink()
        asyncio.run(collect(agent.run("第二问")))

        reminders = project_reminders(stream.requests[1].messages)
        self.assertEqual(len(reminders), 2)
        removal = reminders[1]
        self.assertEqual(project_context_hash(removal), PROJECT_CONTEXT_NONE_HASH)
        self.assertIn("Project context files were deleted", removal)
        self.assertIn('hash="none"', removal)

    def test_new_context_after_empty_start_is_injected(self) -> None:
        stream = FauxStream([FauxStep(text="一"), FauxStep(text="二")])
        agent = self.build(stream)
        asyncio.run(collect(agent.run("第一问")))
        self.assertEqual(project_reminders(stream.requests[0].messages), [])

        (self.root / "AGENTS.md").write_text("后加的规则", encoding="utf-8")
        asyncio.run(collect(agent.run("第二问")))

        reminders = project_reminders(stream.requests[1].messages)
        self.assertEqual(len(reminders), 1)
        self.assertIn("后加的规则", reminders[0])


class ProjectContextSessionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, stream: FauxStream) -> Runtime:
        return Runtime(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="你是测试助手",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            session=SessionStore(self.path, cwd=str(self.root)),
        )

    def test_reopen_does_not_reinject_unchanged_context(self) -> None:
        (self.root / "AGENTS.md").write_text("仓库规则: 先读再改", encoding="utf-8")
        asyncio.run(collect(self.build(FauxStream([FauxStep(text="一")])).run("第一问")))

        stream = FauxStream([FauxStep(text="二")])
        reopened = self.build(stream)
        asyncio.run(collect(reopened.run("第二问")))

        reminders = project_reminders(stream.requests[0].messages)
        self.assertEqual(len(reminders), 1)
        self.assertIn("先读再改", reminders[0])
        self.assertEqual(len(project_reminders(reopened.messages)), 1)

    def test_reopen_with_changed_content_injects_again(self) -> None:
        (self.root / "AGENTS.md").write_text("旧规则", encoding="utf-8")
        asyncio.run(collect(self.build(FauxStream([FauxStep(text="一")])).run("第一问")))

        (self.root / "AGENTS.md").write_text("新规则", encoding="utf-8")
        stream = FauxStream([FauxStep(text="二")])
        reopened = self.build(stream)
        asyncio.run(collect(reopened.run("第二问")))

        reminders = project_reminders(stream.requests[0].messages)
        self.assertEqual(len(reminders), 2)
        self.assertIn("新规则", reminders[1])

    def test_reopen_after_removal_injects_removal_notice(self) -> None:
        context_file = self.root / "AGENTS.md"
        context_file.write_text("旧规则", encoding="utf-8")
        asyncio.run(collect(self.build(FauxStream([FauxStep(text="一")])).run("第一问")))

        context_file.unlink()
        stream = FauxStream([FauxStep(text="二")])
        reopened = self.build(stream)
        asyncio.run(collect(reopened.run("第二问")))

        reminders = project_reminders(stream.requests[0].messages)
        self.assertEqual(len(reminders), 2)
        self.assertEqual(project_context_hash(reminders[1]), PROJECT_CONTEXT_NONE_HASH)


class ProjectContextCompactionTest(unittest.TestCase):
    def compacting_runtime(
        self,
        stream: FauxStream,
        root: Path,
        session: SessionStore | None,
    ) -> Runtime:
        return Runtime(
            stream=stream,
            provider="faux",
            model="faux-1",
            system="你是测试助手",
            cwd=str(root),
            now_ms=fixed_clock(),
            session=session,
            context_window=200,
            compact_threshold=0.5,
            keep_ratio=0.4,
            summarize=lambda messages: "摘要",
        )

    def test_session_compaction_clears_fingerprint_and_next_run_reinjects(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("项目规则: 用中文", encoding="utf-8")
            stream = FauxStream([FauxStep(text="一"), FauxStep(text="二"), FauxStep(text="三")])
            runtime = self.compacting_runtime(
                stream, root, SessionStore(root / "s.jsonl", cwd=str(root))
            )
            asyncio.run(collect(runtime.run("第一问" + "细节" * 200)))
            self.assertEqual(len(project_reminders(stream.requests[0].messages)), 1)

            asyncio.run(collect(runtime.run("第二问")))
            self.assertEqual(project_reminders(stream.requests[1].messages), [])

            asyncio.run(collect(runtime.run("第三问")))
            reminders = project_reminders(stream.requests[2].messages)
            self.assertEqual(len(reminders), 1)
            self.assertIn("项目规则: 用中文", reminders[0])

    def test_memory_compaction_clears_fingerprint_and_next_run_reinjects(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("项目规则: 用中文", encoding="utf-8")
            stream = FauxStream([FauxStep(text="一"), FauxStep(text="二"), FauxStep(text="三")])
            runtime = self.compacting_runtime(stream, root, None)
            asyncio.run(collect(runtime.run("第一问" + "细节" * 200)))
            self.assertEqual(len(project_reminders(stream.requests[0].messages)), 1)

            asyncio.run(collect(runtime.run("第二问")))
            self.assertEqual(project_reminders(stream.requests[1].messages), [])

            asyncio.run(collect(runtime.run("第三问")))
            reminders = project_reminders(stream.requests[2].messages)
            self.assertEqual(len(reminders), 1)
            self.assertIn("项目规则: 用中文", reminders[0])


if __name__ == "__main__":
    unittest.main()
