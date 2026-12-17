import os
from uuid import uuid4

import pytest

from ai.redis_relay import RedisRelay
from ai.sse import EventBuffer, EventRelay, WireEvent


@pytest.mark.parametrize("redis", [False, True])
def test_replay_and_draft(redis: bool) -> None:
    relay: EventRelay
    if redis:
        url = os.getenv("TAO_TEST_REDIS")
        if not url:
            pytest.skip("TAO_TEST_REDIS not set")
        relay = RedisRelay(url, prefix=uuid4().hex, size=2)
    else:
        relay = EventBuffer(2)
    for delta in ("A", "B", "C"):
        relay.publish(WireEvent(type="message_update", data={"delta": delta}))
    assert [e.id for e in relay.events_since(0)] == [2, 3]
    assert relay.draft()["text"] == "ABC"
    assert relay.wait_for_events(2, 0.01)
    assert not relay.wait_for_events(3, 0.01)
    relay.publish(WireEvent(type="message_end", data={}))
    assert relay.draft() == {}
    assert relay.latest_id == 4
    relay.close()
    assert relay.closed
