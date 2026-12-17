"""会话标题派生与 Web 列表 title 字段的自检。"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from agent.runtime import Runtime
from agent.session import JsonlBackend, SessionStore
from agent.titles import normalize_title, session_title, title_from_entries
from ai.message import ImageContent, JsonValue, SystemMessage, UserMessage
from ai.providers.faux import FauxStream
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
