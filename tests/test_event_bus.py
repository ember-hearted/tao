from __future__ import annotations

import asyncio
import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import aclosing, suppress
from multiprocessing import get_context
from pathlib import Path
from typing import Never
from uuid import uuid4

import pytest

from agent.lead import LeadStore, WorkspaceEvent
from agent.session import JsonlBackend
from app.event_bus import EventBus, RemoteFactory, SQLiteEventBus, event_bus_factory, watch_events
from app.lead import LeadService


@pytest.fixture(autouse=True)
def clean_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAO_EVENT_BUS", raising=False)
    monkeypatch.delenv("TAO_EVENT_BUS_URL", raising=False)


def remote_factory(kind: str) -> RemoteFactory:
    variable = "TAO_TEST_PG" if kind == "postgres" else "TAO_TEST_REDIS"
    if not os.getenv(variable):
        pytest.skip(f"{variable} not set")
    factory = event_bus_factory({"event_bus": kind, "event_bus_url": f"${{{variable}}}"})
    assert factory is not None
    return factory


def test_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    assert event_bus_factory({}) is None
    with pytest.raises(ValueError, match="event_bus 应为"):
        event_bus_factory({"event_bus": "unknown"})
    with pytest.raises(ValueError, match="event_bus_url"):
        event_bus_factory({"event_bus": "postgres"})
    with pytest.raises(ValueError, match="event_bus_url") as caught:
        event_bus_factory({"event_bus": "redis", "event_bus_url": "private-token"})
    assert "private-token" not in str(caught.value)
    monkeypatch.setenv("TAO_EVENT_BUS", "sqlite")
    assert event_bus_factory({"event_bus": "redis"}) is None


async def collect(bus: EventBus, after: int, count: int) -> list[WorkspaceEvent]:
    async with asyncio.timeout(5), aclosing(bus.subscribe(after)) as events:
        return [await anext(events) for _ in range(count)]


def pause_in_process(directory: Path, leader: str) -> None:
    LeadStore(directory).command(leader, {"action": "pause"})


@pytest.mark.parametrize("kind", ["sqlite", "postgres", "redis"])
def test_two_hosts_broadcast_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    factory = None if kind == "sqlite" else remote_factory(kind)
    if factory:
        monkeypatch.setenv("TAO_EVENT_BUS", kind)
        variable = "TAO_TEST_PG" if kind == "postgres" else "TAO_TEST_REDIS"
        monkeypatch.setenv("TAO_EVENT_BUS_URL", os.environ[variable])

    async def scenario() -> None:
        backend = JsonlBackend(tmp_path)
        store = LeadStore(tmp_path)
        leader = uuid4().hex
        store.command(leader, {"action": "promote", "path": str(tmp_path / f"{leader}.jsonl")})
        signals = [asyncio.Event(), asyncio.Event()]
        hosts = [
            LeadService(backend, lambda _: asyncio.sleep(0, result=""), changed=signal.set)
            for signal in signals
        ]
        bus = factory(store.event_scope()) if factory else SQLiteEventBus(store)
        for host in hosts:
            host.start()
        try:
            async with asyncio.timeout(12), aclosing(bus.subscribe(0)) as live:
                assert await anext(live) == WorkspaceEvent(1, "promote")
                for signal in signals:
                    await signal.wait()
                    signal.clear()
                second = asyncio.create_task(collect(bus, 1, 2))
                with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
                    await asyncio.get_running_loop().run_in_executor(
                        pool, pause_in_process, tmp_path, leader
                    )
                assert await anext(live) == WorkspaceEvent(2, "pause")
                for signal in signals:
                    await signal.wait()
                store.command(leader, {"action": "resume"})
                assert await anext(live) == WorkspaceEvent(3, "resume")
                expected = [WorkspaceEvent(2, "pause"), WorkspaceEvent(3, "resume")]
                assert await second == expected
            assert await collect(bus, 1, 2) == expected
        finally:
            for host in hosts:
                await host.stop()
            if not isinstance(bus, SQLiteEventBus):
                await bus.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["postgres", "redis"])
def test_overlapping_publishers_replay_and_isolation(kind: str) -> None:
    factory = remote_factory(kind)
    scope = uuid4().hex
    events = [WorkspaceEvent(i, "completed", f"task-{i}") for i in range(1, 520)]

    async def scenario() -> None:
        async with (
            aclosing(factory(scope)) as first,
            aclosing(factory(scope)) as second,
            aclosing(factory(uuid4().hex)) as other,
        ):
            await asyncio.gather(first.publish(events[:280]), second.publish(events[:280]))
            await second.publish(events[250:])
            await first.publish(events[:2])
            assert await first.latest() == len(events)
            assert await other.latest() == 0
            assert await collect(first, 0, len(events)) == events
        async with aclosing(factory(scope)) as restarted:
            assert await collect(restarted, 517, 2) == events[-2:]

    asyncio.run(scenario())


def test_unavailable_remote_follows_local_commits(tmp_path: Path) -> None:
    store = LeadStore(tmp_path)
    leader = uuid4().hex
    store.command(leader, {"action": "promote", "path": str(tmp_path / f"{leader}.jsonl")})

    def offline(scope: str) -> Never:
        raise ConnectionError(scope)

    async def scenario() -> None:
        changed = asyncio.Event()
        watcher = asyncio.create_task(watch_events(store, offline, lambda: 1, changed.set))
        try:
            await asyncio.wait_for(changed.wait(), 3)
            changed.clear()
            store.command(leader, {"action": "pause"})
            await asyncio.wait_for(changed.wait(), 1)
            assert store.snapshot()["paused"]
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

    asyncio.run(scenario())
