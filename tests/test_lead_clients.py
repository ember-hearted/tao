"""共享工作区领队的终端入口。"""

from __future__ import annotations

import asyncio
from io import StringIO
from pathlib import Path

import pytest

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


def test_leader_tools_return_only_relevant_task_details(tmp_path: Path) -> None:
    from agent.agent import ManualAbort
    from agent.lead_tools import lead_tools
    from agent.session import SessionStore
    from ai.message import JsonValue
    from ai.tool import ToolContext

    backend = JsonlBackend(tmp_path)
    session = SessionStore(cwd=str(tmp_path), backend=backend)
    actor = session.ensure_id()
    store = LeadStore(tmp_path, backend=backend)
    store.command(actor, {"action": "promote", "path": str(session.path)})
    tools = lead_tools(session)
    context = ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id=actor)

    def invoke(name: str, **params: JsonValue) -> dict[str, JsonValue]:
        result = asyncio.run(tools[name].execute("call", params, context))
        assert not result.is_error and isinstance(result.structured_content, dict)
        return result.structured_content

    title = "原始菜单需求" * 300
    first = invoke("lead_assign", task_id="menu", label="菜单配置", title=title)
    assert title not in str(first) and "events" not in first
    other = invoke("lead_assign", task_id="lint", title="检查代码", new_reason="与菜单配置无关")
    assert "menu" not in str(other)
    status = invoke("lead_status")
    assert title not in str(status) and "session_path" not in str(status)
    tasks = status["tasks"]
    assert isinstance(tasks, list) and len(tasks) == 2 and isinstance(tasks[0], dict)
    assert tasks[0]["label"] == "菜单配置" and tasks[0]["followup"] == "lead_message"
    detail = invoke("lead_status", task_id="menu")
    assert title in str(detail) and "lint" not in str(detail)
    update = invoke("lead_message", task_id="menu", text="换成中文")
    assert "lint" not in str(update) and title not in str(update)
    updated = update["tasks"]
    assert isinstance(updated, list) and isinstance(updated[0], dict) and updated[0]["has_pending"]


@pytest.mark.parametrize("used", [500, 501])
def test_context_handoff_uses_latest_prompt_and_waits_for_predecessor(
    tmp_path: Path, used: int
) -> None:
    from agent.agent import ManualAbort
    from agent.lead_tools import lead_tools
    from agent.session import SessionStore
    from ai.message import JsonValue, Usage, UserMessage
    from ai.tool import ToolContext
    from tests.test_session_stats import assistant, record_header

    backend = JsonlBackend(tmp_path)
    store = LeadStore(tmp_path, backend=backend)
    leader = SessionStore(cwd=str(tmp_path), backend=backend)
    actor = leader.ensure_id()
    store.command(actor, {"action": "promote", "path": str(leader.path)})
    tasks = store.command(actor, {"action": "assign", "task_id": "menu", "title": "配置菜单"})[
        "tasks"
    ]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    path = Path(str(tasks[0]["session_path"]))
    item = store.claim("menu", path)
    assert item
    worker = SessionStore(path, cwd=str(tmp_path), backend=backend)
    worker.append_message(UserMessage(content="之前的操作记录", timestamp=1))
    record_header(worker, 1000)
    worker.append_message(
        assistant(Usage(input=used - 400, cache_read=400, output=100, total_tokens=used + 100))
    )
    tools = lead_tools(leader)
    ctx = ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id=actor)
    status = asyncio.run(tools["lead_status"].execute("status", {}, ctx)).structured_content
    assert isinstance(status, dict) and isinstance(status["tasks"], list)
    current = status["tasks"][0]
    assert isinstance(current, dict) and current["context_tokens"] == used
    assert current["context_window"] == 1000 and bool(current.get("can_handoff")) == (used > 500)
    args: dict[str, JsonValue] = {"task_id": "rename", "title": "改中文名", "continue_from": "menu"}
    result = asyncio.run(tools["lead_assign"].execute("next", args, ctx))
    rows = store.snapshot()["tasks"]
    assert isinstance(rows, list)
    if used == 500:
        assert result.is_error and len(rows) == 1
        return
    assert not result.is_error, result
    assert len(rows) == 2 and isinstance(rows[1], dict)
    assert rows[1]["deps"] == ["menu"] and rows[1]["session_id"] != item.session_id
    assert not asyncio.run(tools["lead_assign"].execute("again", args, ctx)).is_error
    duplicate = asyncio.run(
        tools["lead_assign"].execute("duplicate", {**args, "task_id": "other"}, ctx)
    )
    assert duplicate.is_error and "rename" in str(duplicate.content)
    detail = asyncio.run(
        tools["lead_status"].execute("detail", {"task_id": "menu"}, ctx)
    ).structured_content
    assert isinstance(detail, dict) and isinstance(detail["tasks"], list)
    source = detail["tasks"][0]
    assert isinstance(source, dict) and source["continued_by"] == "rename"
    assert not source.get("can_handoff")
    new_path = Path(str(rows[1]["session_path"]))
    assert not store.claim("rename", new_path)
    store.finish(item, "已发布 v1")
    next_item = store.claim("rename", new_path)
    assert next_item and "已发布 v1" in next_item.text and "改中文名" in next_item.text
    assert "之前的操作记录" not in next_item.text
    store.finish(next_item, "已改中文")
    backend.touch(new_path)
    backend.set_archived(new_path, True)
    replacement = asyncio.run(tools["lead_assign"].execute("replacement", args, ctx))
    assert not replacement.is_error
    visible = store.snapshot()["tasks"]
    assert isinstance(visible, list) and len(visible) == 2 and isinstance(visible[1], dict)
    assert visible[1]["session_id"] != next_item.session_id
