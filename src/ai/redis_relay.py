"""Redis Stream 中继. 一个命名空间对应一个独立的 Web 事件源."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, replace
from importlib import import_module
from typing import Any

from .sse import DEFAULT_BUFFER_SIZE, WireEvent, draft_change

# 在同一次 Redis 调用中分配游标、追加帧并更新草稿, 读者不会看到半次发布.
_PUBLISH = """
local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local id = 1
if #last > 0 then id = tonumber(string.match(last[1][1], '^%d+')) + 1 end
redis.call('XADD', KEYS[1], 'MAXLEN', ARGV[1], id .. '-0', 'frame', ARGV[2])
if ARGV[3] == 'clear' then
  redis.call('DEL', KEYS[2])
elseif ARGV[3] == 'append' then
  local text = redis.call('HGET', KEYS[2], 'text') or ''
  local thinking = redis.call('HGET', KEYS[2], 'thinking') or ''
  redis.call('HSET', KEYS[2], 'text', text .. ARGV[4], 'thinking', thinking .. ARGV[5])
  redis.call('EXPIRE', KEYS[2], 3600)
end
return id
"""


class RedisRelay:
    def __init__(self, url: str, *, prefix: str, size: int = DEFAULT_BUFFER_SIZE) -> None:
        if not prefix or size <= 0:
            raise ValueError("Redis 中继需要非空 prefix 和正数 size")
        self._db: Any = import_module("redis").Redis.from_url(url, decode_responses=True)
        self._frames = f"tao:{{{prefix}}}:frames"
        self._draft = f"tao:{{{prefix}}}:draft"
        self._size = size
        self._closed = threading.Event()

    def publish(self, event: WireEvent) -> WireEvent:
        if self.closed:
            raise RuntimeError("事件缓冲已关闭")
        change = draft_change(event)
        action = "none" if change is None else "append" if change else "clear"
        delta = change or {}
        number = self._db.eval(
            _PUBLISH,
            2,
            self._frames,
            self._draft,
            self._size,
            json.dumps(asdict(event), ensure_ascii=False),
            action,
            delta.get("text", ""),
            delta.get("thinking", ""),
        )
        return replace(event, id=int(number))

    def events_since(self, event_id: int) -> list[WireEvent]:
        rows = self._db.xrange(self._frames, min=f"{event_id + 1}-0")
        events: list[WireEvent] = []
        for key, fields in rows:
            data = json.loads(fields["frame"])
            data["id"] = int(key.split("-")[0])
            events.append(WireEvent(**data))
        return events

    def draft(self) -> dict[str, str]:
        return self._db.hgetall(self._draft)

    @property
    def latest_id(self) -> int:
        last = self._db.xrevrange(self._frames, count=1)
        return int(last[0][0].split("-")[0]) if last else 0

    def wait_for_events(self, event_id: int, timeout: float) -> bool:
        if self.closed or timeout <= 0:
            return self.closed or self.latest_id > event_id
        return (
            bool(
                self._db.xread(
                    {self._frames: f"{event_id}-0"}, count=1, block=max(1, int(timeout * 1000))
                )
            )
            or self.closed
        )

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        self._closed.set()
        self._db.close()
