import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent.lead import Delivery, LeadStore
from agent.session import JsonlBackend, SessionStore
from ai.message import JsonValue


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


def test_archived_member_cannot_be_woken_by_mail(tmp_path: Path) -> None:
    store, leader, a, b = team(tmp_path)
    store.finish(a, "done")
    assert store.backend
    store.backend.touch(a.path)
    store.backend.set_archived(a.path, True)
    assert store.mail(leader, {})["members"] == [b.key]
    with pytest.raises(ValueError):
        store.mail(leader, {"to": "@idle", "text": "继续"})
    store.backend.set_archived(a.path, False)
    assert store.mail(leader, {"to": "@idle", "text": "继续"})["recipients"] == 1


def test_question_waits_for_matching_decision(tmp_path: Path) -> None:
    store, leader, a, b = team(tmp_path)
    gate = store.ask(a, "用哪种格式?")["gate_id"]
    store.finish(a, "等待答复")
    assert store.has_work(a.path)
    assert store.claim("one", a.path) is None
    question = store.claim("", Path(str(store.snapshot()["leader_path"])))
    assert question and "用哪种格式" in question.text
    store.finish(question, "收到")
    store.mail(b.session_id, {"to": "one", "text": "另一条消息"}, attempt=1)
    assert store.claim("one", a.path) is None
    answer = {"action": "decide", "task_id": "one", "text": "JSON", "gate_id": gate}
    with pytest.raises(ValueError):
        store.command(leader, {**answer, "gate_id": "old"})
    with pytest.raises(ValueError):
        store.command(b.session_id, answer)
    store.command(leader, answer)
    resumed = store.claim("one", a.path)
    assert resumed and "JSON" in resumed.text and "另一条消息" in resumed.text
    with pytest.raises(ValueError):
        store.command(leader, answer)
    store.finish(resumed, "done")
    store.command(leader, {"action": "gate", "task_id": "two", "text": "等待确认"})
    store.finish(b, "not done")
    assert not store.claim("two", b.path)
    store.command(leader, {"action": "cancel", "task_id": "two"})
    assert not store.has_work(b.path)


def test_retry_mail_and_worktree_isolation(tmp_path: Path) -> None:
    store, leader, a, b = team(tmp_path)
    for item in (a, b):
        session = SessionStore(item.path, cwd=str(tmp_path / item.key), backend=store.backend)
        assert session.ensure_id() == item.session_id
    with pytest.raises(ValueError):
        store.mail(a.session_id, {"to": "@worktree", "text": "private"}, attempt=1)
    store.finish(b, "ready")
    store.mail(a.session_id, {"to": "two", "text": "must survive"}, attempt=1)
    turn = store.claim("two", b.path)
    assert turn and "must survive" in turn.text and turn.mail
    store.finish(turn, "network error", error=True)
    store.command(leader, {"action": "retry", "task_id": "two"})
    retry = store.claim("two", b.path)
    assert retry and "must survive" in retry.text


def legacy_parent(store: LeadStore, parent: str, child: str) -> None:
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute("UPDATE task SET parent_id=? WHERE id=?", (parent, child))


def test_legacy_nested_assignment_cancel_and_join(tmp_path: Path) -> None:
    store, leader, a, _ = team(tmp_path)

    def child(parent: Delivery, key: str) -> Delivery:
        store.command(leader, {"action": "assign", "task_id": key, "title": "verify"})
        legacy_parent(store, parent.key, key)
        rows = store.snapshot()["tasks"]
        assert isinstance(rows, list) and isinstance(rows[-1], dict)
        item = store.claim(key, Path(str(rows[-1]["session_path"])))
        assert item
        return item

    c = child(a, "child")
    store.finish(a, "waiting")
    assert not store.claim("one", a.path)
    store.finish(c, "child result")
    resumed = store.claim("one", a.path)
    assert resumed and "child result" in resumed.text
    d = child(resumed, "child2")
    store.command(leader, {"action": "cancel", "task_id": a.key})
    store.finish(d, "stale")
    assert not store.has_work(d.path)


def test_cancel_failed_child_keeps_report_without_duplicate_notice(tmp_path: Path) -> None:
    store, leader, parent, _ = team(tmp_path)
    store.command(leader, {"action": "assign", "task_id": "build", "title": "构建"})
    legacy_parent(store, parent.key, "build")
    rows = store.command(
        leader, {"action": "assign", "task_id": "check", "title": "检查", "deps": ["build"]}
    )["tasks"]
    assert isinstance(rows, list) and isinstance(rows[-2], dict) and isinstance(rows[-1], dict)
    build = store.claim("build", Path(str(rows[-2]["session_path"])))
    assert build
    check_path = Path(str(rows[-1]["session_path"]))
    store.finish(parent, "等待构建")
    store.finish(build, "缺少配置", error=True)
    cancel: dict[str, JsonValue] = {
        "action": "cancel",
        "task_id": "build",
        "expected_status": "failed",
        "expected_attempts": 1,
    }
    state = store.command(leader, cancel)
    tasks = state["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[-2], dict)
    assert tasks[-2]["status"] == "cancelled"
    assert not store.claim("check", check_path)
    events = state["events"]
    assert isinstance(events, list)
    failure = next(e for e in events if isinstance(e, dict) and e["kind"] == "failed")
    assert store.read_report(leader, failure["report_id"])["text"] == "缺少配置"
    resumed = store.claim(parent.key, parent.path)
    assert resumed and "缺少配置" in resumed.text and "已取消" not in resumed.text
    store.finish(resumed, "已知悉")
    store.command(leader, {"action": "retry", "task_id": "build"})
    with pytest.raises(ValueError, match="状态已变化"):
        store.command(leader, cancel)
    retry = store.claim("build", build.path)
    assert retry and retry.attempt == 2
    store.finish(retry, "已构建")
    assert store.claim("check", check_path)


def test_permission_escalation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from agent.lead import dispatch
    from agent.lead_review import review
    from agent.permissions import ConfirmationUnavailable
    from app.web.interactions import WebInteraction

    store, leader, a, b = team(tmp_path)

    async def exercise() -> None:
        interaction = WebInteraction()
        dispatch.set(a)
        for allow in (False, True):
            monkeypatch.setenv("TAO_LEAD_APPROVAL_TOOLS", "write" if allow else "")
            future = asyncio.create_task(interaction.confirm("write", {"path": "local"}))
            await asyncio.sleep(0)
            pending = interaction.pending
            assert pending
            ident = pending.id
            params: dict[str, JsonValue] = {
                "request_id": ident,
                "decision": "allow_once",
                "reason": "reviewed",
            }
            with pytest.raises(ValueError):
                review(store, b.session_id, params)
            if allow:
                assert review(store, leader, {"request_id": ident})["arguments"] == {
                    "path": "local"
                }
                review(store, leader, params)
                assert await future
            else:
                with pytest.raises(ValueError):
                    review(store, leader, params)
                review(store, leader, {**params, "decision": "deny"})
                with pytest.raises(ConfirmationUnavailable, match="reviewed"):
                    await future
            with pytest.raises(ValueError):
                review(store, leader, params)

    asyncio.run(exercise())
