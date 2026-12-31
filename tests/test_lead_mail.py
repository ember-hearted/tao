from pathlib import Path

import pytest

from agent.lead import Delivery, LeadStore
from agent.session import JsonlBackend, SessionStore


def team(root: Path) -> tuple[LeadStore, str, Delivery, Delivery]:
    backend = JsonlBackend(root)
    store = LeadStore(root, backend=backend)
    session = SessionStore(cwd=str(root), backend=backend)
    leader = session.ensure_id()
    store.command(leader, {"action": "promote", "path": str(session.path)})
    members: list[Delivery] = []
    for key in ("one", "two"):
        result = store.command(leader, {"action": "assign", "task_id": key, "title": key})
        rows = result["tasks"]
        assert isinstance(rows, list) and isinstance(rows[-1], dict)
        item = store.claim(key, Path(str(rows[-1]["session_path"])))
        assert item
        members.append(item)
    return store, leader, members[0], members[1]


def test_member_mail_priority_ack_and_scope(tmp_path: Path) -> None:
    store, leader, a, b = team(tmp_path)

    def send(to: str, text: str, priority: str = "normal") -> str:
        return str(
            store.mail(
                a.session_id, {"to": to, "text": text, "priority": priority}, attempt=a.attempt
            )["id"]
        )

    first = send(b.session_id, "first")
    send("two", "second")
    urgent = send("@all", "urgent", "urgent")

    def peek() -> str:
        return str(store.mail(b.session_id, {}, attempt=b.attempt)["messages"])

    items = peek()
    assert items == peek()
    assert items.index(urgent) < items.index(first) < items.index("second")
    store.mail(b.session_id, {"ack": urgent}, attempt=b.attempt)
    assert urgent not in peek()
    assert urgent in str(store.mail(b.session_id, {"all": True}, attempt=b.attempt))
    reply = store.mail(
        b.session_id, {"to": "one", "text": "ok", "reply_to": first}, attempt=b.attempt
    )
    assert reply["thread"] == first
    with pytest.raises(ValueError):
        store.mail("outsider", {"to": "two", "text": "no"})
    with pytest.raises(ValueError):
        send("run:elsewhere", "no")
    with pytest.raises(ValueError):
        store.mail(a.session_id, {"to": "two", "text": "stale"}, attempt=2)
    with pytest.raises(ValueError):
        store.mail(leader, {"ack": first})
    store.finish(a, "done")
    with pytest.raises(ValueError):
        send("two", "late")


def test_wake_running_idle_and_leader(tmp_path: Path) -> None:
    store, leader, a, b = team(tmp_path)
    store.mail(a.session_id, {"to": "two", "text": "during"}, attempt=1)
    assert store.claim("two", b.path) is None
    store.finish(b, "old")
    follow = store.claim("two", b.path)
    assert follow and "during" in follow.text
    store.finish(follow, "new")
    store.mail(a.session_id, {"to": "@idle", "text": "wake"}, attempt=1)
    resumed = store.claim("two", b.path)
    assert resumed and "wake" in resumed.text and "during" not in resumed.text
    assert store.claim("two", b.path) is None
    store.mail(a.session_id, {"to": "@leader", "text": "urgent"}, attempt=1)
    item = store.claim("", Path(str(store.snapshot()["leader_path"])))
    assert item and item.session_id == leader and "urgent" in item.text
