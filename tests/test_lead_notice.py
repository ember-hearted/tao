import json
from pathlib import Path

import pytest

from agent.lead import Delivery, LeadStore
from agent.lead_notice import Notice

LEADER = "a" * 32
ORIGIN = json.dumps({"chat": {"key": "bound"}})


def promote(store: LeadStore, origin: str | None = ORIGIN) -> None:
    path = store.directory / f"im-{LEADER}.jsonl"
    store.command(LEADER, {"action": "promote", "path": str(path)}, im_origin=origin)


@pytest.fixture
def store(tmp_path: Path) -> LeadStore:
    store = LeadStore(tmp_path)
    promote(store)
    return store


def report(
    store: LeadStore, entry: str, kind: str, goal: str = "setup", *, key: str = "", text: str = ""
) -> None:
    path = store.directory / f"im-{LEADER}.jsonl"
    item = Delivery(
        entry,
        LEADER,
        path,
        "成员回报",
        0,
        report=True,
        mail=[{"kind": "mail"}],
        notice=Notice(kind, goal, key),
    )
    store.finish(item, text or entry, entry_id=entry)


def test_quiet_deduplicates_but_preserves_web_history(store: LeadStore) -> None:
    report(store, "s", "silent")
    report(store, "p", "progress")
    assert not store.pending_im_reply()
    report(store, "a", "decision", key="restart", text="确认 重启")
    assert store.im_reply_info("a") == ("decision", "")
    store.ack_im_reply("a")
    store = LeadStore(store.directory)
    report(store, "b", "decision", key="restart", text="可以重启吗")
    report(store, "c", "decision", text="确认\n  重启")
    assert not store.pending_im_reply()
    history = store.snapshot(notices=True)["notices"]
    assert isinstance(history, dict)
    assert history["p"] == {"kind": "progress", "goal": "setup", "show": True}
    assert history["s"] == {"kind": "silent", "goal": "setup", "show": False}
    assert history["b"] == {"kind": "decision", "goal": "setup", "show": False}
    report(store, "d", "blocked", key="restart")
    report(store, "e", "decision", "other", key="restart")
    assert store.im_reply_info("d") == ("blocked", "")
    assert store.im_reply_info("e") == ("decision", "")


def test_offline_progress_and_final_preserve_direct_reply(store: LeadStore) -> None:
    store.im_mode(LEADER, "bound", "standard")
    report(store, "p1", "progress")
    report(store, "p2", "progress")
    assert not store.im_reply_info("p1")
    assert store.pending_im_reply() == (LEADER, ORIGIN, "p2", None)
    report(store, "p3", "progress", "other")
    report(store, "q", "decision")
    report(store, "b", "blocked")
    assert not store.im_reply_info("p2")
    path = store.directory / f"im-{LEADER}.jsonl"
    store.finish(Delivery("im", LEADER, path, "用户", 0, report=True), "回答", entry_id="im")
    report(store, "f", "final")
    assert store.im_reply_info("p3") == ("progress", "")
    assert store.im_reply_info("q") is None
    assert store.im_reply_info("b") is None
    assert store.im_reply_info("im") == ("", "")
    assert store.im_reply_info("f") == ("final", "")


def test_throttle_and_card_scope(store: LeadStore, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000
    monkeypatch.setattr("agent.lead_notice.time.time", lambda: now)
    store.im_mode(LEADER, "bound", "standard")
    report(store, "a", "progress")
    store.ack_im_reply("a", "card")
    now += 299
    report(store, "b", "progress")
    assert not store.pending_im_reply()
    report(store, "c", "progress", "other")
    assert store.im_reply_info("c") == ("progress", "")
    now += 1
    store = LeadStore(store.directory)
    report(store, "d", "progress")
    assert store.im_reply_info("d") == ("progress", "card")
    store.ack_im_reply("d", "card")
    report(store, "e", "final")
    assert store.im_reply_info("e") == ("final", "card")
    store.ack_im_reply("e")
    now += 300
    report(store, "f", "progress")
    assert store.im_reply_info("f") == ("progress", "")


def test_verbose_reset_drops_pending_and_stale_cards(store: LeadStore) -> None:
    with pytest.raises(ValueError):
        store.im_mode(LEADER, "bound", "bad")
    store.im_mode(LEADER, "bound", "verbose")
    report(store, "s", "silent")
    report(store, "p", "progress")
    assert store.im_reply_info("s") == ("", "")
    assert store.im_reply_info("p") == ("", "")
    store.im_mode(LEADER, "bound", "quiet")
    assert not store.pending_im_reply()
    store.im_mode(LEADER, "bound", "standard")
    report(store, "old", "progress")
    store.command(LEADER, {"action": "demote"})
    promote(store)
    assert store.im_mode(LEADER, "bound") == "quiet"
    assert not store.pending_im_reply()
    store.ack_im_reply("old", "stale")
    store.im_mode(LEADER, "bound", "standard")
    report(store, "new", "progress")
    assert store.im_reply_info("new") == ("progress", "")
    history = store.snapshot(notices=True)["notices"]
    assert isinstance(history, dict) and "old" in history and "new" in history


def test_web_only_report_does_not_queue_on_later_binding(tmp_path: Path) -> None:
    store = LeadStore(tmp_path)
    promote(store, None)
    report(store, "a", "final")
    promote(store)
    assert not store.pending_im_reply()
    history = store.snapshot(notices=True)["notices"]
    assert isinstance(history, dict) and "a" in history


def test_inflight_progress_keeps_card_when_newer_update_replaces_it(store: LeadStore) -> None:
    store.im_mode(LEADER, "bound", "standard")
    report(store, "first", "progress")
    assert store.im_reply_info("first") == ("progress", "")
    report(store, "latest", "progress")
    store.ack_im_reply("first", "sent-card")
    assert store.im_reply_info("latest") == ("progress", "sent-card")


def test_report_batch_window_does_not_restart_for_each_member(
    store: LeadStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr("agent.lead.time.time", lambda: now)
    for task_id in ("a", "b"):
        state = store.command(LEADER, {"action": "assign", "task_id": task_id, "title": task_id})
        tasks = state["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[-1], dict)
        member = store.claim(task_id, Path(str(tasks[-1]["session_path"])))
        assert member
        store.finish(member, task_id)
        now += 0.25
        assert store.mail_delay() == (0.25 if task_id == "a" else 0)
    turn = store.claim("", store.directory / f"im-{LEADER}.jsonl")
    assert turn and turn.mail and len(turn.mail) == 2
    store.finish(turn, "汇总", entry_id="end")
    assert store.im_reply_info("end") == ("final", "")
