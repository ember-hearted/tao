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
        submit("/lead status")
        assert screen.panel and "暂停" in screen.panel.text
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
