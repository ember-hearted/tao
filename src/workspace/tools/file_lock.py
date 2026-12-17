"""进程内按真实路径的文件锁. 同一文件的写改串行执行.

键为 realpath 后的绝对路径. 提供 acquire/release, 上下文管理器在异常时释放.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class _Entry:
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


_TABLE: dict[str, _Entry] = {}
_META = threading.Lock()


def _key(path: str) -> str:
    try:
        resolved = os.path.realpath(path)
    except OSError:
        resolved = os.path.abspath(path)
    return os.path.normcase(resolved)


def acquire(path: str) -> None:
    """获取同一路径的进程内锁. 不同路径互不阻塞."""
    key = _key(path)
    with _META:
        entry = _TABLE.get(key)
        if entry is None:
            entry = _Entry()
            _TABLE[key] = entry
        entry.users += 1
    entry.lock.acquire()


def release(path: str) -> None:
    """释放同一路径的进程内锁. 无占用者时清掉表项."""
    key = _key(path)
    with _META:
        entry = _TABLE.get(key)
    if entry is None:
        return
    entry.lock.release()
    with _META:
        entry.users -= 1
        if entry.users <= 0 and not entry.lock.locked():
            _TABLE.pop(key, None)


@contextmanager
def lock_path(path: str) -> Generator[None]:
    """按真实路径加锁, 退出时无论是否异常都释放."""
    acquire(path)
    try:
        yield
    finally:
        release(path)
