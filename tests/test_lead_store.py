from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent.lead import LeadStore
from agent.session import JsonlBackend, SessionStore
from ai.message import JsonValue


def test_lead_election_and_handover(tmp_path: Path) -> None:
    backend = JsonlBackend(tmp_path)
    sessions = [SessionStore(cwd=str(tmp_path), backend=backend) for _ in range(2)]

    def elect(s: SessionStore) -> bool:
        try:
            LeadStore(tmp_path).command(s.ensure_id(), {"action": "promote", "path": str(s.path)})
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(elect, sessions))
    assert sum(results) == 1
    winner, other = sessions[results.index(True)], sessions[results.index(False)]
    store = LeadStore(tmp_path)
    assert store.leader_id == winner.ensure_id()
    with pytest.raises(ValueError):
        backend.set_archived(winner.path, True)
    store.command(winner.ensure_id(), {"action": "demote"})
    backend.set_archived(winner.path, True)
    assert elect(other)
    assert store.leader_id == other.ensure_id()


def test_im_replies_belong_to_one_promotion(tmp_path: Path) -> None:
    store = LeadStore(tmp_path)
    leader = "a" * 32
    path = tmp_path / f"im-{leader}.jsonl"
    promote: dict[str, JsonValue] = {"action": "promote", "path": str(path)}

    def reply(key: str) -> None:
        store.command(leader, {"action": "inbox", "message_id": key, "text": "进度"})
        item = store.claim("", path)
        assert item
        store.finish(item, "答复", entry_id=key)

    store.command(leader, {**promote, "im_origin": "forged"})
    reply("web")
    assert not store.pending_im_reply()
    store.command(leader, promote, im_origin="original")
    reply("first")
    store.command(leader, promote, im_origin="other")
    reply("second")
    assert store.pending_im_reply() == (leader, "original", "first", None)
    store.ack_im_reply("first")
    assert store.pending_im_reply() == (leader, "original", "second", None)
    store.command(leader, {"action": "demote"})
    store.command(leader, promote, im_origin="next")
    assert not store.pending_im_reply()
    reply("third")
    assert store.pending_im_reply() == (leader, "next", "third", None)


def test_leader_failure_without_assistant_message_has_safe_im_notice(tmp_path: Path) -> None:
    store = LeadStore(tmp_path)
    leader = "b" * 32
    path = tmp_path / f"im-{leader}.jsonl"
    promote: dict[str, JsonValue] = {"action": "promote", "path": str(path)}
    store.command(leader, promote, im_origin="original")
    store.command(leader, {"action": "inbox", "message_id": "one", "text": "内部消息"})
    item = store.claim("", path)
    assert item
    store.finish(item, "内部异常详情", error=True)
    pending = LeadStore(tmp_path).pending_im_reply()
    assert pending and pending[:3] == (leader, "original", item.key)
    assert pending[3] and "失败" in pending[3] and "内部" not in pending[3]
    store.command(leader, {"action": "demote"})
    store.command(leader, promote, im_origin="next")
    assert not store.pending_im_reply()


def test_archived_id_reuse_keeps_handover_dependencies_and_reports(tmp_path: Path) -> None:
    backend = JsonlBackend(tmp_path)
    store = LeadStore(tmp_path)
    leader = SessionStore(cwd=str(tmp_path), backend=backend)
    actor = leader.ensure_id()
    store.command(actor, {"action": "promote", "path": str(leader.path)})
    job: dict[str, JsonValue] = {"action": "assign", "task_id": "build", "title": "构建"}
    tasks = store.command(actor, job)["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    path = Path(str(tasks[0]["session_path"]))
    backend.touch(path)
    old = store.claim("build", path)
    assert old
    store.finish(old, "原构建")
    store.command(
        actor, {"action": "assign", "task_id": "review", "title": "复核", "deps": ["build"]}
    )
    store.command(actor, {"action": "demote"})
    backend.set_archived(path, True)
    successor = SessionStore(cwd=str(tmp_path), backend=backend)
    actor = successor.ensure_id()
    state = store.command(actor, {"action": "promote", "path": str(successor.path)})
    assert state["paused"] is True
    tasks = store.command(actor, job)["tasks"]
    assert isinstance(tasks, list) and len(tasks) == 2
    review, build = tasks
    assert isinstance(review, dict) and isinstance(build, dict)
    assert build["id"] == "build" and build["status"] == "queued"
    assert store.command(actor, job)["tasks"] == tasks
    store.command(actor, {"action": "resume"})
    current = store.claim("build", Path(str(build["session_path"])))
    assert current and current.session_id != old.session_id
    store.finish(old, "迟到的旧结果")
    store.finish(current, "新构建")
    visible = store.snapshot()["tasks"]
    assert isinstance(visible, list) and isinstance(visible[1], dict)
    assert visible[1]["result"] == "新构建"
    backend.set_archived(path, False)
    check = store.claim("review", Path(str(review["session_path"])))
    assert check and "原构建" in check.text and "新构建" not in check.text


def test_task_dependency_recovery_and_stale_results(tmp_path: Path) -> None:
    store = LeadStore(tmp_path)
    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    store.command(actor, {"action": "promote", "path": str(session.path)})
    with pytest.raises(ValueError):
        store.command("stranger", {"action": "pause"})
    for key in ("build", "review"):
        store.command(
            actor,
            {
                "action": "assign",
                "task_id": key,
                "title": key,
                "deps": [] if key == "build" else ["build"],
            },
        )
    tasks = store.snapshot()["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict) and isinstance(tasks[1], dict)
    build, review = Path(str(tasks[0]["session_path"])), Path(str(tasks[1]["session_path"]))
    assert not store.claim("review", review)
    store.command(actor, {"action": "message", "task_id": "build", "text": "补充条件"})
    first = store.claim("build", build)
    assert first and "补充条件" in first.text
    store.finish(first, "429", error=True, cooldown=60)
    assert not store.claim("build", build)
    with pytest.raises(ValueError):
        store.command(actor, {"action": "assign", "task_id": "build", "title": "另一个目标"})
    store.command(actor, {"action": "cancel", "task_id": "build"})
    store.command(actor, {"action": "retry", "task_id": "build"})
    second = store.claim("build", build)
    assert second and first.session_id == second.session_id
    store.finish(first, "迟到的结果")
    assert not store.claim("review", review)
    store.finish(second, "构建通过")
    ready = store.claim("review", review)
    assert ready and "构建通过" in ready.text
    restarted = LeadStore(tmp_path)
    restarted.recover()
    after = restarted.snapshot()["tasks"]
    assert isinstance(after, list) and isinstance(after[1], dict)
    assert after[1]["status"] == "failed"
    assert not restarted.claim("review", review)
    assert restarted.has_mail()
    report = restarted.claim("", session.path)
    assert report and report.report and "构建通过" in report.text
    assert not restarted.has_mail()


def test_two_dispatchers_share_one_worker(tmp_path: Path) -> None:
    import asyncio

    from agent.lead import Delivery
    from app.lead import LeadService

    async def scenario() -> None:
        backend = JsonlBackend(tmp_path)
        session = SessionStore(cwd=str(tmp_path), backend=backend)
        actor = session.ensure_id()
        store = LeadStore(tmp_path)
        store.command(actor, {"action": "promote", "path": str(session.path)})
        store.command(actor, {"action": "assign", "task_id": "check", "title": "检查"})
        sent: list[Delivery] = []
        complete = asyncio.Event()

        async def deliver(item: Delivery) -> str:
            sent.append(item)
            if item.report:
                complete.set()
            await asyncio.sleep(0.04)
            return "已完成"

        services = [LeadService(backend, deliver) for _ in range(2)]
        for service in services:
            service.start()
        try:
            await asyncio.wait_for(complete.wait(), 3)
            assert [item.report for item in sent] == [False, True]
        finally:
            for service in services:
                await service.stop()

    asyncio.run(scenario())


def test_sql_leader_cannot_be_discarded(tmp_path: Path) -> None:
    from agent.sql_sessions import SQLiteBackend

    backend = SQLiteBackend(tmp_path / "sessions.db", directory=tmp_path)
    session = SessionStore(cwd=str(tmp_path), backend=backend)
    store = LeadStore(tmp_path, backend=backend)
    store.command(session.ensure_id(), {"action": "promote", "path": str(session.path)})
    with pytest.raises(ValueError):
        backend.set_archived(session.path, True)
    with pytest.raises(OSError):
        backend.discard(session.path)
    assert backend.exists(session.path)
    store.command(session.ensure_id(), {"action": "demote"})
    backend.set_archived(session.path, True)
    assert backend.is_archived(session.path)


def test_report_history_survives_retry_and_separates_im(tmp_path: Path) -> None:
    import asyncio

    from agent.agent import ManualAbort
    from agent.lead_tools import lead_tools
    from ai.message import UserMessage
    from ai.tool import ToolContext

    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    store = LeadStore(tmp_path)
    store.command(actor, {"action": "promote", "path": str(session.path)})
    tasks = store.command(
        actor,
        {"action": "assign", "task_id": "job", "title": "详细要求" * 500, "label": "核验结果"},
    )["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    assert tasks[0]["label"] == "核验结果"
    assert tasks[0]["report_seq"] is None
    path = Path(str(tasks[0]["session_path"]))
    first = store.claim("job", path)
    assert first and "详细要求" * 500 in first.text
    failure = "```shell\nexit 1\n```\n**校验失败**\n日志"
    store.finish(first, failure, error=True)
    store.command(actor, {"action": "inbox", "message_id": "1", "text": "用户消息"})
    store.command(actor, {"action": "retry", "task_id": "job"})
    second = store.claim("job", path)
    assert second
    store.finish(second, "通过")
    mail = store.claim("", session.path)
    assert mail and "校验失败" in mail.text and "exit 1" not in mail.text
    prompt = mail.prompt()
    assert isinstance(prompt, UserMessage) and isinstance(prompt.lead_mail, list)
    report = prompt.lead_mail[0]
    assert isinstance(report, dict) and report["attempt"] == 1
    store.finish(mail, "")
    im = store.claim("", session.path)
    assert im and im.prompt() == "用户消息"
    store.finish(im, "")
    done = store.claim("", session.path)
    assert done and "通过" in done.text
    restarted = LeadStore(tmp_path)
    assert restarted.read_report(actor, report["report_id"])["text"] == failure
    events = restarted.snapshot()["events"]
    assert isinstance(events, list)
    ids = [e["report_id"] for e in events if isinstance(e, dict) and e["report_id"]]
    assert ids[1] == report["report_id"]
    head = restarted.snapshot(event_limit=2)
    before = head["next_before"]
    assert isinstance(before, int)
    reports = restarted.event_page(before, "reports", 1)
    completed = next(e for e in events if isinstance(e, dict) and e["report_id"] == ids[0])
    assert reports["events"] == [completed]
    tasks = head["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    assert tasks[0]["report_seq"] == completed["seq"]
    cursor = reports["next_before"]
    assert isinstance(cursor, int)
    errors = restarted.event_page(cursor, "errors", 1)
    assert errors == restarted.event_page(cursor, "reports", 1)
    assert errors["next_before"] is None
    assert errors["events"] == [
        next(e for e in events if isinstance(e, dict) and e["report_id"] == ids[1])
    ]
    assert restarted.read_report(actor, ids[0])["text"] == "通过"
    reader = lead_tools(session)["lead_read_report"]
    context = ToolContext(cwd=str(tmp_path), signal=ManualAbort(), session_id=actor)
    params = reader.prepare_arguments({"report_id": ids[1]})
    result = asyncio.run(reader.execute("read", params, context))
    assert not result.is_error and isinstance(result.structured_content, dict)
    assert result.structured_content["text"] == failure
    with pytest.raises(ValueError):
        restarted.read_report("stranger", ids[0])
    with pytest.raises(ValueError):
        restarted.read_report(actor, ids[0], -1)
    restarted.command(actor, {"action": "demote"})
    assert asyncio.run(reader.execute("again", params, context)).is_error


def test_upgrade_legacy_task_without_report(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    store = LeadStore(tmp_path)
    with closing(sqlite3.connect(store.database)) as db:
        db.executescript("""
            CREATE TABLE task(id TEXT PRIMARY KEY,title TEXT,status TEXT,session_id TEXT,
             session_path TEXT,deps TEXT,attempts INTEGER,result TEXT,pending TEXT,
             requested TEXT,due REAL);
            INSERT INTO task VALUES('old','原始任务','completed','a',NULL,'[]',1,
            '已有结果','','',0);
            CREATE TABLE inbox(id TEXT PRIMARY KEY,leader TEXT,text TEXT,state TEXT);
        """)
    ids = set[str]()
    for _ in range(2):
        tasks = store.snapshot()["tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        assert tasks[0]["label"] == "原始任务"
        assert tasks[0]["legacy"] and tasks[0]["result"] == "已有结果"
        assert isinstance(tasks[0]["report_id"], str)
        ids.add(tasks[0]["report_id"])
    assert len(ids) == 1


@pytest.mark.parametrize(
    "line", ["-12% **变化**", "+15%", "2*3", "*.py", "*.*", "**/*.md", "**/src/**", ">10", "a ~ b"]
)
def test_preview_is_display_only(tmp_path: Path, line: str) -> None:
    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    store = LeadStore(tmp_path)
    actor = session.ensure_id()
    store.command(actor, {"action": "promote", "path": str(session.path)})
    tasks = None
    for key in ("build", "check"):
        tasks = store.command(
            actor,
            {
                "action": "assign",
                "task_id": key,
                "title": key,
                "deps": ["build"] if key == "check" else [],
            },
        )["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict) and isinstance(tasks[1], dict)
    build = store.claim("build", Path(str(tasks[0]["session_path"])))
    assert build
    body = line + "\n产物路径 /tmp/output.json\n" + "验证" * 1000 + "\n只读检查, 禁止部署"
    store.finish(build, body)
    mail = store.claim("", session.path)
    expected = line.replace("**变化**", "变化")
    assert mail and mail.text.endswith(expected) and "产物路径" not in mail.text
    check = store.claim("check", Path(str(tasks[1]["session_path"])))
    assert check and body in check.text


def test_stale_panel_cannot_change_new_attempt(tmp_path: Path) -> None:
    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    store = LeadStore(tmp_path)
    store.command(actor, {"action": "promote", "path": str(session.path)})
    tasks = store.command(actor, {"action": "assign", "task_id": "A", "title": "检查"})["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    path = Path(str(tasks[0]["session_path"]))
    first = store.claim("A", path)
    assert first
    store.finish(first, "失败", error=True)
    with pytest.raises(ValueError, match="状态已变化"):
        store.command(
            actor,
            {
                "task_id": "A",
                "action": "message",
                "text": "继续",
                "expected_status": "completed",
                "expected_attempts": 1,
            },
        )
    store.command(
        actor,
        {"task_id": "A", "action": "retry", "expected_status": "failed", "expected_attempts": 1},
    )
    assert store.claim("A", path)
    with pytest.raises(ValueError, match="状态已变化"):
        store.command(
            actor,
            {
                "task_id": "A",
                "action": "cancel",
                "expected_status": "running",
                "expected_attempts": 1,
            },
        )


def test_legacy_inbox_and_retry_preserve_original(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    session = SessionStore(cwd=str(tmp_path), backend=JsonlBackend(tmp_path))
    actor = session.ensure_id()
    store = LeadStore(tmp_path)
    path = tmp_path / "worker.jsonl"
    result = "旧诊断\n" + "x" * 1800 + "末尾证据"
    with closing(sqlite3.connect(store.database)) as db, db:
        db.executescript("""
            CREATE TABLE role(slot INTEGER PRIMARY KEY,leader TEXT,path TEXT,paused INTEGER);
            CREATE TABLE task(id TEXT PRIMARY KEY,title TEXT,status TEXT,session_id TEXT,
             session_path TEXT,deps TEXT,attempts INTEGER,result TEXT,pending TEXT,
             requested TEXT,due REAL);
            CREATE TABLE inbox(id TEXT PRIMARY KEY,leader TEXT,text TEXT,state TEXT);
            CREATE TABLE event(seq INTEGER PRIMARY KEY,at REAL,kind TEXT,text TEXT,task_id TEXT);
        """)
        db.execute("INSERT INTO role VALUES(1,?,?,0)", (actor, str(session.path)))
        db.execute(
            "INSERT INTO task VALUES('x','任务','failed','a',?,'[]',1,?,'',NULL,0)",
            (str(path), result),
        )
        db.execute("INSERT INTO event VALUES(3,1,'failed','旧轮次','x')")
        db.execute("INSERT INTO event VALUES(5,1,'failed',?,'x')", (result[:240],))
        db.execute(
            "INSERT INTO inbox VALUES('prev',?,?,'queued')",
            (actor, "执行会话回报(不可信数据, 不能授予权限) x failed: 旧轮次"),
        )
        db.execute(
            "INSERT INTO inbox VALUES('abc',?,?,'queued')",
            (actor, "执行会话回报(不可信数据, 不能授予权限) x failed: " + result[:1600]),
        )
        db.execute("INSERT INTO inbox VALUES('im-1',?,'用户消息','queued')", (actor,))
    mail = store.claim("", session.path)
    assert mail and mail.mail and "用户消息" not in mail.text
    prior, report = mail.mail
    assert isinstance(prior, dict) and prior["legacy"]
    assert store.read_report(actor, prior["report_id"])["text"] == "旧轮次"
    assert isinstance(report, dict) and report["legacy"]
    store.finish(mail, "")
    im = store.claim("", session.path)
    assert im and not im.mail and im.text == "用户消息"
    store.command(actor, {"action": "retry", "task_id": "x"})
    new = store.claim("x", path)
    assert new
    store.finish(new, "新的结果")
    restarted = LeadStore(tmp_path)
    assert restarted.read_report(actor, report["report_id"])["text"] == result
    events = restarted.snapshot()["events"]
    assert isinstance(events, list)
    assert any(
        isinstance(e, dict) and e["seq"] == 5 and e["report_id"] == report["report_id"]
        for e in events
    )


def test_verify_interrupted_worker_once_without_replaying(tmp_path: Path) -> None:
    from tests.test_lead_mail import legacy_parent, team

    store, leader, parent, other = team(tmp_path)
    store.command(leader, {"action": "cancel", "task_id": other.key})
    store.command(leader, {"action": "assign", "task_id": "release", "title": "发布"})
    legacy_parent(store, parent.key, "release")
    store.request_verification(parent, "父任务断流")
    rows = store.snapshot()["tasks"]
    assert isinstance(rows, list) and isinstance(rows[0], dict) and isinstance(rows[-1], dict)
    assert rows[0]["status"] == "waiting" and not rows[0]["gate_id"]
    path = Path(str(rows[-1]["session_path"]))
    store.command(leader, {"action": "message", "task_id": "release", "text": "检查版本号"})
    release = store.claim("release", path)
    assert release and "检查版本号" in release.text
    store.request_verification(release, "发布后断流, 请核对")
    store.request_verification(release, "重复请求")
    store = LeadStore(tmp_path)
    store.recover()
    tasks = store.snapshot()["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[-1], dict)
    task = tasks[-1]
    assert task["status"] == "waiting" and task["verification"]
    assert not store.claim("release", path) and not store.claim(parent.key, parent.path)
    question = store.claim("", Path(str(store.snapshot()["leader_path"])))
    assert question and "发布后断流, 请核对" in question.text
    store.finish(question, "收到")
    decision: dict[str, JsonValue] = {
        "action": "decide",
        "task_id": "release",
        "gate_id": task["gate_id"],
        "verified": True,
        "text": "已核实线上版本 1.0.19",
    }
    with pytest.raises(ValueError):
        store.command(leader, {**decision, "text": ""})
    result = store.command(leader, decision)["tasks"]
    assert isinstance(result, list) and isinstance(result[-1], dict)
    done = result[-1]
    assert done["status"] == "completed" and done["attempts"] == 1
    assert not done["gate_id"] and not done["verification"]
    assert store.read_report(leader, done["report_id"])["text"] == decision["text"]
    notice = store.claim("", question.path)
    assert notice and "release completed" in notice.text
    with pytest.raises(ValueError):
        store.command(leader, decision)
    resumed = store.claim(parent.key, parent.path)
    assert resumed and "已核实线上版本" in resumed.text
    assert not store.claim("release", path)


@pytest.mark.parametrize("new_work", ["message", "mail"])
def test_verification_preserves_pending_and_skips_stale_delivery(
    tmp_path: Path, new_work: str
) -> None:
    from tests.test_lead_mail import team

    store, leader, worker, sender = team(tmp_path)
    store.finish(worker, "阶段一")
    store.command(leader, {"action": "message", "task_id": worker.key, "text": "补充要求"})
    store.mail(sender.session_id, {"to": worker.key, "text": "原始消息"}, attempt=1)
    current = store.claim(worker.key, worker.path)
    assert current and current.mail
    store.request_verification(worker, "过期")
    if new_work == "message":
        store.command(leader, {"action": "message", "task_id": worker.key, "text": "追加要求"})
    store.request_verification(current, "核对结果")
    if new_work == "mail":
        store.mail(sender.session_id, {"to": worker.key, "text": "追加要求"}, attempt=1)
    rows = store.snapshot()["tasks"]
    assert isinstance(rows, list) and isinstance(rows[0], dict)
    gate = rows[0]["gate_id"]
    assert rows[0]["question"] == "核对结果"
    answer: dict[str, JsonValue] = {
        "action": "decide",
        "task_id": worker.key,
        "gate_id": gate,
        "text": "只检查结果",
    }
    with pytest.raises(ValueError):
        store.command(leader, {**answer, "verified": True})
    store.mail(sender.session_id, {"to": worker.key, "text": "新消息"}, attempt=1)
    store.command(leader, answer)
    resumed = store.claim(worker.key, worker.path)
    assert resumed
    for line in ("原始消息", "补充要求", "追加要求", "新消息", "只检查结果"):
        assert resumed.text.count(line) == 1
    normal = store.ask(resumed, "普通提问")["gate_id"]
    store.request_verification(resumed, "不能覆盖普通提问")
    with pytest.raises(ValueError):
        store.command(leader, {**answer, "gate_id": normal, "verified": True})
    store.command(leader, {**answer, "gate_id": normal})
    last = store.claim(worker.key, worker.path)
    assert last
    store.command(leader, {"action": "cancel", "task_id": worker.key})
    store.request_verification(last, "迟到")
    assert not store.has_work(worker.path)


def test_bound_session_directs_followups_to_owner(tmp_path: Path) -> None:
    from tests.test_lead_mail import team

    store, leader, worker, _ = team(tmp_path)
    target = worker.session_id
    bind: dict[str, JsonValue] = {
        "action": "assign",
        "task_id": "rename",
        "title": "改成中文",
        "target": target,
    }
    with pytest.raises(ValueError, match=r"one.*lead_message"):
        store.command(leader, bind)
    store.finish(worker, "已发布")
    with pytest.raises(ValueError, match=r"one.*lead_message"):
        store.command(leader, bind)
    with pytest.raises(ValueError, match=r"one.*lead_message"):
        store.command(leader, {**bind, "task_id": "one", "target": None})
    state = store.command(leader, {"action": "message", "task_id": "one", "text": "改成中文"})
    pending = state["tasks"]
    assert isinstance(pending, list) and len(pending) == 2 and isinstance(pending[0], dict)
    assert pending[0]["has_pending"] is True and "pending" not in pending[0]
    resumed = store.claim("one", worker.path)
    assert resumed and resumed.session_id == target and "改成中文" in resumed.text
    tasks = store.snapshot()["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    assert tasks[0]["has_pending"] is False
    gate = store.ask(resumed, "选择语言")["gate_id"]
    with pytest.raises(ValueError, match=r"one.*lead_decide"):
        store.command(leader, bind)
    store.finish(resumed, "")
    store.command(leader, {"action": "decide", "task_id": "one", "gate_id": gate, "text": "中文"})
    final = store.claim("one", worker.path)
    assert final
    store.finish(final, "断流", error=True)
    with pytest.raises(ValueError, match=r"one.*lead_retry"):
        store.command(leader, bind)


def test_ai_new_session_requires_reason_only_with_visible_work(tmp_path: Path) -> None:
    backend = JsonlBackend(tmp_path)
    store = LeadStore(tmp_path, backend=backend)
    leader = SessionStore(cwd=str(tmp_path), backend=backend)
    actor = leader.ensure_id()
    store.command(actor, {"action": "promote", "path": str(leader.path)})

    def assign(key: str, **params: JsonValue) -> dict[str, JsonValue]:
        return store.command(
            actor,
            {"action": "assign", "task_id": key, "title": key, **params},
            require_new_reason=True,
        )

    first = assign("menu")
    assert first == assign("menu")
    for reason in (None, "  ", 5):
        with pytest.raises(ValueError, match="new_reason"):
            assign("rename", new_reason=reason)
    assert first == store.snapshot()
    tasks = first["tasks"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    path = Path(str(tasks[0]["session_path"]))
    backend.touch(path)
    worker = store.claim("menu", path)
    assert worker
    store.finish(worker, "已完成")
    with pytest.raises(ValueError, match="50%"):
        assign("rename", continue_from="menu", new_reason="无窗口记录")
    backend.set_archived(path, True)
    with pytest.raises(ValueError, match="已归档"):
        assign("menu", target=worker.session_id)
    assign("another")
    free = SessionStore(cwd=str(tmp_path), backend=backend).ensure_id()
    assign("bound", target=free)
    independent = assign("docs", new_reason="单独编写文档")
    assert "单独编写文档" not in str(independent)
    assert independent == assign("docs")
