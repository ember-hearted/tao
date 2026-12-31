"""当前任务板的变更提示。调用方在自己的事件循环中按版本补读。"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Event, Thread, current_thread

from .session import JsonlBackend, SessionBackend
from .sql_sessions import PostgresBackend, SQLiteBackend, task_channel_key

_log = logging.getLogger(__name__)
_WAL_MIN_BYTES = 32


def database_event_triggers(paths: Sequence[Path], database: Path, wal: Path | None) -> bool:
    """判断文件事件是否说明任务数据变了; 空 WAL 与 journal、shm 不算。"""
    if database in paths:
        return True
    if wal is None or wal not in paths:
        return False
    # 只读连接也会创建和清理空 WAL, 不能由此触发下一次读取。
    try:
        return wal.stat().st_size > _WAL_MIN_BYTES
    except OSError:
        return False


def watch_tasks(
    backend: SessionBackend, path: Path, changed: Callable[[], None]
) -> Callable[[], None]:
    """订阅当前会话, 返回取消函数。changed 可能在后台线程执行。"""
    if isinstance(backend, PostgresBackend):
        return _listen(backend, path, changed)
    if isinstance(backend, JsonlBackend | SQLiteBackend):
        try:
            if isinstance(backend, SQLiteBackend):
                return watch_file(backend.database, changed, sqlite=True)
            return watch_file(path.resolve(), changed, sqlite=False)
        except (ImportError, OSError, RuntimeError) as exc:
            _log.warning("无法监听任务变更, 重新打开任务面板时同步。%s", exc)
    return lambda: None


def watch_file(path: Path, changed: Callable[[], None], *, sqlite: bool) -> Callable[[], None]:
    from watchdog.events import FileSystemEvent, FileSystemEventHandler
    from watchdog.observers import Observer
    from watchdog.observers.polling import PollingObserver

    wal = path.with_name(path.name + "-wal") if sqlite else None

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event: FileSystemEvent) -> None:
            if event.is_directory or event.event_type not in {
                "created",
                "modified",
                "deleted",
                "moved",
            }:
                return
            paths = (Path(os.fsdecode(event.src_path)), Path(os.fsdecode(event.dest_path)))
            if database_event_triggers(paths, path, wal):
                changed()

    path.parent.mkdir(parents=True, exist_ok=True)
    observer = Observer()
    if isinstance(observer, PollingObserver):
        raise RuntimeError("当前平台不支持原生文件通知")
    try:
        observer.schedule(Handler(), path.parent)
        observer.start()
    except Exception:
        observer.stop()
        raise

    def stop() -> None:
        if observer.is_alive():
            observer.stop()
            if current_thread() is not observer:
                observer.join()

    return stop


def _listen(
    backend: PostgresBackend, path: Path, changed: Callable[[], None]
) -> Callable[[], None]:
    key = task_channel_key(path)
    stopped = Event()

    def listen() -> None:
        delay = 0.25
        while not stopped.is_set():
            try:
                with backend.listen_tasks() as connection:
                    connection.execute("LISTEN tao_tasks")
                    if stopped.is_set():
                        return
                    # LISTEN 生效后补读, 覆盖启动或断线期间丢失的通知。
                    changed()
                    delay = 0.25
                    while not stopped.is_set():
                        for notice in connection.notifies(timeout=0.25):
                            if stopped.is_set():
                                return
                            if notice.payload == key:
                                changed()
            except Exception as exc:
                if not stopped.is_set():
                    _log.warning("任务通知连接中断, 将重试。%s", type(exc).__name__)
                    stopped.wait(delay)
                    delay = min(delay * 2, 30)

    thread = Thread(target=listen, name="tao-task-listener", daemon=True)
    thread.start()

    def stop() -> None:
        stopped.set()
        if current_thread() is not thread:
            thread.join(timeout=0.4)

    return stop
