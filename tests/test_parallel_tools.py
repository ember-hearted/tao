"""A5 工具并发自检.

同一真实路径的写与改串行; 不同路径互不阻塞; 异常也释放锁.
并发用线程与时间证明, 不依赖循环批调度.
"""

from __future__ import annotations

import asyncio
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from ai.message import JsonValue
from ai.tool import ToolContext, ToolResult
from workspace.tools import file_lock
from workspace.tools.edit import EditTool
from workspace.tools.read import ReadTool
from workspace.tools.write import WriteTool


class Abort:
    aborted = False

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def call_tool(tool: object, cwd: str, **args: JsonValue) -> ToolResult:
    context = ToolContext(cwd=cwd, signal=Abort())
    return asyncio.run(
        tool.execute("call-1", dict(args), context)  # type: ignore[attr-defined]
    )


class FileLockTest(unittest.TestCase):
    def test_lock_serializes_two_threads(self) -> None:
        with TemporaryDirectory() as root:
            path = str(Path(root) / "same.txt")
            log: list[tuple[str, str]] = []
            barrier = threading.Barrier(2)

            def worker(name: str) -> None:
                barrier.wait()
                file_lock.acquire(path)
                try:
                    log.append((name, "enter"))
                    time.sleep(0.05)
                    log.append((name, "exit"))
                finally:
                    file_lock.release(path)

            threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertEqual(len(log), 4)
            self.assertEqual(log[0][0], log[1][0])
            self.assertEqual(log[2][0], log[3][0])
            self.assertNotEqual(log[0][0], log[2][0])

    def test_lock_released_on_exception(self) -> None:
        with TemporaryDirectory() as root:
            path = str(Path(root) / "same.txt")
            with self.assertRaises(RuntimeError), file_lock.lock_path(path):
                raise RuntimeError("boom")

            acquired = threading.Event()

            def attempt() -> None:
                with file_lock.lock_path(path):
                    acquired.set()

            thread = threading.Thread(target=attempt, daemon=True)
            thread.start()
            thread.join(timeout=2)
            self.assertTrue(acquired.is_set())
            self.assertFalse(thread.is_alive())

    def test_different_paths_do_not_block(self) -> None:
        with TemporaryDirectory() as root:
            first = str(Path(root) / "a.txt")
            second = str(Path(root) / "b.txt")
            file_lock.acquire(first)
            try:
                file_lock.acquire(second)
                file_lock.release(second)
            finally:
                file_lock.release(first)


class ConcurrentToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_tool_reuses_file_lock(self) -> None:
        acquired: list[str] = []
        real_acquire = file_lock.acquire

        def spy(path: str) -> None:
            acquired.append(path)
            real_acquire(path)

        barrier = threading.Barrier(2)

        def write(name: str) -> None:
            barrier.wait()
            call_tool(
                WriteTool(),
                str(self.root),
                path="same.txt",
                content=f"{name}-" * 200,
            )

        with mock.patch.object(file_lock, "acquire", spy):
            threads = [threading.Thread(target=write, args=(name,)) for name in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        self.assertEqual(len(acquired), 2)
        content = (self.root / "same.txt").read_text(encoding="utf-8")
        self.assertIn(content, {"a-" * 200, "b-" * 200})

    def test_edit_tool_serializes_read_modify_write(self) -> None:
        path = self.root / "same.txt"
        path.write_bytes(b"one\ntwo\n")
        acquired: list[str] = []
        real_acquire = file_lock.acquire

        def spy(target: str) -> None:
            acquired.append(target)
            real_acquire(target)

        barrier = threading.Barrier(2)

        def edit(index: int) -> None:
            barrier.wait()
            old = "one" if index == 1 else "two"
            new = "ONE" if index == 1 else "TWO"
            call_tool(
                EditTool(),
                str(self.root),
                path="same.txt",
                edits=[{"oldText": old, "newText": new}],
            )

        with mock.patch.object(file_lock, "acquire", spy):
            threads = [threading.Thread(target=edit, args=(index,)) for index in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        self.assertEqual(len(acquired), 2)
        self.assertEqual(path.read_text(encoding="utf-8"), "ONE\nTWO\n")


class ContractTest(unittest.TestCase):
    def test_execution_modes(self) -> None:
        self.assertEqual(ReadTool.execution_mode, "parallel")
        self.assertEqual(WriteTool.execution_mode, "sequential")
        self.assertEqual(EditTool.execution_mode, "sequential")

    def test_prepare_arguments_returns_input(self) -> None:
        args: JsonValue = {"path": "x.txt"}
        self.assertEqual(ReadTool().prepare_arguments(args), args)
        self.assertEqual(WriteTool().prepare_arguments(args), args)


if __name__ == "__main__":
    unittest.main()
