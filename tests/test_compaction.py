"""A7 上下文压缩自检.

覆盖: token 估算与阈值、保留预算的切分、本地摘要、会话折叠投影、
会话里的压缩条目、Agent 自动压缩(内存与会话两条路径)、摘要失败退回本地、
压缩检查点里的 system_message 与跨层回放.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
import unittest
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from agent.compaction import (
    CHARS_PER_TOKEN,
    ESTIMATED_IMAGE_CHARS,
    SummaryOutcome,
    default_summarizer,
    estimate_tokens,
    keep_start_index,
    llm_summarizer,
    plan_compaction,
    should_compact,
    sliding_context,
)
from agent.entry import CompactionEntry
from agent.projection import SurfaceEntry
from agent.prompt import project_context_reminder
from agent.runtime import Runtime as Agent
from agent.runtime import _memory_compaction_span
from agent.session import SessionStore
from ai.event import AgentEvent
from ai.message import (
    AssistantMessage,
    ImageContent,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamRequest


def fixed_clock(start: int = 1_000) -> Callable[[], int]:
    counter = itertools.count(start)
    return lambda: next(counter)


def long_assistant(text: str, chars: int = 200) -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text + "x" * chars)],
        provider="faux",
        model="faux-1",
        usage=Usage(input=0, output=0),
        stop_reason="stop",
        timestamp=1,
    )


class _Signal:
    aborted = False

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def _broken_stream(request: StreamRequest) -> Iterator[StreamChunk]:
    del request
    raise RuntimeError("摘要器坏了")
    yield  # pragma: no cover


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]


class TokenTest(unittest.TestCase):
    def test_estimate_tokens(self) -> None:
        messages: list[Message] = [
            UserMessage(content="a" * 40, timestamp=1),
            long_assistant("b", chars=40),
        ]
        self.assertEqual(estimate_tokens(messages), 20)

    def test_estimate_counts_images(self) -> None:
        image = UserMessage(content=[ImageContent(data="QUJD", mime_type="image/png")], timestamp=1)
        self.assertEqual(estimate_tokens([image]), ESTIMATED_IMAGE_CHARS // CHARS_PER_TOKEN)
        with_text = UserMessage(
            content=[
                TextContent(text="a" * 40),
                ImageContent(data="QUJD", mime_type="image/png"),
            ],
            timestamp=2,
        )
        self.assertEqual(
            estimate_tokens([with_text]),
            (40 + ESTIMATED_IMAGE_CHARS) // CHARS_PER_TOKEN,
        )

    def test_should_compact(self) -> None:
        messages: list[Message] = [UserMessage(content="a" * 400, timestamp=1)]
        self.assertEqual(estimate_tokens(messages), 100)
        self.assertFalse(should_compact(messages, 1000))
        self.assertTrue(should_compact(messages, 120))
        self.assertFalse(should_compact(messages, 130))
        self.assertTrue(should_compact(messages, 250, threshold=0.4))
        self.assertFalse(should_compact([], 0))

    def test_keep_start_index(self) -> None:
        messages: list[Message] = [
            UserMessage(content="a" * 40, timestamp=1),
            UserMessage(content="b" * 40, timestamp=2),
            UserMessage(content="c" * 40, timestamp=3),
        ]
        self.assertEqual(keep_start_index(messages, 10), 2)
        self.assertEqual(keep_start_index(messages, 100), 0)

    def test_default_summarizer(self) -> None:
        text = default_summarizer(
            [UserMessage(content="你好", timestamp=1), long_assistant("我来了", chars=0)]
        )
        self.assertIn("User: 你好", text)
        self.assertIn("Assistant: 我来了", text)


class SessionCompactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def store(self) -> SessionStore:
        return SessionStore(self.path, cwd=str(self.root))

    def test_projection_uses_summary_and_first_kept(self) -> None:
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
        messages = store.messages()
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0].content, "(previous conversation summary)\n前面聊了 m1 m2")
        self.assertEqual([messages[1].content, messages[2].content], ["m3", "m4"])

    def test_manual_compaction_ignores_threshold_and_keeps_history(self) -> None:
        for capacity in (None, 1_000_000):
            with self.subTest(capacity=capacity):
                path = self.root / f"{capacity}.jsonl"
                session = SessionStore(path, cwd=str(self.root))
                stream = FauxStream([FauxStep(text=f"a{i}") for i in range(3)])
                runtime = Agent(
                    stream=stream,
                    provider="faux",
                    model="faux-1",
                    cwd=str(self.root),
                    session=session,
                    context_window=capacity,
                )
                self.assertFalse(runtime.compact())
                for i in range(3):
                    asyncio.run(collect(runtime.run(f"q{i}")))
                    self.assertFalse(runtime.maybe_compact())
                    if i:
                        self.assertTrue(runtime.compact())
                reopened = SessionStore(path, cwd=str(self.root))
                messages = reopened.messages()
                self.assertIsInstance(messages[0], SystemMessage)
                self.assertEqual(
                    messages[1].content,
                    "(previous conversation summary)\n"
                    "User: q0\nAssistant: a0\nUser: q1\nAssistant: a1",
                )
                self.assertEqual(messages[2].content, "q2")
                self.assertIsInstance(messages[3], AssistantMessage)
                self.assertEqual(len(reopened.history_messages()), 7)
                self.assertEqual(len(stream.requests), 3)

    def test_manual_compaction_records_transaction_and_history_marker(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="旧" * 500, timestamp=1))
        store.append_message(UserMessage(content="近期", timestamp=2))
        runtime = Agent(
            stream=FauxStream([FauxStep(text="摘要")]),
            provider="faux",
            model="faux-1",
            session=store,
        )
        result = asyncio.run(runtime.compact_context())
        self.assertEqual(result.status, "model")
        self.assertEqual(
            [event.type for event in store.events()],
            ["user/message", "user/message", "compaction/start", "compaction/summary"],
        )
        view = SessionStore(self.path, cwd=str(self.root)).history()
        self.assertEqual(len(view.messages), 2)
        self.assertEqual(len(view.marks), 1)
        mark = view.marks[0]
        self.assertEqual(mark.summary, "摘要")
        self.assertEqual(mark.folded, result.count)
        self.assertEqual(mark.tokens_before, result.before)
        self.assertEqual(mark.tokens_after, result.after)

    def test_manual_compaction_start_write_failure_allows_retry(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="旧" * 500, timestamp=1))
        store.append_message(UserMessage(content="近期", timestamp=2))
        runtime = Agent(
            stream=FauxStream([FauxStep(text="摘要"), FauxStep(text="回复")]),
            provider="faux",
            model="faux-1",
            session=store,
        )

        async def retry() -> None:
            with (
                patch.object(store.backend, "append", side_effect=OSError("写入失败")),
                self.assertRaisesRegex(OSError, "写入失败"),
            ):
                await runtime.compact_context()
            self.assertFalse(runtime.compacting)
            self.assertEqual([e.type for e in store.events()], ["user/message", "user/message"])
            self.assertTrue((await runtime.compact_context()).applied)
            self.assertTrue([event async for event in runtime.run("继续")])

        asyncio.run(retry())

    def test_manual_compaction_abort_closes_transaction(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="旧" * 500, timestamp=1))
        store.append_message(UserMessage(content="近期", timestamp=2))
        started = threading.Event()
        release = threading.Event()

        def slow(request: StreamRequest) -> Iterator[StreamChunk]:
            started.set()
            release.wait(3)
            yield from FauxStream([FauxStep(text="过期")])(request)

        runtime = Agent(stream=slow, provider="faux", model="faux-1", session=store)

        async def attempt():
            task = asyncio.create_task(runtime.compact_context())
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            await runtime.abort()
            release.set()
            return await task

        result = asyncio.run(attempt())
        self.assertEqual(result.status, "aborted")
        events = [
            event
            for event in store.events()
            if event.type in ("compaction/start", "compaction/end", "compaction/summary")
        ]
        self.assertEqual([event.type for event in events], ["compaction/start", "compaction/end"])
        self.assertEqual(events[-1].payload.get("status"), "aborted")
        self.assertEqual(SessionStore(self.path, cwd=str(self.root)).history().marks, ())

    def test_semantic_compaction_merges_prior_checkpoint_and_multiline_history(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="已被替换的旧描述", timestamp=1))
        first = store.append_message(
            UserMessage(content="目标\n第二行约束" + "x" * 900, timestamp=2)
        )
        store.append_compaction(summary="前次决策", first_kept_entry_id=first.id, tokens_before=10)
        store.append_message(long_assistant("进展\n修改了 src/demo.py"))
        store.append_message(UserMessage(content="近期原文", timestamp=3))
        stream = FauxStream([FauxStep(text="沿用前次决策, 保留第二行约束", thinking="不应写入")])
        runtime = Agent(stream=stream, provider="faux", model="faux-1", session=store)
        result = asyncio.run(runtime.compact_context())
        self.assertEqual(result.status, "model")
        self.assertEqual(len(stream.requests), 1)
        request = stream.requests[0]
        self.assertEqual(request.tools, [])
        transcript = str(request.messages[-1].content)
        for required in ("前次决策", "第二行约束", "src/demo.py"):
            self.assertIn(required, transcript)
        self.assertNotIn("近期原文", transcript)
        self.assertNotIn("已被替换的旧描述", transcript)
        reopened = SessionStore(store.path, cwd=str(self.root))
        self.assertEqual(reopened.context().summary, "沿用前次决策, 保留第二行约束")
        entries = [e for e in reopened.entries() if isinstance(e, CompactionEntry)]
        self.assertEqual(entries[-1].usage, Usage())
        self.assertEqual(reopened.messages()[-1].content, "近期原文")
        self.assertNotIn("不应写入", str(reopened.events()))

    def test_repeat_compaction_keeps_recent_turn_and_follows_model_switch(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="最初目标" * 300, timestamp=1))
        store.append_message(UserMessage(content="最新需求" * 100, timestamp=2))
        store.append_message(long_assistant("最新回复"))
        original = FauxStream([])
        runtime = Agent(stream=original, provider="faux", model="first", session=store)
        current = FauxStream([FauxStep(text="交接结论")])
        runtime.set_model("faux", "second")
        runtime.set_stream(current)
        self.assertEqual(asyncio.run(runtime.compact_context()).status, "model")
        before = store.events()
        self.assertEqual(asyncio.run(runtime.compact_context()).status, "empty")
        self.assertEqual(store.events(), before)
        self.assertFalse(original.requests)
        self.assertEqual(len(current.requests), 1)
        self.assertIn("最新需求", str(runtime.messages))
        self.assertIn("最新回复", str(runtime.messages))

    def test_semantic_compaction_rejects_invalid_output_and_non_shrinking_replacement(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="问题", timestamp=1))
        store.append_message(UserMessage(content="下一轮", timestamp=2))
        stream = FauxStream([FauxStep(text="没有变短" * 20)])
        runtime = Agent(stream=stream, provider="faux", model="faux-1", session=store)
        before = store.events()
        self.assertEqual(asyncio.run(runtime.compact_context()).status, "unchanged")
        self.assertEqual(store.events(), before)
        self.assertEqual(stream.requests, [])
        store.append_message(long_assistant("长答复", 1200))
        store.append_message(UserMessage(content="保留", timestamp=3))
        runtime.set_stream(FauxStream([FauxStep(text="过长" * 1000)]))
        self.assertEqual(asyncio.run(runtime.compact_context()).status, "unchanged")
        self.assertIsNone(store.context().summary)
        runtime.set_stream(FauxStream([FauxStep(text="不完整的摘要", stop_reason="length")]))
        result = asyncio.run(runtime.compact_context())
        self.assertEqual(result.status, "fallback")
        self.assertNotIn("不完整的摘要", str(store.context().summary))
        self.assertIn("长答复", str(store.context().summary))

    def test_semantic_request_keeps_tool_evidence_not_private_blocks(self) -> None:
        store = self.store()
        store.append_message(UserMessage(content="排查测试", timestamp=1))
        store.append_message(
            UserMessage(content=project_context_reminder("项目注入", "a" * 64), timestamp=2)
        )
        store.append_message(
            AssistantMessage(
                content=[
                    ThinkingContent(thinking="私有思考"),
                    ToolCall(id="a", name="bash", arguments={"command": "pytest"}),
                ],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=3,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="a",
                tool_name="bash",
                is_error=True,
                timestamp=4,
                content=[
                    TextContent(text="日志\n" + "x" * 20000 + "\n错误行"),
                    ImageContent(data="BASE64DATA", mime_type="image/png"),
                ],
            )
        )
        store.append_message(UserMessage(content="下一步", timestamp=5))
        stream = FauxStream([FauxStep(text="pytest 失败, 修复错误行")])
        runtime = Agent(stream=stream, provider="faux", model="faux-1", session=store)
        self.assertEqual(asyncio.run(runtime.compact_context()).status, "model")
        transcript = str(stream.requests[0].messages[-1].content)
        for omitted in ("项目注入", "私有思考", "BASE64DATA", "x" * 4096):
            self.assertNotIn(omitted, transcript)
        for kept in ("pytest", "bash failed", "错误行"):
            self.assertIn(kept, transcript)

    def test_cancel_or_changed_history_prevents_stale_checkpoint(self) -> None:
        async def attempt(cancel: bool) -> None:
            store = SessionStore(self.root / f"{cancel}.jsonl", cwd=str(self.root))
            for i, text in enumerate(("旧" * 500, "保留")):
                store.append_message(UserMessage(content=text, timestamp=i))
            started = threading.Event()
            release = threading.Event()

            def slow(request: StreamRequest) -> Iterator[StreamChunk]:
                started.set()
                release.wait(3)
                yield from FauxStream([FauxStep(text="过期摘要")])(request)

            runtime = Agent(stream=slow, provider="faux", model="faux-1", session=store)
            task = asyncio.create_task(runtime.compact_context())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertEqual((await runtime.compact_context()).status, "busy")
                if cancel:
                    await runtime.abort()
                else:
                    store.append_message(UserMessage(content="新增", timestamp=3))
            finally:
                release.set()
            self.assertEqual((await task).status, "aborted" if cancel else "changed")
            self.assertIsNone(store.context().summary)
            self.assertFalse(runtime.compacting)

        for cancel in (True, False):
            asyncio.run(attempt(cancel))

    def test_single_turn_compact_memory_preserves_system(self) -> None:
        runtime = Agent(
            stream=FauxStream([FauxStep(text="答")]),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
        )
        asyncio.run(collect(runtime.run("问题\n详细内容")))
        self.assertTrue(runtime.compact())
        self.assertIsInstance(runtime.messages[0], SystemMessage)
        self.assertEqual(runtime.messages[1].content, "(previous conversation summary)\nUser: 问题")
        self.assertIsInstance(runtime.messages[2], AssistantMessage)
        self.assertFalse(runtime.compact())

    def test_window_keeps_project_and_excludes_notices_from_turn_count(self) -> None:
        project = UserMessage(content=project_context_reminder("规则", "b" * 64), timestamp=1)
        prompts: list[Message] = [
            UserMessage(content=f"{i}" + "X" * 128, timestamp=i) for i in range(70)
        ]
        recent: list[Message] = [
            UserMessage(content="保留", timestamp=101),
            UserMessage(content="变更", settings_notice=True, timestamp=102),
            UserMessage(content="[后台任务 job1 done] 用 job_output 读取结果。", timestamp=102),
            UserMessage(content="source=subagent name=lead/a status=completed", timestamp=103),
            UserMessage(content=[ImageContent(data="AQ==", mime_type="image/png")], timestamp=104),
        ]
        view = sliding_context([project, *prompts, *recent], 2)
        self.assertEqual(view[1:], [project, *recent])
        self.assertLessEqual(len(view[0].content), 4096 + len("(previous conversation summary)\n"))
        self.assertIn("User: 0", str(view[0].content))
        self.assertIn("User: 69", str(view[0].content))

    def test_window_reopens_without_persisting_temporary_summary(self) -> None:
        session = self.store()
        session.append_message(UserMessage(content="目标\n" + "x" * 100_000, timestamp=1))
        session.append_message(long_assistant("完成"))
        stream = FauxStream([FauxStep(text="收到")])
        runtime = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            session=self.store(),
            window_size=1,
            context_window=10_000,
            cwd=str(self.root),
        )
        asyncio.run(collect(runtime.run("现在")))
        request = stream.requests[0].messages
        self.assertIn("User: 目标", str(request[-2].content))
        self.assertNotIn("xxxx", str(request[-2].content).splitlines()[1])
        self.assertEqual(request[-1].content, "现在")
        self.assertFalse(any(isinstance(e, CompactionEntry) for e in self.store().entries()))
        self.assertIn("x" * 100_000, str(self.store().messages()))

    def test_plan_compaction_boundaries(self) -> None:
        ids = ["m1", "m2", "m3", "m4"]
        self.assertIsNone(plan_compaction([], 0, False))
        self.assertIsNone(plan_compaction(ids, 0, False))
        self.assertIsNone(plan_compaction(ids, 4, False))
        self.assertEqual(plan_compaction(ids, 2, False), (2, "m3"))
        self.assertEqual(plan_compaction(ids, 2, True), (3, "m3"))
        self.assertEqual(plan_compaction(ids, 1, True), (4, "m4"))

    def test_runtime_snapshot_uses_compacted_projection(self) -> None:
        session = self.store()
        entries = [
            session.append_message(UserMessage(content=f"原文{index}", timestamp=index))
            for index in range(1, 5)
        ]
        session.append_compaction(
            summary="前两条摘要",
            first_kept_entry_id=entries[2].id,
            tokens_before=10,
        )
        stream = FauxStream([FauxStep(text="答")])
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            session=session,
        )
        asyncio.run(collect(agent.run("新问题")))

        request = stream.requests[0]
        contents = [
            message.content
            for message in request.messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        joined = "\n".join(contents)
        self.assertIn("(previous conversation summary)\n前两条摘要", joined)
        self.assertIn("原文3", joined)
        self.assertNotIn("原文1", joined)
        self.assertNotIn("原文2", joined)


class AgentCompactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(
        self,
        session: SessionStore | None = None,
        summarize: Callable[[list[Message]], str | SummaryOutcome] | None = None,
    ) -> Agent:
        return Agent(
            stream=FauxStream(
                [
                    FauxStep(text="a" * 200),
                    FauxStep(text="b" * 200),
                    FauxStep(text="c" * 200),
                ]
            ),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            session=session,
            context_window=120,
            keep_ratio=0.4,
            summarize=summarize or (lambda prefix: f"压缩了{len(prefix)}条"),
        )

    def test_in_memory_compaction(self) -> None:
        agent = self.build()
        for index in range(1, 4):
            asyncio.run(collect(agent.run(f"问题{index}")))
        self.assertIsInstance(agent.messages[0], SystemMessage)
        head = agent.messages[1]
        self.assertIsInstance(head, UserMessage)
        if isinstance(head, UserMessage):
            self.assertIsInstance(head.content, str)
            content = cast(str, head.content)
            self.assertTrue(content.startswith("(previous conversation summary)"))
            self.assertIn("压缩了", content)

    def test_session_compaction_has_system_message_checkpoint(self) -> None:
        session = SessionStore(self.root / "s.jsonl", cwd=str(self.root))
        agent = self.build(session)
        for index in range(1, 4):
            asyncio.run(collect(agent.run(f"问题{index}")))
        compactions = [entry for entry in session.entries() if isinstance(entry, CompactionEntry)]
        self.assertTrue(compactions)
        checkpoint = compactions[-1].system_message
        self.assertIsNotNone(checkpoint)
        assert checkpoint is not None
        self.assertIn("preamble", checkpoint.sections or {})
        self.assertIsNone(compactions[-1].details)

        reopened = SessionStore(self.root / "s.jsonl", cwd=str(self.root))
        self.assertIsNotNone(reopened.messages()[0])
        self.assertIsInstance(reopened.messages()[0], type(checkpoint))

    def test_compaction_failure_details_persisted(self) -> None:
        session = SessionStore(self.root / "s.jsonl", cwd=str(self.root))
        summarizer = llm_summarizer(
            _broken_stream, provider="faux", model="faux-1", signal=_Signal()
        )
        agent = self.build(session, summarize=summarizer)
        for index in range(1, 4):
            asyncio.run(collect(agent.run(f"问题{index}")))

        compactions = [entry for entry in session.entries() if isinstance(entry, CompactionEntry)]
        self.assertTrue(compactions)
        details = cast(dict[str, str], compactions[-1].details)
        self.assertIn("fallback", details)
        self.assertEqual(details["fallback"], "RuntimeError")
        self.assertNotIn("摘要器坏了", str(session.events()))

        reopened = SessionStore(self.root / "s.jsonl", cwd=str(self.root))
        replayed = [entry for entry in reopened.entries() if isinstance(entry, CompactionEntry)]
        self.assertTrue(replayed)
        replayed_details = cast(dict[str, str], replayed[-1].details)
        self.assertEqual(replayed_details["fallback"], "RuntimeError")

    def test_compaction_success_has_no_details(self) -> None:
        session = SessionStore(self.root / "s.jsonl", cwd=str(self.root))
        agent = self.build(session)
        for index in range(1, 4):
            asyncio.run(collect(agent.run(f"问题{index}")))

        compactions = [entry for entry in session.entries() if isinstance(entry, CompactionEntry)]
        self.assertTrue(compactions)
        self.assertIsNone(compactions[-1].details)

        reopened = SessionStore(self.root / "s.jsonl", cwd=str(self.root))
        replayed = [entry for entry in reopened.entries() if isinstance(entry, CompactionEntry)]
        self.assertTrue(replayed)
        self.assertIsNone(replayed[-1].details)

    def test_agent_passes_temperature_and_max_tokens(self) -> None:
        stream = FauxStream([FauxStep(text="ok")])
        agent = Agent(
            stream=stream,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            now_ms=fixed_clock(),
            temperature=0.5,
            max_tokens=123,
        )
        asyncio.run(collect(agent.run("问")))
        self.assertEqual(stream.requests[0].temperature, 0.5)
        self.assertEqual(stream.requests[0].max_tokens, 123)

    def test_llm_summarizer_falls_back(self) -> None:
        def broken(request: StreamRequest) -> Iterator[StreamChunk]:
            del request
            raise RuntimeError("上游挂了")
            yield  # pragma: no cover

        class Signal:
            aborted = False

            def add_listener(self, listener: Callable[[], None]) -> None:
                del listener

        summarize = llm_summarizer(broken, provider="p", model="m", signal=Signal())
        outcome = summarize([UserMessage(content="原话", timestamp=1)])
        text = outcome if isinstance(outcome, str) else outcome.text
        self.assertIn("User: 原话", text)


class MemoryCompactionSpanTest(unittest.TestCase):
    """内存压缩的 seq 区间: 头部占位、系统消息与工具配对边界."""

    @staticmethod
    def entry(seq: int, message: Message) -> SurfaceEntry:
        return SurfaceEntry(start_seq=seq, end_seq=seq, message=message)

    @staticmethod
    def call(call_id: str) -> AssistantMessage:
        return AssistantMessage(
            content=[ToolCall(id=call_id, name="tool", arguments={})],
            provider="faux",
            model="faux-1",
            usage=Usage(),
            stop_reason="toolUse",
            timestamp=1,
        )

    @staticmethod
    def result(call_id: str) -> ToolResultMessage:
        return ToolResultMessage(
            tool_call_id=call_id,
            tool_name="tool",
            content=[],
            is_error=False,
            timestamp=1,
        )

    def test_span_covers_full_message_prefix(self) -> None:
        entries = [
            self.entry(1, UserMessage(content="u1", timestamp=1)),
            self.entry(2, UserMessage(content="u2", timestamp=2)),
            self.entry(3, UserMessage(content="u3", timestamp=3)),
        ]
        self.assertEqual(_memory_compaction_span(entries, 2), (1, 2))

    def test_span_absorbs_system_head_on_first_cut(self) -> None:
        entries = [
            self.entry(1, SystemMessage(content="", timestamp=0)),
            self.entry(2, UserMessage(content="u1", timestamp=1)),
            self.entry(3, UserMessage(content="u2", timestamp=2)),
        ]
        self.assertEqual(_memory_compaction_span(entries, 1), (1, 1))

    def test_span_stops_before_split_tool_pair(self) -> None:
        entries = [
            self.entry(1, UserMessage(content="u1", timestamp=1)),
            self.entry(2, self.call("c1")),
            self.entry(3, self.result("c1")),
            self.entry(4, UserMessage(content="u2", timestamp=2)),
        ]
        self.assertEqual(_memory_compaction_span(entries, 2), (1, 1))

    def test_span_ignores_result_without_call(self) -> None:
        entries = [
            self.entry(1, UserMessage(content="u1", timestamp=1)),
            self.entry(2, self.result("missing")),
            self.entry(3, UserMessage(content="u2", timestamp=2)),
        ]
        self.assertEqual(_memory_compaction_span(entries, 1), (1, 1))

    def test_span_leaves_call_at_first_entry_outside(self) -> None:
        entries = [
            self.entry(1, self.call("c1")),
            self.entry(2, self.result("c1")),
            self.entry(3, UserMessage(content="u1", timestamp=1)),
        ]
        self.assertEqual(_memory_compaction_span(entries, 1), (1, 1))


if __name__ == "__main__":
    unittest.main()
