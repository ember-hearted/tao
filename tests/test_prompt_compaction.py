"""强制整份提示必须进入压缩检查点, 压缩后重开会话不能把旧段带回来."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai.message import UserMessage
from ai.providers.faux import FauxStream
from runtime.runtime import Runtime
from runtime.session import SessionStore


class PromptCompactionTest(unittest.TestCase):
    def test_forced_prompt_survives_compaction_checkpoint(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            store = SessionStore(str(path), cwd=tmp)
            for index in range(12):
                store.append_message(
                    UserMessage(content=f"消息 {index} " + "细节" * 30, timestamp=index)
                )

            runtime = Runtime(
                stream=FauxStream([]),
                provider="faux",
                model="faux-1",
                cwd=tmp,
                session=SessionStore(str(path), cwd=tmp),
                context_window=100,
                compact_threshold=0.0,
                keep_ratio=0.2,
                summarize=lambda messages: "摘要",
            )
            runtime.force_system_prompt("ONLY_THIS")
            self.assertEqual(runtime.prompt_text, "ONLY_THIS")
            self.assertTrue(runtime.maybe_compact())

            reopened = Runtime(
                stream=FauxStream([]),
                provider="faux",
                model="faux-1",
                cwd=tmp,
                session=SessionStore(str(path), cwd=tmp),
            )
            self.assertEqual(reopened.prompt_text, "ONLY_THIS")


if __name__ == "__main__":
    unittest.main()
