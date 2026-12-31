import asyncio
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from agent.agents import AgentRegistryError
from agent.general import GeneralAgent
from agent.lead import LeadStore
from agent.session import JsonlBackend, SessionStore
from agent.sql_sessions import SQLiteBackend
from ai.message import JsonValue, ToolCall, ToolResultMessage, Usage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamDone, StreamRequest, TextDelta
from app.web import ServeOptions, WebApp, WebRequestError
from app.web.server import build_app


def wait_for_turns(app: WebApp, stream: FauxStream, count: int) -> None:
    deadline = time.monotonic() + 5
    while app.running or len(stream.requests) < count:
        assert time.monotonic() < deadline, app.lead_status()
        time.sleep(0.01)


def test_leader_dispatch_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    backend = JsonlBackend(tmp_path / "sessions")
    options = ServeOptions(
        provider="faux", model="faux-1", cwd=str(tmp_path), session_backend=backend
    )
    args: dict[str, JsonValue] = {"task_id": "verify", "title": "请验证配置"}
    assign = ToolCall(id="t1", name="lead_assign", arguments=args)
    stream = FauxStream(
        [FauxStep(tool_calls=(assign,), stop_reason="toolUse"), FauxStep(text="已排队")]
    )
    app = build_app(options, stream=stream)
    path = app.session_path
    assert path
    try:
        app.lead_command({"action": "promote", "path": path})
        app.lead_command({"action": "pause", "path": path})
        app.chat("验证配置")
        wait_for_turns(app, stream, 2)
        assert {t.name for t in stream.requests[0].tools} == {
            "lead_review",
            "lead_gate",
            "lead_decide",
            "lead_send",
            "lead_ack",
            "lead_mailbox",
            "lead_status",
            "lead_read_report",
            "lead_assign",
            "lead_message",
            "lead_retry",
            "lead_cancel",
            "workspace_note_read",
            "workspace_note_update",
        }
        status = app.lead_status()
        assert status["leader_usage"] == {"total": 0, "turns": 1, "steps": 2}
        tasks = status["tasks"]
        assert isinstance(tasks, list) and len(tasks) == 1, stream.requests[-1].messages
        assert app.lead_command({"action": "assign", "path": path, **args})["tasks"] == tasks
    finally:
        app.close()

    class ChunkedResponse(FauxStream):
        def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
            for chunk in super().__call__(request):
                if isinstance(chunk, StreamDone):
                    for i in range(0, len(chunk.content), 512):
                        yield TextDelta(text=chunk.content[i : i + 512])
                    yield replace(chunk, usage=Usage(input=12, output=4, cache_read=8))

    result = "**配置正确**\n" + "验证" * 10000 + "完整证据"
    stream = ChunkedResponse(
        [
            FauxStep(text=result),
            FauxStep(text="已核验"),
            FauxStep(text="已检查证据"),
            FauxStep(text="复核完成"),
        ]
    )
    app = build_app(replace(options, session_path=path), stream=stream)
    try:
        assert app.lead_status()["paused"]
        app.lead_command({"action": "resume", "path": path})
        wait_for_turns(app, stream, 2)
        worker_tools = {t.name for t in stream.requests[0].tools}
        assert {"bash", "lead_send", "lead_mailbox", "workspace_note_read"} <= worker_tools
        assert "workspace_note_update" not in worker_tools
        assert "dispatch verify:1" in str(stream.requests[0].messages)
        assert "配置正确" in str(stream.requests[1].messages)
        assert "完整证据" not in str(stream.requests[1].messages)
        assert "Report only new conclusions" in str(stream.requests[1].messages)
        assert "bash" not in {t.name for t in stream.requests[1].tools}
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        assert tasks[0]["status"] == "completed"
        assert app.lead_status()["group_completed"] is True
        ungrouped = app.lead_command({"action": "ungroup", "path": path})
        assert ungrouped["group_completed"] is False
        assert ungrouped["tasks"] == tasks
        with pytest.raises(WebRequestError, match="只有当前工作区领队"):
            app.lead_command({"action": "group", "path": tasks[0]["session_path"]})
        grouped = app.lead_command({"action": "group", "path": path})
        assert grouped["group_completed"] is True
        assert grouped["tasks"] == tasks
        assert tasks[0]["usage"] == {"total": 24, "turns": 1, "steps": 1}
        assert app.lead_status()["leader_usage"] == {"total": 24, "turns": 2, "steps": 3}
        assert "title" not in tasks[0]
        spec = app.lead_command({"path": path, "action": "read_task", "task_id": "verify"})
        assert spec["text"] == args["title"]
        member = SessionStore(str(tasks[0]["session_path"]), cwd=str(tmp_path), backend=backend)
        assert member.ensure_id() == tasks[0]["session_id"]
        assert tasks[0]["result"] == "配置正确"
        report_id = tasks[0]["report_id"]
        command: dict[str, JsonValue] = {
            "action": "read_report",
            "report_id": report_id,
            "path": path,
        }
        page = app.lead_command(command)
        tail = app.lead_command({**command, "offset": page["next_offset"]})
        assert str(page["text"]) + str(tail["text"]) == result
        assert tail["next_offset"] is None
        history = app.history()["messages"]
        assert isinstance(history, list)
        cards = [m for m in history if isinstance(m, dict) and m.get("lead_mail")]
        assert len(cards) == 1 and str(report_id) in str(cards[0])
        assert "完整证据" not in str(history)

        app.lead_command(
            {
                "action": "assign",
                "path": path,
                "task_id": "followup",
                "title": "复核证据",
                "deps": ["verify"],
            }
        )
        wait_for_turns(app, stream, 4)
        assert any(
            isinstance(m, UserMessage) and isinstance(m.content, str) and result in m.content
            for m in stream.requests[2].messages
        )
        assert "完整证据" not in str(stream.requests[3].messages)
        state = app.lead_status()["tasks"]
        assert isinstance(state, list) and isinstance(state[1], dict)
        worker = app.history(str(state[1]["session_path"]))["messages"]
        assert "已附带 1 项前置回报" in str(worker)
        assert "完整证据" not in str(worker)
        app.archive_session({"path": str(member.path)}, archived=True)
        with pytest.raises(WebRequestError, match="原会话不可用"):
            app.lead_command(command)
        app.lead_command({"action": "demote", "path": path})
        assert isinstance(app.runtime, GeneralAgent)
        assert "bash" in app.runtime.tool_names
        assert "已核验" in str(app.runtime.messages)
    finally:
        app.close()


@pytest.mark.parametrize("storage", ["jsonl", "sqlite"])
def test_new_leader_after_archiving_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, storage: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / "sessions"
    backend = (
        JsonlBackend(directory)
        if storage == "jsonl"
        else SQLiteBackend(tmp_path / "sessions.db", directory=directory)
    )
    options = ServeOptions(
        provider="faux", model="faux-1", cwd=str(tmp_path), session_backend=backend
    )
    stream = FauxStream([FauxStep(text="已核对"), FauxStep(text="收到")])
    app = build_app(options, stream=stream)
    try:
        leader = app.session_path
        assert leader
        app.lead_command({"action": "promote", "path": leader})
        app.lead_command(
            {"action": "assign", "path": leader, "task_id": "check", "title": "核对配置"}
        )
        wait_for_turns(app, stream, 2)
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        worker = str(tasks[0]["session_path"])
        app.lead_command({"action": "demote", "path": leader})
        app.archive_session({"path": worker}, archived=True)
        app.archive_session({"path": leader}, archived=True)
    finally:
        app.close()

    stream = FauxStream([FauxStep(text="新结果"), FauxStep(text="收到新结果")])
    app = build_app(options, stream=stream)
    try:
        new_leader = app.session_path
        assert new_leader and new_leader != leader
        state = app.lead_command({"action": "promote", "path": new_leader})
        assert state["tasks"] == []
        events = state["events"]
        assert isinstance(events, list) and all(
            isinstance(e, dict) and not e["task_id"] for e in events
        )
        assert app.lead_events(str(state["revision"]), "reports")["events"] == []
        app.archive_session({"path": worker}, archived=False)
        assert app.lead_status()["tasks"] == tasks
        app.archive_session({"path": worker}, archived=True)
        assert state["paused"] is False
        app.lead_command(
            {"action": "assign", "path": new_leader, "task_id": "check", "title": "重新核对"}
        )
        wait_for_turns(app, stream, 2)
        current = app.lead_status()["tasks"]
        assert isinstance(current, list) and len(current) == 1 and isinstance(current[0], dict)
        assert current[0]["session_path"] != worker
        assert current[0]["result"] == "新结果"
        assert current[0]["attempts"] == 1
    finally:
        app.close()


def test_assign_existing_session_preserves_foreground_and_latest_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setenv("HOME", str(tmp_path))
    opts = ServeOptions(
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    stream = FauxStream(
        [FauxStep(text=text) for text in ("已有线索", "已复现", "已收到", "收到补充")]
    )
    app = build_app(opts, stream=stream)
    try:
        worker = app.session_path
        assert worker
        app.chat("原始问题")
        wait_for_turns(app, stream, 1)
        app.new_session()
        leader = app.session_path
        assert leader and leader != worker
        app.lead_command({"action": "promote", "path": leader})
        app.lead_command({"action": "pause", "path": leader})
        app.lead_command(
            {
                "action": "assign",
                "path": leader,
                "task_id": "inspect",
                "target": worker,
                "title": "验证之前的问题",
            }
        )
        for path in (worker, leader):
            with pytest.raises(WebRequestError):
                app.archive_session({"path": path}, archived=True)
        app.new_session()
        foreground = app.session_path
        app.lead_command({"action": "resume", "path": leader})
        wait_for_turns(app, stream, 3)
        assert "已有线索" in str(stream.requests[1].messages)
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        assert tasks[0]["usage"] == {"total": 0, "turns": 1, "steps": 1}
        assert app.session_path == foreground
        app.open_session({"path": leader})
        wait_for_turns(app, stream, 3)
        external = SessionStore(leader, cwd=str(tmp_path), backend=app.session_backend)
        external.append_message(UserMessage(content="另一个终端刚写入的内容", timestamp=1))
        app.chat("继续")
        wait_for_turns(app, stream, 4)
        assert "另一个终端刚写入的内容" in str(stream.requests[3].messages)
    finally:
        app.close()


def test_members_cannot_spawn_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    nested = ToolCall(id="s", name="lead_spawn", arguments={"task_id": "sub", "title": "验证"})
    fork = ToolCall(id="f", name="subagent", arguments={"task": "复核", "mode": "fork"})
    stream = FauxStream(
        [FauxStep(tool_calls=(nested, fork), stop_reason="toolUse")] + [FauxStep(text="完成")] * 4
    )
    options = ServeOptions(
        provider="faux", model="faux-1", cwd=str(tmp_path), session_backend=JsonlBackend(tmp_path)
    )
    app = build_app(options, stream=stream)
    try:
        leader = app.session_path
        assert leader
        app.lead_command({"action": "promote", "path": leader})
        app.lead_command({"action": "assign", "path": leader, "task_id": "main", "title": "实现"})
        wait_for_turns(app, stream, 3)
        names = {t.name for t in stream.requests[0].tools}
        assert {"lead_ask", "lead_send", "lead_mailbox"} <= names
        assert names.isdisjoint({"lead_spawn", "lead_assign", "subagent"})
        assert {
            m.tool_name
            for m in stream.requests[1].messages
            if isinstance(m, ToolResultMessage) and m.is_error
        } == {"lead_spawn", "subagent"}
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict)
        app.open_session({"path": str(tasks[0]["session_path"])})
        app.chat("复核")
        wait_for_turns(app, stream, 4)
        assert "subagent" not in {t.name for t in stream.requests[3].tools}
        assert isinstance(app.runtime, GeneralAgent)
        manager = app.runtime.subagent_manager
        with pytest.raises(AgentRegistryError):
            asyncio.run(manager.spawn_background("派生"))
        with pytest.raises(AgentRegistryError):
            manager.dispatch("check", "验证")
        assert len(manager.list_agents()) == 1
        app.lead_command({"action": "demote", "path": leader})
        app.chat("继续")
        wait_for_turns(app, stream, 5)
        assert "subagent" in {t.name for t in stream.requests[4].tools}
    finally:
        app.close()


def test_session_tree_follows_current_leader_and_visible_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_lead_mail import legacy_parent

    monkeypatch.setenv("HOME", str(tmp_path))
    options = ServeOptions(
        provider="faux", model="faux-1", cwd=str(tmp_path), session_backend=JsonlBackend(tmp_path)
    )
    stream = FauxStream([FauxStep(text="完成")] * 6)
    app = build_app(options, stream=stream)

    def parents() -> dict[str, JsonValue]:
        rows = app.sessions()["sessions"]
        assert isinstance(rows, list)
        return {
            str(row["id"]): row["lead_parent_id"]
            for row in rows
            if isinstance(row, dict) and "lead_parent_id" in row
        }

    try:
        leader = app.session_path
        assert leader
        state = app.lead_command({"action": "promote", "path": leader})
        app.lead_command({"action": "assign", "path": leader, "task_id": "main", "title": "实现"})
        wait_for_turns(app, stream, 2)
        app.lead_command({"action": "assign", "path": leader, "task_id": "sub", "title": "验证"})
        wait_for_turns(app, stream, 4)
        legacy_parent(LeadStore(app.session_backend.directory), "main", "sub")
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and len(tasks) == 2
        member, child = tasks
        assert isinstance(member, dict) and isinstance(child, dict)
        path = str(member["session_path"])
        parent_id, child_id = str(member["session_id"]), str(child["session_id"])
        expected = {parent_id: state["leader_id"], child_id: parent_id}
        assert parents() == expected
        app.open_session({"path": str(child["session_path"])})
        assert parents() == expected
        app.archive_session({"path": path}, archived=True)
        assert parents() == {child_id: state["leader_id"]}
        app.archive_session({"path": path}, archived=False)
        assert parents() == expected
        # 领队可能仍在处理后台回报, 降格会等到该轮结束才生效。
        status = app.lead_command({"action": "demote", "path": leader})
        if status.get("pending_action") == "demote":
            deadline = time.monotonic() + 5
            while app.lead_status()["leader_id"] is not None:
                assert time.monotonic() < deadline, app.lead_status()
                time.sleep(0.01)
        assert parents() == {}
        app.new_session()
        successor = app.session_path
        assert successor
        new = app.lead_command({"action": "promote", "path": successor})
        assert parents() == {}
        app.lead_command(
            {"action": "message", "path": successor, "task_id": "main", "text": "继续"}
        )
        assert parents() == {parent_id: new["leader_id"]}
    finally:
        app.close()


def test_worker_question_resumes_once_after_human_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    stream = FauxStream(
        [
            FauxStep(
                tool_calls=(ToolCall(id="q", name="lead_ask", arguments={"text": "请确认格式"}),),
                stop_reason="toolUse",
            ),
            FauxStep(text="等待决定"),
            FauxStep(text="需要确认格式"),
            FauxStep(text="已按要求生成"),
            FauxStep(text="已核验"),
        ]
    )
    app = build_app(
        ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            session_backend=JsonlBackend(tmp_path / "sessions"),
        ),
        stream=stream,
    )
    try:
        path = app.session_path
        assert path
        app.lead_command({"action": "promote", "path": path})
        app.lead_command({"action": "assign", "path": path, "task_id": "format", "title": "导出"})
        wait_for_turns(app, stream, 3)
        # 领队可先收到提问, 后台成员结束本轮时才将任务标为 waiting。
        deadline = time.monotonic() + 5
        while True:
            tasks = app.lead_status()["tasks"]
            assert isinstance(tasks, list) and isinstance(tasks[0], dict)
            task = tasks[0]
            if task["status"] != "running":
                break
            assert time.monotonic() < deadline, task
            time.sleep(0.01)
        assert task["status"] == "waiting" and task["question"] == "请确认格式"
        assert "请确认格式" in str(stream.requests[2].messages)
        answer: dict[str, JsonValue] = {
            "path": path,
            "action": "decide",
            "task_id": "format",
            "text": "使用 JSON",
            "gate_id": task["gate_id"],
        }
        app.lead_command(answer)
        with pytest.raises(WebRequestError):
            app.lead_command(answer)
        wait_for_turns(app, stream, 5)
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        assert tasks[0]["usage"] == {"total": 0, "turns": 2, "steps": 3}
        assert "使用 JSON" in str(stream.requests[3].messages)
        assert "已按要求生成" in str(stream.requests[4].messages)
    finally:
        app.close()


@pytest.mark.parametrize(
    ("code", "batch", "expected"),
    [
        ("TRANSPORT", "success", "waiting"),
        ("TRANSPORT", "mixed", "failed"),
        ("TRANSPORT", "none", "failed"),
        ("AUTH", "success", "failed"),
        ("RATE_LIMIT", "success", "queued"),
    ],
)
def test_worker_disconnect_after_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, batch: str, expected: str
) -> None:
    from ai.stream import RunIssue, ThinkingDelta

    monkeypatch.setenv("HOME", str(tmp_path))
    calls = [ToolCall(id="w", name="write", arguments={"path": "result", "content": "done"})]
    if batch == "mixed":
        calls.insert(0, ToolCall(id="r", name="read", arguments={"path": "missing"}))
    steps = [] if batch == "none" else [FauxStep(tool_calls=tuple(calls), stop_reason="toolUse")]
    disconnect_at = len(steps)

    class Interrupted(FauxStream):
        def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
            if len(self.requests) == disconnect_at:
                self.requests.append(request)
                yield ThinkingDelta(text="private fragment")
                yield RunIssue(
                    phase="failed",
                    code=code,
                    message="模型异常 (已读 429 字节)" if batch == "none" else "模型异常",
                )
                return
            yield from super().__call__(request)

    stream = Interrupted([*steps, FauxStep(text="收到"), FauxStep(text="已核验")])
    app = build_app(
        ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            session_backend=JsonlBackend(tmp_path / "sessions"),
        ),
        stream=stream,
    )
    try:
        path = app.session_path
        assert path
        app.lead_command({"action": "promote", "path": path})
        app.lead_command({"action": "assign", "path": path, "task_id": "save", "title": "保存"})
        deadline = time.monotonic() + 5
        while True:
            rows = app.lead_status()["tasks"]
            assert isinstance(rows, list) and isinstance(rows[0], dict)
            task = rows[0]
            if task["attempts"] and task["status"] != "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        if batch != "none":
            assert (tmp_path / "result").read_text() == "done"
        assert task["status"] == expected
        if expected != "waiting":
            return
        assert task["verification"] and "write" in str(task["question"])
        wait_for_turns(app, stream, 3)
        assert "private fragment" not in str(stream.requests[2].messages)
        assert "write" in str(stream.requests[2].messages)
        app.lead_command(
            {
                "action": "decide",
                "task_id": "save",
                "path": path,
                "gate_id": task["gate_id"],
                "verified": True,
                "text": "已核对文件内容",
            }
        )
        wait_for_turns(app, stream, 4)
        rows = app.lead_status()["tasks"]
        assert isinstance(rows, list) and isinstance(rows[0], dict)
        assert rows[0]["status"] == "completed" and rows[0]["attempts"] == 1
        assert "已核对文件内容" in str(stream.requests[3].messages)
        assert all("lead_status" in {t.name for t in r.tools} for r in stream.requests[2:])
    finally:
        app.close()


def test_leader_reuses_completed_task_for_menu_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai.message import ToolResultMessage

    monkeypatch.setenv("HOME", str(tmp_path))
    change = "把压缩按钮改成中文"
    rename: dict[str, JsonValue] = {"task_id": "rename", "title": change}
    target = rename.copy()
    actions = [
        ToolCall(id="bound", name="lead_assign", arguments=target),
        ToolCall(id="duplicate", name="lead_assign", arguments=rename),
        ToolCall(id="continue", name="lead_message", arguments={"task_id": "menu", "text": change}),
    ]
    stream = FauxStream(
        [
            FauxStep(text="菜单已配置"),
            FauxStep(text="收到"),
            *(FauxStep(tool_calls=(call,), stop_reason="toolUse") for call in actions),
            FauxStep(text="已转交"),
            FauxStep(text="按钮已改名"),
            FauxStep(text="已核实"),
        ]
    )
    app = build_app(
        ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            session_backend=JsonlBackend(tmp_path / "sessions"),
        ),
        stream=stream,
    )
    try:
        path = app.session_path
        assert path
        app.lead_command({"action": "promote", "path": path})
        state = app.lead_command(
            {"action": "assign", "path": path, "task_id": "menu", "title": "飞书菜单配置"}
        )
        rows = state["tasks"]
        assert isinstance(rows, list) and isinstance(rows[0], dict)
        owner = rows[0]["session_id"]
        wait_for_turns(app, stream, 2)
        target["target"] = owner
        app.lead_command({"action": "pause", "path": path})
        app.chat(change)
        wait_for_turns(app, stream, 6)
        replies = [r.messages[-1] for r in stream.requests[3:6]]
        conflict, duplicate, sent = replies
        assert isinstance(conflict, ToolResultMessage) and conflict.is_error
        assert "menu" in str(conflict.content) and "lead_message" in str(conflict.content)
        assert isinstance(duplicate, ToolResultMessage) and duplicate.is_error
        assert "new_reason" in str(duplicate.content)
        assert isinstance(sent, ToolResultMessage) and not sent.is_error
        app.lead_command({"action": "resume", "path": path})
        wait_for_turns(app, stream, 8)
        tasks = app.lead_status()["tasks"]
        assert isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict)
        assert tasks[0]["session_id"] == owner and tasks[0]["attempts"] == 2
        assert tasks[0]["result"] == "按钮已改名"
        context = str(stream.requests[6].messages)
        assert "菜单已配置" in context and change in context
    finally:
        app.close()


def test_background_notice_matches_history_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    options = ServeOptions(
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    marker = ToolCall(
        id="mark",
        name="lead_notify",
        arguments={"goal": "check", "kind": "decision", "key": "choice"},
    )
    stream = FauxStream(
        [
            FauxStep(text="有两个待选方案"),
            FauxStep(tool_calls=(marker,), stop_reason="toolUse"),
            FauxStep(text="请选择方案"),
            FauxStep(text="直接答复"),
        ]
    )
    app = build_app(options, stream=stream)
    path = app.session_path
    assert path
    try:
        app.lead_command({"action": "promote", "path": path})
        app.lead_command({"action": "assign", "task_id": "check", "title": "检查", "path": path})
        wait_for_turns(app, stream, 3)
        assert "lead_notify" not in {tool.name for tool in stream.requests[0].tools}
        assert "lead_notify" in {tool.name for tool in stream.requests[1].tools}
        deadline = time.monotonic() + 3
        while not app.lead_status()["notices"]:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        app.chat("选择A")
        wait_for_turns(app, stream, 4)
        assert "lead_notify" not in {tool.name for tool in stream.requests[3].tools}
    finally:
        app.close()
    app = build_app(replace(options, session_path=path), stream=stream)
    try:
        history = app.history()["messages"]
        assert isinstance(history, list) and "直接答复" in str(history)
        batch = next(m["lead_mail"] for m in history if isinstance(m, dict) and m.get("lead_mail"))
        assert isinstance(batch, list) and isinstance(batch[0], dict)
        turn = batch[0]["turn_id"]
        assert isinstance(turn, str)
        assert app.lead_status()["notices"] == {
            turn: {"kind": "decision", "goal": "check", "show": True}
        }
    finally:
        app.close()
