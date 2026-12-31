from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from importlib import import_module
from typing import Any

from agent.lead import WorkspaceEvent

_BATCH = 256
_SCHEMA = """
CREATE TABLE IF NOT EXISTS tao_workspace_events (
    scope text NOT NULL,
    sequence bigint NOT NULL,
    kind text NOT NULL,
    task_id text NOT NULL,
    PRIMARY KEY (scope, sequence)
)
"""


_PUBLISH = """
WITH added AS (
    INSERT INTO tao_workspace_events(scope, sequence, kind, task_id)
    SELECT %s, * FROM unnest(%s::bigint[], %s::text[], %s::text[])
    ON CONFLICT DO NOTHING
    RETURNING sequence
)
SELECT pg_notify(%s, '') WHERE EXISTS (SELECT FROM added)
"""


class PostgresEventBus:
    def __init__(self, dsn: str, scope: str) -> None:
        self._dsn = dsn
        self._scope = scope
        self._channel = "tao_workspace_" + scope[:48]
        self._ready = False

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[Any]:
        connect = import_module("psycopg").AsyncConnection.connect
        async with await connect(self._dsn, autocommit=True, connect_timeout=3) as db:
            if not self._ready:
                async with db.transaction():
                    await db.execute(
                        "SELECT pg_advisory_xact_lock(hashtext('tao_workspace_events'))"
                    )
                    await db.execute(_SCHEMA)
                self._ready = True
            yield db

    async def latest(self) -> int:
        async with self._connection() as db:
            cursor = await db.execute(
                "SELECT COALESCE(max(sequence), 0) FROM tao_workspace_events WHERE scope=%s",
                (self._scope,),
            )
            return int((await cursor.fetchone())[0])

    async def publish(self, events: Sequence[WorkspaceEvent]) -> None:
        if not events:
            return
        async with self._connection() as db:
            await db.execute(
                _PUBLISH,
                (
                    self._scope,
                    [event.sequence for event in events],
                    [event.kind for event in events],
                    [event.task_id for event in events],
                    self._channel,
                ),
            )

    async def subscribe(self, after: int) -> AsyncGenerator[WorkspaceEvent]:
        sql = import_module("psycopg.sql")
        async with self._connection() as db:
            await db.execute(sql.SQL("LISTEN {}").format(sql.Identifier(self._channel)))
            while True:
                cursor = await db.execute(
                    "SELECT sequence, kind, task_id FROM tao_workspace_events "
                    "WHERE scope=%s AND sequence>%s ORDER BY sequence LIMIT %s",
                    (self._scope, after, _BATCH),
                )
                rows = await cursor.fetchall()
                for after, kind, task_id in rows:
                    yield WorkspaceEvent(after, kind, task_id)
                if not rows:
                    async for _ in db.notifies(stop_after=1, timeout=30):
                        pass

    async def aclose(self) -> None:
        pass


_APPEND = """
local tail = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local last = #tail == 0 and '0' or string.match(tail[1][1], '^%d+')
for i = 1, #ARGV, 3 do
  local seq = ARGV[i]
  if #seq > #last or (#seq == #last and seq > last) then
    redis.call('XADD', KEYS[1], seq .. '-0', 'kind', ARGV[i+1], 'task_id', ARGV[i+2])
    last = seq
  end
end
"""


class RedisEventBus:
    def __init__(self, url: str, scope: str) -> None:
        self._stream = f"tao:workspace:{scope}:events"
        self._redis: Any = import_module("redis.asyncio").Redis.from_url(
            url, decode_responses=True, protocol=2, socket_connect_timeout=3, socket_timeout=10
        )

    async def latest(self) -> int:
        rows = await self._redis.xrevrange(self._stream, count=1)
        return int(rows[0][0].split("-")[0]) if rows else 0

    async def publish(self, events: Sequence[WorkspaceEvent]) -> None:
        if events:
            args = [v for e in events for v in (str(e.sequence), e.kind, e.task_id)]
            await self._redis.eval(_APPEND, 1, self._stream, *args)

    async def subscribe(self, after: int) -> AsyncGenerator[WorkspaceEvent]:
        while True:
            streams = await self._redis.xread(
                {self._stream: f"{after}-0"}, count=_BATCH, block=5000
            )
            for _, rows in streams:
                for key, fields in rows:
                    after = int(key.split("-")[0])
                    yield WorkspaceEvent(after, fields["kind"], fields["task_id"])

    async def aclose(self) -> None:
        await self._redis.aclose()
