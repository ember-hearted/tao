import os
from uuid import uuid4

import pytest

from ai.redis_relay import RedisRelay
from ai.sse import EventBuffer, EventRelay, WireEvent


def test_incremental_replay_and_draft_snapshots() -> None:
    relay = EventBuffer(3)
    for index in range(6):
        relay.publish(WireEvent(type="message_update", data={"thinking": str(index)}))
    snapshot = relay.draft()
    relay.publish(WireEvent(type="message_update", data={"delta": "正文"}))
    assert snapshot == {"thinking": "012345", "text": ""}
    assert relay.draft() == {"thinking": "012345", "text": "正文"}
    for cursor in (-1, 0, 4, 5, 6, 7, 8):
        assert [e.id for e in relay.events_since(cursor)] == [i for i in (5, 6, 7) if i > cursor]
    relay.publish(WireEvent(type="session_changed", data={}))
    assert relay.draft() == {}
    assert snapshot["thinking"] == "012345"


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
