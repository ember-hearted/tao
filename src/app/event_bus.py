"""按工作区日志序号广播已提交的领队事件。订阅者各自持有游标。"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import aclosing, suppress
from functools import partial
from importlib import import_module
from typing import Protocol

from agent.lead import LeadStore, WorkspaceEvent
from agent.task_notify import watch_file

from .remote_events import PostgresEventBus, RedisEventBus

_log = logging.getLogger(__name__)


class EventBus(Protocol):
    def subscribe(self, after: int) -> AsyncGenerator[WorkspaceEvent]: ...


class RemoteEventBus(EventBus, Protocol):
    async def latest(self) -> int: ...
    async def publish(self, events: Sequence[WorkspaceEvent]) -> None: ...
    async def aclose(self) -> None: ...


type RemoteFactory = Callable[[str], RemoteEventBus]


def event_bus_factory(config: Mapping[str, object]) -> RemoteFactory | None:
    kind = os.getenv("TAO_EVENT_BUS", config.get("event_bus", "sqlite"))
    if kind == "sqlite":
        return None
    if kind not in ("postgres", "pg", "redis"):
        raise ValueError("event_bus 应为 sqlite、postgres 或 redis")
    url = os.getenv("TAO_EVENT_BUS_URL")
    if url is None:
        raw = config.get("event_bus_url")
        url = os.path.expandvars(raw) if isinstance(raw, str) else ""
    if not url.strip():
        raise ValueError(f"{kind} 事件总线需要 event_bus_url")
    if kind == "redis" and not url.startswith(("redis://", "rediss://", "unix://")):
        raise ValueError("Redis 事件总线的 event_bus_url 应以 redis://、rediss:// 或 unix:// 开头")
    try:
        if kind == "redis":
            import_module("redis.asyncio.connection").parse_url(url)
            return partial(RedisEventBus, url)
        import_module("psycopg.conninfo").conninfo_to_dict(url)
        return partial(PostgresEventBus, url)
    except ImportError:
        raise ValueError(f"{kind} 事件总线需要安装 tao-agent[server]") from None
    except Exception:
        raise ValueError(f"{kind} 事件总线的 event_bus_url 无效") from None


class SQLiteEventBus:
    def __init__(self, store: LeadStore) -> None:
        self.store = store

    async def batches(self, after: int) -> AsyncGenerator[list[WorkspaceEvent]]:
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()

        def wake() -> None:
            loop.call_soon_threadsafe(ready.set)

        try:
            stop = watch_file(self.store.database, wake, sqlite=True)
            timeout = 30
        except (ImportError, OSError, RuntimeError):
            stop = None
            timeout = 2
        try:
            while True:
                ready.clear()
                events = await asyncio.to_thread(self.store.events_after, after)
                if events:
                    after = events[-1].sequence
                    yield events
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(ready.wait(), timeout)
        finally:
            if stop:
                stop()

    async def subscribe(self, after: int) -> AsyncGenerator[WorkspaceEvent]:
        async with aclosing(self.batches(after)) as batches:
            async for batch in batches:
                for event in batch:
                    yield event


async def _publish(source: SQLiteEventBus, remote: RemoteEventBus) -> None:
    async with asyncio.timeout(10):
        after = await remote.latest()
    async with aclosing(source.batches(after)) as batches:
        async for batch in batches:
            async with asyncio.timeout(10):
                await remote.publish(batch)


async def _consume(bus: EventBus, after: int, notify: Callable[[], None]) -> None:
    async with aclosing(bus.subscribe(after)) as events:
        async for _ in events:
            notify()


async def watch_events(
    store: LeadStore,
    factory: RemoteFactory | None,
    revision: Callable[[], int],
    notify: Callable[[], None],
) -> None:
    source = SQLiteEventBus(store)
    while True:
        try:
            if factory is None:
                await _consume(source, revision(), notify)
            else:
                if not store.database.exists():
                    async with aclosing(source.subscribe(0)) as events:
                        await anext(events)
                scope = await asyncio.to_thread(store.event_scope)
                async with aclosing(factory(scope)) as remote, asyncio.TaskGroup() as tasks:
                    tasks.create_task(_publish(source, remote))
                    tasks.create_task(_consume(remote, revision(), notify))
        except* Exception as errors:
            cause = errors.exceptions[0]
            _log.warning("工作区事件总线中断, 按本地日志恢复 (%s)", type(cause).__name__)
            notify()
            try:
                async with asyncio.timeout(2):
                    await _consume(source, revision(), notify)
            except TimeoutError:
                pass
            except Exception:
                await asyncio.sleep(2)
