import asyncio
import os
from uuid import uuid4

import pytest

from tao.app.relay import MemoryRelay, RedisRelay


@pytest.mark.parametrize("backend", ["memory", "redis"])
async def test_replay(backend):
    url = os.getenv("TAO_TEST_REDIS")
    key = uuid4().hex
    if backend == "redis":
        if not url:
            pytest.skip("set TAO_TEST_REDIS")
        writer = RedisRelay(url, capacity=2, ttl=30)
        reader = RedisRelay(url, capacity=2, ttl=30)
    else:
        reader = writer = MemoryRelay(2)
    try:
        with pytest.raises(KeyError):
            await reader.read(key, 0)
        await writer.open(key)
        assert not (await reader.read(key, 0)).done
        waiting = asyncio.create_task(reader.read(key, 0, True))
        await asyncio.sleep(0.01)
        await writer.publish(key, {"type": "first"})
        assert (await asyncio.wait_for(waiting, 2)).rows == [{"type": "first"}]
        for i in (2, 3):
            await writer.publish(key, {"type": i})
        with pytest.raises(ValueError):
            await reader.read(key, 0)
        with pytest.raises(ValueError):
            await reader.read(key, 4)
        await writer.finish(key)
        page = await reader.read(key, 1)
        assert page.done and page.rows == [{"type": 2}, {"type": 3}]
        assert not (await reader.read(key, 3)).rows
    finally:
        await writer.discard(key)
        await writer.close()
        if reader is not writer:
            await reader.close()
