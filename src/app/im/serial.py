"""按 key 串行与单通道写入队列."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


async def run_keyed[T](
    chains: dict[str, asyncio.Future[None]],
    key: str,
    operation: Callable[[], Awaitable[T]],
) -> T:
    previous = chains.get(key)
    if previous is not None:
        await asyncio.shield(previous)
    task: asyncio.Future[T] = asyncio.ensure_future(operation())
    settled: asyncio.Future[None] = asyncio.ensure_future(_settle(task))
    chains[key] = settled
    settled.add_done_callback(lambda done: _drop_chain(chains, key, done))
    return await task


async def _settle[T](task: asyncio.Future[T]) -> None:
    try:
        await task
    except BaseException:
        return


def _drop_chain(
    chains: dict[str, asyncio.Future[None]],
    key: str,
    done: asyncio.Future[None],
) -> None:
    if chains.get(key) is done:
        chains.pop(key, None)


class WriteQueue:
    def __init__(self) -> None:
        self._tail: asyncio.Future[None] | None = None

    async def run[T](self, operation: Callable[[], Awaitable[T]]) -> T:
        previous = self._tail
        if previous is not None:
            await asyncio.shield(previous)
        task: asyncio.Future[T] = asyncio.ensure_future(operation())
        settled: asyncio.Future[None] = asyncio.ensure_future(_settle(task))
        self._tail = settled
        settled.add_done_callback(lambda done: self._clear(done))
        return await task

    def _clear(self, done: asyncio.Future[None]) -> None:
        if self._tail is done:
            self._tail = None

    async def drain(self) -> None:
        tail = self._tail
        if tail is not None:
            await asyncio.shield(tail)


__all__ = ("WriteQueue", "run_keyed")
