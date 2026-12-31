import asyncio
import json
from pathlib import Path

import pytest

from agent.agent import ManualAbort
from agent.lead import LeadStore, dispatch
from agent.lead_tools import lead_tools
from agent.session import JsonlBackend, SessionStore
from ai.message import JsonValue
from ai.tool import ToolContext


def test_background_notice_scope_and_user_bypass(tmp_path: Path) -> None:
    backend = JsonlBackend(tmp_path)
    session = SessionStore(cwd=str(tmp_path), backend=backend)
    leader = session.ensure_id()
    path = tmp_path / f"im-{leader}.jsonl"
    session.path.rename(path)
    session = SessionStore(path, cwd=str(tmp_path), backend=backend)
    store = LeadStore(tmp_path)
    store.command(
        leader,
        {"action": "promote", "path": str(path)},
        im_origin=json.dumps({"chat": {"key": "bound"}}),
    )
    assert store.im_mode(leader, "bound") == "quiet"
    with pytest.raises(ValueError):
        store.im_mode(leader, "other", "verbose")
    with pytest.raises(ValueError):
        store.im_mode("other", "bound", "verbose")
    notify = lead_tools(session)["lead_notify"]
    assert "lead_notify" not in lead_tools(session, worker=True)
    ctx = ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id=leader)
    args: dict[str, JsonValue] = {"kind": "decision", "goal": "setup", "key": "restart"}
    assert asyncio.run(notify.execute("unbound", args, ctx)).is_error
    workers: list[Path] = []
    for key in ("a", "b", "c", "d"):
        state = store.command(leader, {"action": "assign", "task_id": key, "title": key})
        tasks = state["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[-1], dict)
        workers.append(Path(str(tasks[-1]["session_path"])))
    for key, worker in zip("abcd", workers, strict=True):
        job = store.claim(key, worker)
        assert job
        store.finish(job, "成员内部记录")
        assert store.mail_delay() is not None
        turn = store.claim("", path)
        assert turn and turn.mail
        if key in ("b", "c"):
            token = dispatch.set(turn)
            try:
                assert asyncio.run(
                    notify.execute("invalid", {**args, "kind": "wrong"}, ctx)
                ).is_error
                assert not asyncio.run(notify.execute("mark", args, ctx)).is_error
            finally:
                dispatch.reset(token)
        store.finish(turn, "请确认" + key, entry_id=key)
        notice = store.snapshot(notices=True)["notices"]
        assert isinstance(notice, dict)
        status = notice[turn.key]
        assert isinstance(status, dict)
        assert status["show"] is (key in ("b", "d"))
        pending = store.pending_im_reply()
        if key in ("b", "d"):
            assert pending and pending[2] == key
            store.ack_im_reply(key)
        else:
            assert pending is None
    store.command(leader, {"action": "inbox", "message_id": "question", "text": "再说一遍"})
    assert store.mail_delay() == 0
    direct = store.claim("", path)
    assert direct and not direct.mail
    store.finish(direct, "请确认b", entry_id="direct")
    pending = store.pending_im_reply()
    assert pending and pending[2] == "direct"
    assert store.im_mode(leader, "bound", "verbose") == "verbose"
    store.command(leader, {"action": "demote"})
    assert not store.pending_im_reply()
