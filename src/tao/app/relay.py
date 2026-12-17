"""Replayable, single-writer channels. Cursors are scoped to run and wire format."""

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Page:
    seq: int
    rows: list[dict]
    done: bool


class Relay(Protocol):
    async def open(self, key: str) -> None: ...
    async def publish(self, key: str, event: dict) -> None: ...
    async def finish(self, key: str) -> None: ...
    async def read(self, key: str, since: int, wait: bool = False) -> Page: ...
    async def discard(self, key: str) -> None: ...
    async def close(self) -> None: ...


class Channel:
    def __init__(self, capacity):
        self.rows = deque(maxlen=capacity)
        self.seq = 0
        self.done = False
        self.changed = asyncio.Condition()


class MemoryRelay:
    def __init__(self, capacity=1000):
        if capacity < 1:
            raise ValueError("capacity")
        self.capacity = capacity
        self.channels = {}

    async def open(self, key):
        self.channels[key] = Channel(self.capacity)

    async def publish(self, key, event):
        c = self.channels[key]
        async with c.changed:
            c.rows.append(event)
            c.seq += 1
            c.changed.notify_all()

    async def finish(self, key):
        c = self.channels[key]
        async with c.changed:
            c.done = True
            c.changed.notify_all()

    async def read(self, key, since, wait=False):
        c = self.channels[key]
        async with c.changed:
            if wait and since == c.seq and not c.done:
                try:
                    await asyncio.wait_for(c.changed.wait(), 15)
                except TimeoutError:
                    pass
            offset = since - c.seq + len(c.rows)
            if not 0 <= offset <= len(c.rows):
                raise ValueError("cursor")
            return Page(c.seq, list(c.rows)[offset:], c.done)

    async def discard(self, key):
        self.channels.pop(key, None)

    async def close(self):
        self.channels.clear()


class RedisRelay:
    def __init__(self, url, *, namespace="tao", capacity=1000, ttl=3600):
        from redis.asyncio import Redis

        if ttl < 1 or capacity < 1:
            raise ValueError("invalid retention")
        self.client = Redis.from_url(url, decode_responses=True)
        self.namespace, self.capacity, self.ttl = namespace, capacity, ttl

    def keys(self, key):
        prefix = f"{self.namespace}:{{{key}}}"
        return prefix + ":state", prefix + ":rows"

    async def open(self, key):
        state, rows = self.keys(key)
        p = self.client.pipeline()
        p.delete(rows)
        p.hset(state, mapping={"seq": 0, "done": 0})
        p.expire(state, self.ttl)
        await p.execute()

    async def publish(self, key, event):
        state, rows = self.keys(key)
        p = self.client.pipeline()
        p.hincrby(state, "seq", 1)
        p.rpush(rows, json.dumps(event, ensure_ascii=False))
        p.ltrim(rows, -self.capacity, -1)
        p.expire(rows, self.ttl)
        p.expire(state, self.ttl)
        await p.execute()

    async def finish(self, key):
        state, rows = self.keys(key)
        p = self.client.pipeline()
        p.hset(state, "done", 1)
        p.expire(rows, self.ttl)
        p.expire(state, self.ttl)
        await p.execute()

    async def read(self, key, since, wait=False):
        state, rows = self.keys(key)
        for _ in range(151 if wait else 1):
            values = await self.client.hmget(state, "seq", "done")
            if None in values:
                raise KeyError(key)
            seq, done = map(int, values)
            if not 0 <= seq - since <= self.capacity:
                raise ValueError("cursor")
            if seq != since or done or not wait:
                break
            await asyncio.sleep(0.1)
        if seq == since:
            return Page(seq, [], bool(done))
        # Take metadata and frames in the same transaction while the writer advances.
        p = self.client.pipeline()
        p.hmget(state, "seq", "done")
        p.lrange(rows, 0, -1)
        values, frames = await p.execute()
        if None in values:
            raise KeyError(key)
        seq, done = map(int, values)
        offset = since - seq + len(frames)
        if not 0 <= offset <= len(frames):
            raise ValueError("cursor")
        return Page(seq, [json.loads(f) for f in frames[offset:]], bool(done))

    async def discard(self, key):
        pass

    async def close(self):
        await self.client.aclose()


async def stream(relay, key, since, page):
    while True:
        for event in page.rows:
            since += 1
            yield f"id: {since}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
        if page.done:
            return
        if not page.rows:
            yield ": keep-alive\n\n"
        try:
            page = await relay.read(key, since, True)
        except (KeyError, ValueError):
            yield "event: gap\ndata: {}\n\n"
            return
