"""会话标题派生与 Web 列表 title 字段的自检。"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.runtime import Runtime
from agent.session import JsonlBackend, SessionStore
from agent.titles import (
    count_turns,
    generate_title,
    normalize_title,
    session_title,
    title_from_entries,
)
from ai.event import AgentEvent
from ai.message import ImageContent, JsonValue, SystemMessage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamRequest
from app.web.handlers import WebApp


class SessionTitleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "s.jsonl"
        self.store = SessionStore(self.path, cwd=str(self.root))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_first_user_text_becomes_title(self) -> None:
        self.store.append_message(UserMessage(content="修复登录 bug", timestamp=0))
        self.store.append_message(UserMessage(content="第二问", timestamp=1))
        title = session_title(self.path)
        self.assertIsNotNone(title)
        assert title is not None
        self.assertEqual(title.text, "修复登录 bug")
        self.assertEqual(title.source, "first-message")

    def test_title_collapses_whitespace_and_truncates(self) -> None:
        self.store.append_message(UserMessage(content="第一行\n\n第二行\t更多", timestamp=0))
        title = session_title(self.path)
        assert title is not None
        self.assertEqual(title.text, "第一行 第二行 更多")
        self.assertEqual(len(normalize_title("字" * 80)), 60)

    def test_first_text_message_skips_injections_and_image_only(self) -> None:
        self.store.append_message(
            UserMessage(
                content=[ImageContent(data="AA==", mime_type="image/png")],
                timestamp=0,
            )
        )
        self.store.append_message(
            UserMessage(
                content='<system-reminder kind="project-context">上下文</system-reminder>',
                timestamp=1,
            )
        )
        self.store.append_message(UserMessage(content="真正的问题", timestamp=2))
        title = session_title(self.path)
        assert title is not None
        self.assertEqual(title.text, "真正的问题")

    def test_no_text_returns_no_title(self) -> None:
        self.store.append_message(
            UserMessage(
                content=[ImageContent(data="AA==", mime_type="image/png")],
                timestamp=0,
            )
        )
        self.assertIsNone(session_title(self.path))
        self.assertIsNone(title_from_entries(self.store.entries()))

    def test_explicit_session_info_wins_and_clearing_falls_back(self) -> None:
        self.store.append_message(UserMessage(content="第一条", timestamp=0))
        self.store.set_session_info("用户起的名字")
        title = session_title(self.path)
        assert title is not None
        self.assertEqual(title.text, "用户起的名字")
        self.assertEqual(title.source, "info")
        self.store.set_session_info(None)
        title = session_title(self.path)
        assert title is not None
        self.assertEqual(title.text, "第一条")
        self.assertEqual(title.source, "first-message")

    def test_missing_or_corrupt_file_has_no_title(self) -> None:
        self.assertIsNone(session_title(self.path))
        self.path.write_text("not json\n", encoding="utf-8")
        self.assertIsNone(session_title(self.path))
        self.path.write_text("", encoding="utf-8")
        self.assertIsNone(session_title(self.path))

    def test_title_picks_up_appended_text(self) -> None:
        self.store.append_message(SystemMessage(content="系统提示", timestamp=0))
        self.assertIsNone(session_title(self.path))
        self.store.append_message(UserMessage(content="第一条", timestamp=1))
        title = session_title(self.path)
        assert title is not None
        self.assertEqual(title.text, "第一条")


class AutoTitleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "s.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def runtime(self, stream: object, rounds: int | None) -> Runtime:
        return Runtime(
            stream=stream,  # type: ignore[arg-type]
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session=SessionStore(self.path, cwd=str(self.root)),
            auto_title_rounds=rounds,
        )

    def turn(self, runtime: Runtime, text: str) -> None:
        async def collect() -> list[AgentEvent]:
            return [event async for event in runtime.run(text)]

        asyncio.run(collect())

    def test_updates_title_every_rounds_and_skips_between(self) -> None:
        stream = FauxStream(
            [
                FauxStep(text="先看登录"),
                FauxStep(text="已经改了登录"),
                FauxStep(text="修复登录流程"),
                FauxStep(text="继续排查"),
                FauxStep(text="最后检查"),
                FauxStep(text="收尾标题"),
            ]
        )
        runtime = self.runtime(stream, 2)
        self.turn(runtime, "修一下登录")
        first = session_title(self.path)
        assert first is not None
        self.assertEqual(first.source, "first-message")
        self.assertEqual(len(stream.requests), 1)
        self.turn(runtime, "再看看")
        titled = session_title(self.path)
        assert titled is not None
        self.assertEqual(titled.source, "info")
        self.assertEqual(titled.text, "修复登录流程")
        self.assertEqual(len(stream.requests), 3)
        title_request = stream.requests[-1]
        self.assertEqual(title_request.tools, [])
        self.assertEqual(len(title_request.messages), 1)
        prompt = title_request.messages[0]
        self.assertIsInstance(prompt, UserMessage)
        assert isinstance(prompt, UserMessage) and isinstance(prompt.content, str)
        self.assertIn("User: 修一下登录", prompt.content)
        self.assertIn("Assistant: 已经改了登录", prompt.content)
        self.turn(runtime, "还有吗")
        self.assertEqual(len(stream.requests), 4)
        current = session_title(self.path)
        assert current is not None
        self.assertEqual(current.text, "修复登录流程")
        self.turn(runtime, "收尾")
        updated = session_title(self.path)
        assert updated is not None
        self.assertEqual(updated.text, "收尾标题")
        self.assertEqual(len(stream.requests), 6)

    def test_failed_title_call_keeps_previous_title(self) -> None:
        inner = FauxStream([FauxStep(text="回答")])

        def stream(request: StreamRequest) -> Iterator[StreamChunk]:
            if not request.tools and len(request.messages) == 1:
                raise RuntimeError("标题失败")
            return inner(request)

        runtime = self.runtime(stream, 1)
        self.turn(runtime, "第一问")
        title = session_title(self.path)
        assert title is not None
        self.assertEqual(title.text, "第一问")
        self.assertEqual(title.source, "first-message")

    def test_disabled_by_default_makes_no_title_request(self) -> None:
        stream = FauxStream([FauxStep(text="回答")])
        runtime = self.runtime(stream, None)
        self.turn(runtime, "第一问")
        self.assertEqual(len(stream.requests), 1)
        self.assertIsNone(runtime.auto_title_rounds)

    def test_set_auto_title_rounds_validates(self) -> None:
        runtime = self.runtime(FauxStream([]), None)
        runtime.set_auto_title_rounds(3)
        self.assertEqual(runtime.auto_title_rounds, 3)
        with self.assertRaises(ValueError):
            runtime.set_auto_title_rounds(0)
        with self.assertRaises(ValueError):
            runtime.set_auto_title_rounds(True)  # type: ignore[arg-type]

    def test_generate_title_strips_wrappers(self) -> None:
        stream = FauxStream([FauxStep(text="标题:「排查登录失败」\n说明")])
        title = generate_title(
            stream,
            [
                UserMessage(content="登录挂了", timestamp=0),
            ],
        )
        self.assertEqual(title, "排查登录失败")

    def test_count_turns_skips_injections_and_notices(self) -> None:
        store = SessionStore(self.path, cwd=str(self.root))
        store.append_message(UserMessage(content="第一问", timestamp=0))
        store.append_message(UserMessage(content="改模型了", timestamp=1, settings_notice=True))
        store.append_message(
            UserMessage(
                content='<system-reminder kind="project-context">上下文</system-reminder>',
                timestamp=2,
            )
        )
        store.append_message(
            UserMessage(content="(previous conversation summary)\n摘要", timestamp=0)
        )
        store.append_message(UserMessage(content="第二问", timestamp=3))
        self.assertEqual(count_turns(store.branch()), 2)


class SessionListTitleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sessions_dir = self.root / ".tao" / "sessions"
        self.sessions_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_user(self, name: str, text: str) -> Path:
        path = self.sessions_dir / name
        SessionStore(path, cwd=str(self.root)).append_message(
            UserMessage(content=text, timestamp=0)
        )
        return path

    def test_sessions_rows_carry_derived_title(self) -> None:
        timestamped = self.write_user("20261211-100000.jsonl", "修复\n登录 bug")
        renamed = self.write_user("记录.jsonl", "标题不应覆盖手动文件名")
        empty = self.sessions_dir / "20261211-110000.jsonl"
        empty.touch()
        unwritten = self.sessions_dir / "20261211-120000.jsonl"
        runtime = Runtime(
            stream=FauxStream([]),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
        )
        app = WebApp(
            runtime,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(unwritten),
            session_backend=JsonlBackend(self.sessions_dir),
        )
        self.addCleanup(app.close)
        payload = app.sessions()
        rows = cast(list[dict[str, JsonValue]], payload["sessions"])
        by_name = {cast(str, row["name"]): row for row in rows}
        self.assertEqual(by_name[timestamped.name]["title"], "修复 登录 bug")
        self.assertEqual(by_name[renamed.name]["title"], "记录")
        self.assertIsNone(by_name[empty.name]["title"])
        self.assertIsNone(by_name[unwritten.name]["title"])

    def test_explicit_content_title_beats_the_legacy_file_name(self) -> None:
        legacy = self.write_user("旧名字.jsonl", "第一条")
        SessionStore(legacy, cwd=str(self.root)).set_session_info("内容里的标题")
        runtime = Runtime(
            stream=FauxStream([]),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
        )
        app = WebApp(
            runtime,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(legacy),
            session_backend=JsonlBackend(self.sessions_dir),
        )
        self.addCleanup(app.close)
        rows = cast(list[dict[str, JsonValue]], app.sessions()["sessions"])
        self.assertEqual(rows[0]["title"], "内容里的标题")
        self.assertEqual(rows[0]["name"], legacy.name)
