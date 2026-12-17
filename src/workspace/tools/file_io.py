"""阻塞文件操作在线程中运行. 工具超时后不再允许该线程提交写入."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ai.message import JsonValue
from ai.tool import AbortHandle, ToolContext, ToolResult


class _FileSignal:
    def __init__(self, parent: AbortHandle) -> None:
        self.parent = parent
        self.cancelled = threading.Event()

    @property
    def aborted(self) -> bool:
        return self.cancelled.is_set() or self.parent.aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        self.parent.add_listener(listener)


async def run_file_operation(
    operation: Callable[[dict[str, JsonValue], ToolContext], ToolResult],
    params: dict[str, JsonValue],
    context: ToolContext,
) -> ToolResult:
    signal = _FileSignal(context.signal)
    try:
        return await asyncio.to_thread(operation, params, replace(context, signal=signal))
    except asyncio.CancelledError:
        signal.cancelled.set()
        raise


def atomic_write(target: Path, data: bytes, signal: AbortHandle) -> None:
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    fd, name = tempfile.mkstemp(dir=target.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            temp.chmod(mode)
        if signal.aborted:
            raise RuntimeError("Operation aborted")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
