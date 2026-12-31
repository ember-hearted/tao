"""共享工作区领队的终端入口。"""

from __future__ import annotations

import asyncio
from io import StringIO
from pathlib import Path

from agent.lead import LeadStore
from agent.session import JsonlBackend
from ai.providers.faux import FauxStream
from app.repl import ReplOptions, run_repl
from app.session_layout import scope_session_backend
from app.tui import _LocalClient, _Screen
from app.web import ServeOptions
from app.web.server import build_app


def test_tui_switches_to_existing_leader_without_chat(tmp_path: Path) -> None:
    opts = ServeOptions(
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    app = build_app(opts, stream=FauxStream([]), err=StringIO())
    try:
        client = _LocalClient(app)
        screen = _Screen(client.snapshot())

        def submit(command: str) -> None:
            screen.editor.set_text(command)
            assert screen.key(client, "\r", 24)

        original = screen.snapshot.session_id
        submit("/lead promote")
        assert screen.snapshot.leader, screen.notice
        assert "领队" in screen.frame(100, 24)
        submit("/new")
        assert screen.snapshot.session_id != original
        assert not screen.snapshot.leader
        submit("/lead promote")
        assert not client.snapshot().leader
        submit("/lead")
        assert screen.snapshot.session_id == original
        submit("/lead pause")
        submit("/lead ungroup")
        assert app.lead_status()["group_completed"] is False
        submit("/lead group")
        assert app.lead_status()["group_completed"] is True
        submit("/lead status")
        assert screen.panel and "暂停" in screen.panel.text
        screen.key(client, "\x1b", 24)
        submit("/lead mail")
        assert screen.panel and "暂无团队消息" in screen.panel.text
        screen.key(client, "\x1b", 24)
        submit("/lead resume")
        submit("/lead demote")
        assert not screen.snapshot.leader
        assert not screen.snapshot.messages
        assert not any(row.get("leader") for row in client.sessions())
    finally:
        app.close()


def test_repl_switch_and_demote_do_not_consume_turns(tmp_path: Path) -> None:
    options = ReplOptions(
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    backend, _ = scope_session_backend(options.session_backend, tmp_path)
    lead = LeadStore(backend.directory)

    def run(*commands: str) -> str:
        out, err = StringIO(), StringIO()
        inputs = iter([*commands, "/quit"])
        result = asyncio.run(
            run_repl(
                options, stream=FauxStream([]), input_fn=lambda _: next(inputs), out=out, err=err
            )
        )
        assert result == 0 and not err.getvalue()
        return out.getvalue()

    assert "升格" in run("/lead promote")
    original = lead.leader_id
    assert original
    assert original in run("/lead", "/lead pause", "/lead status")
    assert lead.snapshot()["paused"] is True
    assert "降格" in run("/lead enter", "/lead resume", "/lead demote")
    assert lead.leader_id is None


def test_lead_reports_are_not_editable_or_rewindable(tmp_path: Path) -> None:
    import pytest

    from agent.compaction import default_summarizer, user_turn
    from agent.session import SessionError, SessionStore
    from ai.message import UserMessage

    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    human = UserMessage(content="验证配置", timestamp=1)
    request = session.append_message(human)
    mail = UserMessage(content="配置正确", timestamp=2, lead_mail=[{"text": "配置正确"}])
    report = session.append_message(mail)
    assert user_turn(human)
    assert not user_turn(mail)
    assert "User: 配置正确" not in default_summarizer([human, mail])
    with pytest.raises(SessionError):
        session.edit_user_message(report.id, "新的用户要求")
    with pytest.raises(SessionError):
        session.rewind_user_message(report.id)
    assert session.history_messages() == [human, mail]
    session.rewind_user_message(request.id)
    assert session.history_messages() == []


def test_lead_reports_render_as_notes_between_answers() -> None:
    from app.client import Row, Snapshot
    from app.tui_menu import rewind_choices

    rows: list[Row] = [
        {"role": "user", "entry_id": "request", "text": "验证配置"},
        {"role": "assistant", "text": "任务已分派"},
        {
            "role": "user",
            "entry_id": "notice",
            "text": "",
            "lead_mail": [
                {"task_id": "check", "text": "配置正确", "kind": "completed"},
                {"task_id": "build", "text": "缺少依赖", "kind": "failed"},
            ],
        },
        {"role": "assistant", "text": "等待处理"},
        {"role": "user", "entry_id": "next", "text": "继续"},
    ]
    screen = _Screen(Snapshot("session", ".", "demo", False, "", rows, "", None, [], ""))
    frame = screen.frame(100, 24)
    assert "[图片]" not in frame
    assert "2 条成员回报" in frame and "1 失败" in frame
    assert frame.index("任务已分派") < frame.index("成员回报") < frame.index("等待处理")
    assert "配置正确" not in frame
    assert [c.value for c in rewind_choices(rows)] == ["next", "request"]
    screen.expand_tools = True
    expanded = screen.frame(100, 24)
    assert "配置正确" in expanded and "缺少依赖" in expanded
