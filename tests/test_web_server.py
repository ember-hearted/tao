"""Web 外壳自检: 静态页, 命令表, SSE 流, chat/steer/abort/settings 与 CLI.

跑法 (在仓库根目录): uv run pytest tests/test_web_server.py -q --no-cov
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.client
import io
import json
import os
import re
import textwrap
import threading
import time
import unittest
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, Literal, cast
from unittest import mock
from urllib.parse import quote

from agent.general import GeneralAgent
from agent.permissions import Permissions
from agent.profile import AgentProfile
from agent.runtime import Runtime
from agent.schedule import ScheduleService
from agent.session import JsonlBackend, SessionStore
from ai.event import AgentEvent, AgentStart
from ai.message import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ai.providers.config import ProviderError, find_model, find_provider
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamFn
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)
from app.main import DEFAULT_MODEL, DEFAULT_PROVIDER, main
from app.repl import StreamFactory
from app.web import (
    DEFAULT_FORMAT,
    MAX_IMAGES,
    MAX_REQUEST_BYTES,
    ServeOptions,
    SessionSwitch,
    WebApp,
    WebServer,
    run_web,
)

SKILL_SOURCE = """---
name: demo
description: 演示技能
---

# 步骤
先做这个."""

EXTENSION_SOURCE = """
from __future__ import annotations

import asyncio

from agent.extensions import ExtensionAPI, RegisteredCommand


def ping(args: str) -> str:
    return f"pong {args}"


async def slow(args: str) -> str:
    await asyncio.sleep(0.5)
    return args


def activate(api: ExtensionAPI) -> None:
    api.register_command(RegisteredCommand(name="ping", description="回一声", handler=ping))
    api.register_command(RegisteredCommand(name="slow", description="慢命令", handler=slow))
"""


class SlowTool:
    """执行前等一会儿的只读工具, 让测试在运行中发 steer 与 abort."""

    name: str = "slow"
    label: str = "slow"
    description: str = "慢工具"
    prompt_snippet: str | None = None
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(properties={}, required=())

    def __init__(self, delay: float = 0.3) -> None:
        self.delay = delay

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, params, context, on_update
        await asyncio.sleep(self.delay)
        return ToolResult(content=[TextContent(text="done")])


class EventStream:
    """读一条 SSE 响应, 在后台线程里按帧收集事件."""

    def __init__(
        self,
        server: WebServer,
        path: str = "/api/events?format=tao/v1",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10.0)
        self._connection.request("GET", path, headers=dict(headers or {}))
        self._response = self._connection.getresponse()
        self.status = self._response.status
        self._condition = threading.Condition()
        self._events: list[dict[str, JsonValue]] = []
        self._closed = False
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        current: dict[str, str] = {}
        try:
            while True:
                raw = self._response.readline()
                if not raw:
                    break
                line = raw.decode("utf-8").rstrip("\r\n")
                if not line:
                    if current:
                        self._append(current)
                    current = {}
                elif line.startswith("id: "):
                    current["id"] = line[len("id: ") :]
                elif line.startswith("event: "):
                    current["event"] = line[len("event: ") :]
                elif line.startswith("data: "):
                    current["data"] = line[len("data: ") :]
        except (OSError, ValueError):
            pass
        finally:
            with self._condition:
                self._closed = True
                self._condition.notify_all()

    def _append(self, frame: dict[str, str]) -> None:
        data: object = json.loads(frame.get("data", "{}"))
        record: dict[str, JsonValue] = {
            "id": int(frame.get("id", "0")),
            "event": frame.get("event", ""),
            "data": cast(JsonValue, data),
        }
        with self._condition:
            self._events.append(record)
            self._condition.notify_all()

    def snapshot(self) -> list[dict[str, JsonValue]]:
        with self._condition:
            return list(self._events)

    def names(self) -> list[str]:
        return [cast(str, event["event"]) for event in self.snapshot()]

    def wait(self, name: str, timeout: float = 5.0) -> dict[str, JsonValue]:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for event in self._events:
                    if event["event"] == name:
                        return event
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    raise AssertionError(f"没等到事件 {name}; 已收到 {self.names()}")
                self._condition.wait(remaining)

    def wait_closed(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("SSE 流没有在服务关闭后结束")
                self._condition.wait(remaining)

    def close(self) -> None:
        self._response.close()
        self._connection.close()


def event_data(event: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return cast(dict[str, JsonValue], event["data"])


def text_deltas(events: Sequence[dict[str, JsonValue]]) -> str:
    parts: list[str] = []
    for event in events:
        if event["event"] != "message_update":
            continue
        delta = event_data(event).get("delta")
        if isinstance(delta, str):
            parts.append(delta)
    return "".join(parts)


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.enterContext(
            mock.patch("agent.session.sessions_dir", return_value=self.root / ".tao" / "sessions")
        )

    def write_skill(self) -> Path:
        path = self.root / "skills" / "demo" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(SKILL_SOURCE, encoding="utf-8")
        return self.root / "skills"

    def write_extension(self) -> Path:
        directory = self.root / "ext"
        directory.mkdir()
        (directory / "commands.py").write_text(
            textwrap.dedent(EXTENSION_SOURCE).lstrip(), encoding="utf-8"
        )
        return directory

    def runtime(
        self,
        stream: FauxStream,
        *,
        tools: Mapping[str, Tool] | None = None,
        extensions: Sequence[Path] | None = None,
        skills: Sequence[Path] | None = None,
    ) -> Runtime:
        return Runtime(
            stream=stream,
            provider="faux",
            model="faux-1",
            tools=tools,
            cwd=str(self.root),
            extensions=tuple(extensions) if extensions else None,
            skills=tuple(skills) if skills else None,
        )

    def start(self, runtime: Runtime, *, stream_factory: StreamFactory | None = None) -> WebServer:
        app = WebApp(
            runtime,
            provider="faux",
            model="faux-1",
            stream_factory=stream_factory,
        )
        return self.start_app(app)

    def start_app(self, app: WebApp) -> WebServer:
        server = WebServer(app, port=0)
        threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="test-web",
            daemon=True,
        ).start()
        self.addCleanup(self.stop, server)
        return server

    def stop(self, server: WebServer) -> None:
        """先停 accept 循环再关 socket, 免得 serve_forever 线程在 select 上抛 OSError."""
        server.shutdown()
        server.server_close()

    def request(
        self,
        server: WebServer,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
        try:
            request_headers = dict(headers or {})
            if body is not None:
                request_headers.setdefault("Content-Type", "application/json")
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def post(self, server: WebServer, path: str, payload: object = None) -> tuple[int, bytes]:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        status, _, raw = self.request(server, "POST", path, body)
        return status, raw

    def post_json(
        self, server: WebServer, path: str, payload: object = None
    ) -> tuple[int, dict[str, JsonValue]]:
        status, raw = self.post(server, path, payload)
        return status, cast(dict[str, JsonValue], json.loads(raw))

    def get_json(self, server: WebServer, path: str) -> tuple[int, dict[str, JsonValue]]:
        status, _, raw = self.request(server, "GET", path)
        return status, cast(dict[str, JsonValue], json.loads(raw))

    def slow_stream(self, answer: str = "不该出现") -> FauxStream:
        call = ToolCall(id="call-slow", name="slow", arguments={})
        return FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text=answer)]
        )

    def slow_runtime(
        self, delay: float = 0.3, answer: str = "不该出现"
    ) -> tuple[Runtime, FauxStream]:
        stream = self.slow_stream(answer)
        return self.runtime(stream, tools={"slow": SlowTool(delay)}), stream


def test_web_forbids_native_dropdowns() -> None:
    root = Path(__file__).resolve().parents[1] / "src/app/static"
    native = re.compile(
        r"<\s*(?:select|datalist|option)(?=[\s/>])|<input\b[^>]*\slist\s*="
        r"""|\bcreateElement(?:NS\s*\([^,]+,|\s*\()\s*['"`](?:select|datalist|option)['"`]"""
        r"|\bnew\s+Option\s*\(",
        re.IGNORECASE,
    )
    violations: list[str] = []
    for path in root.rglob("*"):
        if path.suffix not in {".html", ".js", ".mjs"}:
            continue
        source = path.read_text(encoding="utf-8")
        for match in native.finditer(source):
            line = source.count("\n", 0, match.start()) + 1
            violations.append(f"{path.relative_to(root)}:{line}: {match.group()}")
    assert not violations, "下拉框请使用页面内的 picker:\n" + "\n".join(violations)


class StaticTest(ServerTest):
    def test_index_is_served(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, headers, body = self.request(server, "GET", "/")
        self.assertEqual(server.url, f"http://127.0.0.1:{server.port}")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b'id="chat"', body)
        self.assertIn(b"/app.js", body)

    def test_index_has_the_session_bar(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        for marker in (b'id="session-list"', b'id="session-new"', b'id="session-current"'):
            self.assertIn(marker, body)

    def test_index_has_model_selects_gear_and_config_dialog(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        for marker in (
            b'id="provider" role="combobox"',
            b'id="model" role="combobox"',
            b'id="thinking" role="combobox"',
            b'id="sse-format" role="combobox"',
            b'id="models-provider" role="combobox"',
            b'id="models-settings-button"',
            b'href="#i-gear"',
            b'id="models-panel"',
            b'id="models-list"',
        ):
            self.assertIn(marker, body)

    def test_javascript_talks_to_the_models_api(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"/api/models", body)
        self.assertIn(b"models-panel", body)
        status, _, body = self.request(server, "GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn(b".model-card", body)

    def test_javascript_talks_to_the_sessions_api(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"/api/sessions", body)
        self.assertIn(b"session_changed", body)

    def test_javascript_fetches_the_history_api(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"/api/history", body)
        self.assertIn(b"last_event_id", body)
        self.assertIn(b"/api/events?since=", body)

    def test_index_has_activity_panel_and_tabs(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        for marker in (
            b'id="activity-button"',
            b'id="activity-panel"',
            b'id="activity-tab-subagents"',
            b'id="activity-tab-schedule"',
            b'id="activity-tab-tasks"',
            b'id="activity-pane-subagents"',
            b'id="activity-pane-schedule"',
            b'id="activity-pane-tasks"',
            b'href="#i-overview"',
        ):
            self.assertIn(marker, body)

    def test_javascript_talks_to_the_overview_api(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"/api/overview", body)
        self.assertIn(b"activity-panel", body)
        self.assertIn(b"data-activity-tab", body)
        self.assertIn(b"/api/tasks/close", body)
        self.assertIn(b"closeTasks", body)
        self.assertIn("运行命令".encode(), body)
        self.assertIn("搜索文件内容".encode(), body)
        self.assertIn("创建定时任务".encode(), body)
        self.assertIn(b"whale_memory_save", body)
        status, _, body = self.request(server, "GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn(b".activity-tab", body)
        self.assertIn(b".task-tree", body)
        self.assertIn(b".task-tree-bar__close", body)
        self.assertIn(b".schedule-group", body)
        self.assertNotIn(b".panel-row__close", body)

    def test_transient_tips_use_toasts_not_chat_notices(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="toasts"', body)
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"function showToast(", body)
        self.assertIn(b"function appendCommandOutput(", body)
        self.assertNotIn(b"appendNotice", body)
        status, _, body = self.request(server, "GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn(b".toast--error", body)
        self.assertNotIn(b".notice.error", body)

    def test_javascript_and_css_are_served(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, headers, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers["Content-Type"])
        self.assertIn(b"EventSource", body)
        status, headers, body = self.request(server, "GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers["Content-Type"])
        self.assertIn(b".thinking", body)

    def test_missing_static_file_is_a_json_404(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.get_json(server, "/missing.txt")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    def test_parent_paths_are_rejected(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.get_json(server, "/../pyproject.toml")
        self.assertEqual(status, 404)
        self.assertIn("error", payload)


class OverviewTest(ServerTest):
    def test_overview_for_plain_runtime_is_empty(self) -> None:
        app = WebApp(
            self.runtime(FauxStream([])),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
        )
        self.addCleanup(app.close)
        server = self.start_app(app)
        status, payload = self.get_json(server, "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(payload["subagents"], [])
        self.assertEqual(payload["schedule"], [])
        self.assertEqual(payload["tasks"], [])
        self.assertIsNone(payload["session_id"])
        workspace = cast(dict[str, JsonValue], payload["workspace"])
        self.assertEqual(workspace["path"], str(self.root.resolve()))
        self.assertIn("updated_at", payload)
        status, error = self.post_json(server, "/api/tasks/close", {})
        self.assertEqual(status, 400)
        self.assertIn("error", error)

    def test_overview_reads_general_agent_state(self) -> None:
        session_path = self.root / "overview.jsonl"
        schedule = ScheduleService(self.root / ".tao" / "schedule.json")

        def factory(_provider: str, _model: str) -> StreamFn:
            return cast(StreamFn, FauxStream([FauxStep(text="子代理完成")]))

        async def prepare() -> GeneralAgent:
            agent = GeneralAgent(
                profile=AgentProfile(name="kb", system="你是助手."),
                stream=cast(StreamFn, FauxStream([])),
                provider="faux",
                model="faux-1",
                cwd=str(self.root),
                session=SessionStore(session_path, cwd=str(self.root)),
                permissions=Permissions(mode="allow"),
                stream_factory=factory,
                schedule=schedule,
            )
            await agent.subagent_manager.spawn(task="调研", name="scout")
            await agent.subagent_manager.wait_agent(names=["lead/scout"], timeout=5.0)
            return agent

        agent = asyncio.run(prepare())
        task = schedule.create(
            title="巡检",
            prompt="检查部署",
            timing={"kind": "after", "after_seconds": 60},
            target={"kind": "new", "cwd": str(self.root)},
        )
        board_task = agent.team_board.add(subject="写报告")
        app = WebApp(agent, provider="faux", model="faux-1", cwd=str(self.root))
        try:
            payload = app.overview()
            child = app.child_history("lead/scout")
            self.assertIn("调研", str(child["messages"]))
            self.assertFalse(child["running"])
            self.assertIs(app.runtime, agent)
        finally:
            app.close()
        subagents = cast(list[JsonValue], payload["subagents"])
        self.assertEqual(len(subagents), 1)
        row = cast(dict[str, JsonValue], subagents[0])
        self.assertEqual(row["name"], "lead/scout")
        self.assertEqual(row["status"], "completed")
        schedule_rows = cast(list[JsonValue], payload["schedule"])
        self.assertEqual(len(schedule_rows), 1)
        schedule_row = cast(dict[str, JsonValue], schedule_rows[0])
        self.assertEqual(schedule_row["id"], task.id)
        self.assertIs(schedule_row["targets_current"], False)
        task_rows = cast(list[JsonValue], payload["tasks"])
        self.assertEqual(len(task_rows), 1)
        self.assertEqual(cast(dict[str, JsonValue], task_rows[0])["id"], board_task.id)
        self.assertEqual(payload["profile"], "kb")

    def test_overview_marks_schedule_target_scope(self) -> None:
        session_path = self.root / ".tao" / "sessions" / "current.jsonl"
        seed = SessionStore(session_path, cwd=str(self.root))
        seed.append_custom("seed")
        header = seed.header
        assert header is not None
        schedule = ScheduleService(self.root / ".tao" / "schedule.json")
        agent = GeneralAgent(
            profile=AgentProfile(name="kb", system="你是助手."),
            stream=cast(StreamFn, FauxStream([])),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session=SessionStore(session_path, cwd=str(self.root)),
            permissions=Permissions(mode="allow"),
            schedule=schedule,
        )

        def create(title: str, target: JsonValue) -> str:
            task = schedule.create(
                title=title,
                prompt="x",
                timing={"kind": "after", "after_seconds": 300},
                target=target,
            )
            return task.id

        current_by_id = create("当前会话", {"kind": "session", "session_id": header.id})
        current_by_path = create("按路径", {"kind": "session", "session_path": str(session_path)})
        other = create("别的会话", {"kind": "session", "session_id": "other"})
        fresh = create("新会话", {"kind": "new"})
        app = WebApp(
            agent,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(session_path),
        )
        try:
            payload = app.overview()
        finally:
            app.close()
        rows = cast(list[JsonValue], payload["schedule"])
        flags = {
            cast(str, cast(dict[str, JsonValue], row)["id"]): cast(dict[str, JsonValue], row)[
                "targets_current"
            ]
            for row in rows
        }
        self.assertEqual(
            flags,
            {current_by_id: True, current_by_path: True, other: False, fresh: False},
        )

    def test_close_tasks_retires_whole_tree(self) -> None:
        session_path = self.root / "tasks.jsonl"
        agent = GeneralAgent(
            profile=AgentProfile(name="kb", system="你是助手."),
            stream=cast(StreamFn, FauxStream([])),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session=SessionStore(session_path, cwd=str(self.root)),
            permissions=Permissions(mode="allow"),
        )
        board = agent.team_board

        def complete(subject: str) -> str:
            task = board.add(subject=subject)
            claimed = board.claim(task_id=task.id, owner="lead", expected_revision=task.revision)
            board.complete(task_id=task.id, owner="lead", expected_revision=claimed.task.revision)
            return task.id

        first = complete("已完成一")
        second = complete("已完成二")
        pending = board.add(subject="还在等")
        app = WebApp(agent, provider="faux", model="faux-1", cwd=str(self.root))
        self.addCleanup(app.close)
        server = self.start_app(app)

        status, payload = self.post_json(server, "/api/tasks/close", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["closed"], [first, second, pending.id])
        self.assertEqual(payload["tasks"], [])
        for task_id in (first, second, pending.id):
            retired = board.get(task_id)
            self.assertIsNotNone(retired)
            assert retired is not None
            self.assertEqual(retired.status, "retired")

        status, payload = self.post_json(server, "/api/tasks/close", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["closed"], [])
        self.assertEqual(payload["tasks"], [])


class PortConflictTest(ServerTest):
    """同一端口不能被两个服务同时监听, 否则请求会落到旧进程."""

    def test_second_server_cannot_share_the_port(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        app = WebApp(self.runtime(FauxStream([])), provider="faux", model="faux-1")
        self.addCleanup(app.close)
        created: WebServer | None = None
        try:
            with self.assertRaises(OSError):
                created = WebServer(app, port=server.port)
        finally:
            if created is not None:
                created.server_close()


class CommandsTest(ServerTest):
    def test_commands_include_extension_and_skill_but_no_tools(self) -> None:
        runtime = self.runtime(
            FauxStream([]),
            extensions=(self.write_extension(),),
            skills=(self.write_skill(),),
        )
        server = self.start(runtime)
        status, payload = self.get_json(server, "/api/commands")
        self.assertEqual(status, 200)
        commands = cast(list[JsonValue], payload["commands"])
        self.assertGreaterEqual(len(commands), 6)
        entries = [cast(dict[str, JsonValue], entry) for entry in commands]
        names = [cast(str, entry["name"]) for entry in entries]
        kinds = {cast(str, entry["kind"]) for entry in entries}
        self.assertIn("/skill:demo", names)
        self.assertIn("ping", names)
        self.assertIn("/help", names)
        self.assertEqual(kinds, {"builtin", "extension", "skill"})
        for tool_name in ("read", "write", "edit", "bash", "skill"):
            self.assertNotIn(tool_name, names)

    def test_commands_without_extensions_or_skills_are_builtin_only(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.get_json(server, "/api/commands")
        self.assertEqual(status, 200)
        entries = [
            cast(dict[str, JsonValue], entry)
            for entry in cast(list[JsonValue], payload["commands"])
        ]
        self.assertEqual({cast(str, entry["kind"]) for entry in entries}, {"builtin"})

    def test_unexpected_get_error_is_a_500(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        with mock.patch.object(server.app, "commands", side_effect=RuntimeError("炸了")):
            status, payload = self.get_json(server, "/api/commands")
        self.assertEqual(status, 500)
        self.assertIn("炸了", cast(str, payload["error"]))


class RoutingTest(ServerTest):
    """路由层只调 WebApp 的公开方法, 不自己读 Runtime 或事件缓冲."""

    def test_the_http_layer_only_calls_the_web_app_surface(self) -> None:
        app = mock.Mock(spec=WebApp)
        app.commands.return_value = []
        app.sessions.return_value = {"current": None, "sessions": []}
        app.history.return_value = {"path": None, "messages": [], "last_event_id": 0}
        app.chat.return_value = {"ok": True}
        app.steer.return_value = {"ok": True}
        app.abort.return_value = {"ok": True}
        app.update_settings.return_value = {
            "provider": "faux",
            "model": "faux-1",
            "thinking": None,
        }
        models_payload: dict[str, object] = {
            "providers": [],
            "models_file": "models.json",
            "current": {"provider": "faux", "model": "faux-1"},
        }
        app.models.return_value = models_payload
        app.update_models.return_value = models_payload
        app.open_session.return_value = {"current": None, "sessions": []}
        app.new_session.return_value = {"current": None, "sessions": []}
        app.rename_session.return_value = {"current": None, "sessions": []}
        app.delete_session.return_value = {"current": None, "sessions": []}
        overview_payload: dict[str, object] = {
            "workspace": {"name": "tao", "path": "."},
            "profile": "",
            "session_id": None,
            "running": False,
            "subagents": [],
            "schedule": [],
            "tasks": [],
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        app.overview.return_value = overview_payload
        app.close_tasks.return_value = {**overview_payload, "closed": []}
        server = self.start_app(cast(WebApp, app))

        self.assertEqual(self.get_json(server, "/api/commands")[0], 200)
        self.assertEqual(self.get_json(server, "/api/models")[0], 200)
        self.assertEqual(self.get_json(server, "/api/sessions")[0], 200)
        self.assertEqual(self.get_json(server, "/api/history")[0], 200)
        self.assertEqual(self.get_json(server, "/api/overview")[0], 200)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "你好"})[0], 200)
        self.assertEqual(self.post_json(server, "/api/steer", {"text": "插话"})[0], 200)
        self.assertEqual(self.post_json(server, "/api/abort")[0], 200)
        self.assertEqual(self.post_json(server, "/api/settings", {})[0], 200)
        self.assertEqual(self.post_json(server, "/api/models", {"providers": []})[0], 200)
        self.assertEqual(self.post_json(server, "/api/tasks/close", {})[0], 200)
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": "x"})[0], 200)
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        self.assertEqual(
            self.post_json(server, "/api/sessions/rename", {"path": "x", "name": "新名"})[0], 200
        )
        self.assertEqual(self.post_json(server, "/api/sessions/delete", {"path": "x"})[0], 200)

        # 替身只有 WebApp 的公开面, 路由若碰 Runtime 或缓冲会直接抛属性错误.
        app.assert_has_calls(
            [
                mock.call.commands(),
                mock.call.models(),
                mock.call.sessions(),
                mock.call.history(None),
                mock.call.overview(),
                mock.call.chat("你好"),
                mock.call.steer("插话"),
                mock.call.abort(),
                mock.call.update_settings({}),
                mock.call.update_models({"providers": []}),
                mock.call.close_tasks(),
                mock.call.open_session({"path": "x"}),
                mock.call.new_session(),
                mock.call.rename_session({"path": "x", "name": "新名"}),
                mock.call.delete_session({"path": "x"}),
            ]
        )
        self.assertEqual(len(app.method_calls), 15)
        app.chat.assert_called_once_with("你好")


class ChatTest(ServerTest):
    def test_ag_ui_and_tao_replay_the_same_turn(self) -> None:
        server = self.start(self.runtime(FauxStream([FauxStep(text="你好")])))
        self.post_json(server, "/api/chat", {"text": "问"})
        events = EventStream(server, "/api/events")
        self.addCleanup(events.close)
        end = event_data(events.wait("RUN_FINISHED"))
        start = event_data(events.wait("RUN_STARTED"))
        self.assertEqual(end["runId"], start["runId"])
        self.assertEqual(
            event_data(events.wait("TEXT_MESSAGE_START"))["messageId"],
            event_data(events.wait("TEXT_MESSAGE_END"))["messageId"],
        )
        self.assertEqual(
            "".join(
                str(event_data(e)["delta"])
                for e in events.snapshot()
                if e["event"] == "TEXT_MESSAGE_CONTENT"
            ),
            "你好",
        )
        tao = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(tao.close)
        tao.wait("agent_end")
        self.assertEqual(text_deltas(tao.snapshot()), "你好")

    def test_chat_streams_text_updates_and_agent_end(self) -> None:
        stream = FauxStream([FauxStep(thinking="想", text="你好")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(server, "/api/chat", {"text": "问"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        end = events.wait("agent_end")
        all_events = events.snapshot()
        self.assertEqual(text_deltas(all_events), "你好")
        self.assertIn("message_start", events.names())
        self.assertIn("message_end", events.names())
        self.assertIn("message_update", events.names())
        ids = [cast(int, event["id"]) for event in all_events]
        self.assertEqual(ids, list(range(ids[0], ids[0] + len(ids))))
        self.assertEqual(ids[0], 1)
        self.assertEqual(event_data(end)["message_count"], 1)

    def test_thinking_deltas_are_marked(self) -> None:
        server = self.start(self.runtime(FauxStream([FauxStep(thinking="想一下", text="好")])))
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "问"})
        events.wait("agent_end")
        thinking = "".join(
            cast(str, event_data(event).get("thinking", ""))
            for event in events.snapshot()
            if event["event"] == "message_update"
        )
        self.assertEqual(thinking, "想一下")

    def test_second_chat_while_running_is_a_conflict(self) -> None:
        runtime, _ = self.slow_runtime(delay=0.2, answer="不该出现")
        server = self.start(runtime)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "第一问"})[0], 200)
        status, payload = self.post_json(server, "/api/chat", {"text": "第二问"})
        self.assertEqual(status, 409)
        self.assertIn("运行中", cast(str, payload["error"]))
        self.post_json(server, "/api/abort")

    def test_skill_command_expands_the_body(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(self.write_skill(),)))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "/skill:demo"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(cast(UserMessage, first).content, "# 步骤\n先做这个.")

    def test_unknown_skill_is_a_404(self) -> None:
        server = self.start(self.runtime(FauxStream([]), skills=(self.write_skill(),)))
        status, payload = self.post_json(server, "/api/chat", {"text": "/skill:nope"})
        self.assertEqual(status, 404)
        self.assertIn("未知技能", cast(str, payload["error"]))
        self.assertIn("demo", cast(str, payload["error"]))

    def test_skill_prefix_without_slash_also_expands(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(self.write_skill(),)))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "skill:demo"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(cast(UserMessage, first).content, "# 步骤\n先做这个.")

    def test_empty_skill_name_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([]), skills=(self.write_skill(),)))
        status, payload = self.post_json(server, "/api/chat", {"text": "/skill:"})
        self.assertEqual(status, 400)
        self.assertIn("用法", cast(str, payload["error"]))

    def test_skill_without_catalog_is_a_404(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/chat", {"text": "/skill:demo"})
        self.assertEqual(status, 404)
        self.assertIn("未知技能", cast(str, payload["error"]))

    def test_extension_command_returns_output_without_a_run(self) -> None:
        stream = FauxStream([])
        server = self.start(self.runtime(stream, extensions=(self.write_extension(),)))
        status, payload = self.post_json(server, "/api/chat", {"text": "/cmd ping 你好"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["output"], "pong 你好")
        self.assertEqual(stream.requests, [])

    def test_unknown_extension_command_returns_the_repl_error(self) -> None:
        server = self.start(self.runtime(FauxStream([]), extensions=(self.write_extension(),)))
        status, payload = self.post_json(server, "/api/chat", {"text": "/cmd nope"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["output"], "未知命令: nope")

    def test_builtin_commands_return_text_without_a_run(self) -> None:
        stream = FauxStream([])
        server = self.start(self.runtime(stream, skills=(self.write_skill(),)))
        help_status, help_payload = self.post_json(server, "/api/chat", {"text": "/help"})
        self.assertEqual(help_status, 200)
        self.assertIn("/skill:", cast(str, help_payload["output"]))
        commands = self.post_json(server, "/api/chat", {"text": "/commands"})[1]
        self.assertIn("/skill:demo", cast(str, commands["output"]))
        settings = self.post_json(server, "/api/chat", {"text": "/settings"})[1]
        self.assertIn("provider: faux", cast(str, settings["output"]))
        hint = self.post_json(server, "/api/chat", {"text": "/settings thinking high"})[1]
        self.assertIn("provider: faux", cast(str, hint["output"]))
        quit_payload = self.post_json(server, "/api/chat", {"text": "/quit"})[1]
        self.assertIn("关闭页面", cast(str, quit_payload["output"]))
        self.assertEqual(stream.requests, [])

    def test_empty_text_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/chat", {"text": "   "})
        self.assertEqual(status, 400)
        self.assertIn("text", cast(str, payload["error"]))

    def test_missing_text_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _ = self.post_json(server, "/api/chat", {})
        self.assertEqual(status, 400)

    def test_invalid_json_body_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, raw = self.request(
            server,
            "POST",
            "/api/chat",
            b"{bad",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertIn("JSON", json.loads(raw)["error"])

    def test_json_string_body_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, raw = self.post(server, "/api/chat", "{bad")
        self.assertEqual(status, 400)
        self.assertIn("对象", json.loads(raw)["error"])

    def test_bad_content_length_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, raw = self.request(
            server,
            "POST",
            "/api/chat",
            b"",
            headers={"Content-Type": "application/json", "Content-Length": "abc"},
        )
        self.assertEqual(status, 400)
        self.assertIn("Content-Length", json.loads(raw)["error"])

    def test_oversized_body_is_a_413(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, raw = self.request(
            server,
            "POST",
            "/api/chat",
            b"",
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_REQUEST_BYTES + 1),
            },
        )
        self.assertEqual(status, 413)
        self.assertIn("太大", json.loads(raw)["error"])

    def test_unexpected_post_error_is_a_500(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        with mock.patch.object(server.app, "chat", side_effect=RuntimeError("炸了")):
            status, payload = self.post_json(server, "/api/chat", {"text": "问"})
        self.assertEqual(status, 500)
        self.assertIn("炸了", cast(str, payload["error"]))

    def test_unexpected_run_failure_is_an_error_event(self) -> None:
        runtime = self.runtime(FauxStream([]))

        async def broken_run(prompt: str) -> AsyncIterator[AgentEvent]:
            del prompt
            raise RuntimeError("循环炸了")
            yield AgentStart()

        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        with mock.patch.object(runtime, "run", broken_run):
            self.post_json(server, "/api/chat", {"text": "问"})
            error = events.wait("run_error")
        self.assertIn("循环炸了", cast(str, event_data(error)["message"]))

    def test_slow_extension_command_times_out(self) -> None:
        server = self.start(self.runtime(FauxStream([]), extensions=(self.write_extension(),)))
        with mock.patch("app.web.handlers.SUBMIT_TIMEOUT_SECONDS", 0.01):
            status, payload = self.post_json(server, "/api/chat", {"text": "/cmd slow"})
        self.assertEqual(status, 504)
        self.assertIn("超时", cast(str, payload["error"]))

    def test_unknown_api_is_a_404(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        self.assertEqual(self.get_json(server, "/api/nope")[0], 404)
        self.assertEqual(self.post_json(server, "/api/nope", {})[0], 404)


PNG_ABC = base64.b64encode(b"abc").decode("ascii")
PNG_DEF = base64.b64encode(b"def").decode("ascii")


class ChatImagesTest(ServerTest):
    """带图的一轮: 文本块在前, 图片块按顺序在后; 非法输入在边界拦下."""

    def image(self, data: str = PNG_ABC, mime: str = "image/png") -> dict[str, str]:
        return {"mime_type": mime, "data": data}

    def last_user(self, stream: FauxStream) -> UserMessage:
        message = stream.requests[-1].messages[-1]
        self.assertIsInstance(message, UserMessage)
        return cast(UserMessage, message)

    def test_text_block_comes_first_then_images_in_order(self) -> None:
        stream = FauxStream([FauxStep(text="看到了")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server,
            "/api/chat",
            {"text": "看图", "images": [self.image(PNG_ABC), self.image(PNG_DEF)]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        events.wait("agent_end")
        content = self.last_user(stream).content
        self.assertIsInstance(content, list)
        blocks = cast(list[TextContent | ImageContent], content)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0], TextContent(text="看图"))
        self.assertEqual(blocks[1], ImageContent(data=PNG_ABC, mime_type="image/png"))
        self.assertEqual(blocks[2], ImageContent(data=PNG_DEF, mime_type="image/png"))

    def test_image_without_text_is_allowed(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "", "images": [self.image()]})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        content = self.last_user(stream).content
        self.assertEqual(
            cast(list[TextContent | ImageContent], content),
            [ImageContent(data=PNG_ABC, mime_type="image/png")],
        )

    def test_unsupported_mime_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(
            server, "/api/chat", {"text": "问", "images": [self.image(mime="text/plain")]}
        )
        self.assertEqual(status, 400)
        self.assertIn("mime_type", cast(str, payload["error"]))

    def test_malformed_base64_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(
            server, "/api/chat", {"text": "问", "images": [self.image(data="!!!!")]}
        )
        self.assertEqual(status, 400)
        self.assertIn("base64", cast(str, payload["error"]))

    def test_oversized_image_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        with mock.patch("app.web.server.MAX_IMAGE_BYTES", 2):
            status, payload = self.post_json(
                server, "/api/chat", {"text": "问", "images": [self.image()]}
            )
        self.assertEqual(status, 400)
        self.assertIn("上限", cast(str, payload["error"]))

    def test_too_many_images_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        too_many = [self.image() for _ in range(MAX_IMAGES + 1)]
        status, payload = self.post_json(server, "/api/chat", {"text": "问", "images": too_many})
        self.assertEqual(status, 400)
        self.assertIn("最多", cast(str, payload["error"]))

    def test_images_must_be_an_array_of_objects(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        bad: list[object] = [{}, [3]]
        for images in bad:
            status, _ = self.post_json(server, "/api/chat", {"text": "问", "images": images})
            self.assertEqual(status, 400, images)

    def test_text_only_model_is_a_clear_400(self) -> None:
        app = WebApp(
            self.runtime(FauxStream([])),
            provider="moonshot",
            model="kimi-k2",
        )
        self.addCleanup(app.close)
        server = self.start_app(app)
        status, payload = self.post_json(
            server, "/api/chat", {"text": "看图", "images": [self.image()]}
        )
        self.assertEqual(status, 400)
        message = cast(str, payload["error"])
        self.assertIn("不支持图片", message)
        self.assertIn("kimi-k2", message)

    def test_image_model_passes_the_gate(self) -> None:
        """闸门读模型的 input 模态; tai-test 的模型声明了 image, 带图能进一轮."""
        stream = FauxStream([FauxStep(text="看到了")])
        app = WebApp(
            self.runtime(stream),
            provider="tai-test",
            model="glm-5.3-flash",
        )
        self.addCleanup(app.close)
        server = self.start_app(app)
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server,
            "/api/chat",
            {"text": "看图", "images": [self.image(), self.image(PNG_DEF), self.image()]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        events.wait("agent_end")
        self.assertEqual(len(stream.requests), 1)

    def test_slash_command_with_images_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        for command in ("/help", "/cmd", "/settings"):
            status, payload = self.post_json(
                server, "/api/chat", {"text": command, "images": [self.image()]}
            )
            self.assertEqual(status, 400, command)
            self.assertIn("不带图", cast(str, payload["error"]))


class SteerAbortTest(ServerTest):
    def test_steer_when_idle_is_a_conflict(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/steer", {"text": "插话"})
        self.assertEqual(status, 409)
        self.assertIn("没有运行中", cast(str, payload["error"]))

    def test_steer_without_text_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/steer", {"text": "  "})
        self.assertEqual(status, 400)
        self.assertIn("text", cast(str, payload["error"]))

    def test_abort_when_idle_is_a_conflict(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/abort")
        self.assertEqual(status, 409)
        self.assertIn("没有运行中", cast(str, payload["error"]))

    def test_steer_reaches_the_next_request(self) -> None:
        runtime, stream = self.slow_runtime(delay=0.3, answer="收到")
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        status, payload = self.post_json(server, "/api/steer", {"text": "插话"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        events.wait("agent_end")
        self.assertEqual(len(stream.requests), 2)
        users = [
            message.content
            for message in stream.requests[1].messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        self.assertEqual(users, ["第一问", "插话"])

    def test_abort_stops_the_running_turn(self) -> None:
        runtime, stream = self.slow_runtime(delay=0.3, answer="不该出现")
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        status, payload = self.post_json(server, "/api/abort")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        events.wait("agent_end")
        self.assertEqual(text_deltas(events.snapshot()), "")
        self.assertEqual(len(stream.requests), 1)
        error = events.wait("run_error")
        self.assertIn("已中止", cast(str, event_data(error)["message"]))
        self.assertEqual(self.post_json(server, "/api/abort")[0], 409)


class LifecycleTest(ServerTest):
    def test_app_close_is_idempotent(self) -> None:
        app = WebApp(self.runtime(FauxStream([])), provider="faux", model="faux-1")
        self.addCleanup(app.close)
        app.close()
        app.close()
        self.assertTrue(app.events.closed)

    def test_requests_after_close_report_503(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        server.app.close()
        status, payload = self.post_json(server, "/api/chat", {"text": "问"})
        self.assertEqual(status, 503)
        self.assertIn("停止", cast(str, payload["error"]))


class SettingsTest(ServerTest):
    def setUp(self) -> None:
        super().setUp()
        self.factory_calls: list[tuple[str, str]] = []

        def factory(provider: str, model: str) -> StreamFn:
            self.factory_calls.append((provider, model))
            if provider == "bad":
                raise ProviderError("没有这个供应商")
            return FauxStream([FauxStep(text="新流")])

        self.factory = factory

    def test_format_persists_without_exposing_other_settings(self) -> None:
        from app.settings import load_settings, settings_file

        settings_file().write_text('{"database":"private"}', encoding="utf-8")
        server = self.start(self.runtime(FauxStream([])))
        status, data = self.post_json(server, "/api/settings", {"format": "tao/v1"})
        self.assertEqual(status, 200)
        self.assertEqual(data["format"], "tao/v1")
        self.assertNotIn("database", data)
        self.assertEqual(load_settings(), {"format": "tao/v1", "database": "private"})
        self.assertEqual(self.post_json(server, "/api/settings", {"format": "bad"})[0], 400)
        self.assertEqual(load_settings()["format"], "tao/v1")

    def test_show_and_change_thinking(self) -> None:
        server = self.start(self.runtime(FauxStream([])), stream_factory=self.factory)
        status, payload = self.post_json(server, "/api/settings", {})
        self.assertEqual(status, 200)
        self.assertEqual(
            (payload["provider"], payload["model"], payload["thinking"]), ("faux", "faux-1", None)
        )
        status, payload = self.post_json(server, "/api/settings", {"thinking": "high"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["thinking"], "high")
        self.assertEqual(server.app.runtime.thinking_level, "high")

    def test_unknown_thinking_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])), stream_factory=self.factory)
        status, payload = self.post_json(server, "/api/settings", {"thinking": "ultra"})
        self.assertEqual(status, 400)
        self.assertIn("未知思考档位", cast(str, payload["error"]))

    def test_provider_requires_model(self) -> None:
        server = self.start(self.runtime(FauxStream([])), stream_factory=self.factory)
        status, payload = self.post_json(server, "/api/settings", {"provider": "p"})
        self.assertEqual(status, 400)
        self.assertIn("一起给", cast(str, payload["error"]))

    def test_blank_model_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])), stream_factory=self.factory)
        status, _ = self.post_json(server, "/api/settings", {"provider": "p", "model": " "})
        self.assertEqual(status, 400)

    def test_model_switch_builds_a_stream_first(self) -> None:
        server = self.start(self.runtime(FauxStream([])), stream_factory=self.factory)
        status, payload = self.post_json(server, "/api/settings", {"provider": "p", "model": "m"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["provider"], "p")
        self.assertEqual(payload["model"], "m")
        self.assertEqual(self.factory_calls, [("p", "m")])
        # 同一个目标不重复造流.
        self.post_json(server, "/api/settings", {"provider": "p", "model": "m"})
        self.assertEqual(self.factory_calls, [("p", "m")])

    def test_failed_model_switch_keeps_the_old_settings(self) -> None:
        server = self.start(self.runtime(FauxStream([])), stream_factory=self.factory)
        status, payload = self.post_json(server, "/api/settings", {"provider": "bad", "model": "m"})
        self.assertEqual(status, 400)
        self.assertIn("切换模型失败", cast(str, payload["error"]))
        status, current = self.post_json(server, "/api/settings", {})
        self.assertEqual(status, 200)
        self.assertEqual((current["provider"], current["model"]), ("faux", "faux-1"))

    def test_model_switch_without_factory_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/settings", {"provider": "p", "model": "m"})
        self.assertEqual(status, 400)
        self.assertIn("流工厂", cast(str, payload["error"]))

    def test_settings_are_rejected_while_running(self) -> None:
        runtime, _ = self.slow_runtime(delay=0.2, answer="不该出现")
        server = self.start(runtime, stream_factory=self.factory)
        self.post_json(server, "/api/chat", {"text": "问"})
        status, payload = self.post_json(server, "/api/settings", {"thinking": "high"})
        self.assertEqual(status, 409)
        self.assertIn("运行中", cast(str, payload["error"]))
        self.post_json(server, "/api/abort")


class ModelsConfigTest(ServerTest):
    def setUp(self) -> None:
        super().setUp()
        self.models_file = self.root / "models.json"
        self.models_file.write_text('{"providers": {}}', encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"TAO_MODELS_FILE": str(self.models_file)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_models(self, providers: dict[str, object]) -> None:
        self.models_file.write_text(
            json.dumps({"providers": providers}, ensure_ascii=False),
            encoding="utf-8",
        )

    def user_document(self) -> dict[str, object]:
        parsed: object = json.loads(self.models_file.read_text(encoding="utf-8"))
        self.assertIsInstance(parsed, dict)
        return cast("dict[str, object]", parsed)

    def catalog_providers(self, server: WebServer) -> list[dict[str, object]]:
        status, data = self.get_json(server, "/api/models")
        self.assertEqual(status, 200)
        providers: object = data["providers"]
        self.assertIsInstance(providers, list)
        return cast("list[dict[str, object]]", providers)

    def provider_from(
        self, providers: list[dict[str, object]], provider_id: str
    ) -> dict[str, object]:
        return next(item for item in providers if item.get("id") == provider_id)

    def models_from(self, provider: dict[str, object]) -> list[dict[str, object]]:
        models: object = provider.get("models")
        self.assertIsInstance(models, list)
        return cast("list[dict[str, object]]", models)

    def test_models_lists_merged_catalog_and_models_file(self) -> None:
        self.write_models({"tai-test": {"baseUrl": "https://proxy.example/v1"}})
        server = self.start(self.runtime(FauxStream([])))

        status, data = self.get_json(server, "/api/models")

        self.assertEqual(status, 200)
        self.assertEqual(data["models_file"], str(self.models_file))
        self.assertEqual(data["current"], {"provider": "faux", "model": "faux-1"})
        providers = cast("list[dict[str, JsonValue]]", data["providers"])
        ids = [cast(str, item["id"]) for item in providers]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(ids, ["deepseek", "moonshot", "ollama", "tai-test"])
        tai = next(item for item in providers if item["id"] == "tai-test")
        models = cast("list[dict[str, JsonValue]]", tai["models"])
        model = next(item for item in models if item["id"] == "deepseek-v4.1-flash-1017")
        self.assertEqual(model["context_window"], 1_000_000)
        self.assertEqual(model["max_output"], 393_216)
        self.assertEqual(model["input"], ["text", "image"])
        self.assertTrue(cast(bool, model["reasoning"]))
        self.assertIsNone(model["name"])

    def test_save_updates_model_and_preserves_provider_fields(self) -> None:
        self.write_models(
            {
                "tai-test": {
                    "baseUrl": "https://proxy.example/v1",
                    "apiKey": "$TAI_TEST_API_KEY",
                    "compat": {"developerRole": True},
                }
            }
        )
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        tai = self.provider_from(providers, "tai-test")
        models = self.models_from(tai)
        target = next(item for item in models if item["id"] == "deepseek-v4.1-flash-1017")
        target["context_window"] = 200_000
        target["name"] = "DeepSeek 演示"
        target["max_output"] = 100_000
        target["input"] = ["text"]
        target["reasoning"] = False

        status, data = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "tai-test", "models": models}]},
        )

        self.assertEqual(status, 200)
        self.assertEqual(data["current"], {"provider": "faux", "model": "faux-1"})
        document = self.user_document()
        providers_doc = cast("dict[str, object]", document["providers"])
        tai_doc = cast("dict[str, object]", providers_doc["tai-test"])
        self.assertEqual(tai_doc["baseUrl"], "https://proxy.example/v1")
        self.assertEqual(tai_doc["apiKey"], "$TAI_TEST_API_KEY")
        self.assertEqual(tai_doc["compat"], {"developerRole": True})
        entries = cast("list[dict[str, object]]", tai_doc["models"])
        entry = next(item for item in entries if item["id"] == "deepseek-v4.1-flash-1017")
        self.assertEqual(entry["contextWindow"], 200_000)
        self.assertEqual(entry["maxTokens"], 100_000)
        self.assertEqual(entry["name"], "DeepSeek 演示")
        self.assertEqual(entry["input"], ["text"])
        self.assertIsNone(entry["thinkingLevelMap"])

        model = find_model(find_provider("tai-test"), "deepseek-v4.1-flash-1017")
        self.assertEqual(model.context_window, 200_000)
        self.assertEqual(model.max_output, 100_000)
        self.assertEqual(model.name, "DeepSeek 演示")
        self.assertEqual(model.input, ("text",))
        self.assertIsNone(model.reasoning_efforts)
        self.assertIsNotNone(model.input_limits)
        self.assertTrue(model.compat.developer_role)

    def test_delete_builtin_model_writes_disabled_marker(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        tai = self.provider_from(providers, "tai-test")
        models = self.models_from(tai)
        kept = [item for item in models if item["id"] != "glm-5.3-flash"]

        status, data = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "tai-test", "models": kept}]},
        )

        self.assertEqual(status, 200)
        rows = cast("list[dict[str, object]]", data["providers"])
        response_tai = next(item for item in rows if item.get("id") == "tai-test")
        self.assertNotIn(
            "glm-5.3-flash",
            [model["id"] for model in self.models_from(response_tai)],
        )
        document = self.user_document()
        providers_doc = cast("dict[str, object]", document["providers"])
        tai_doc = cast("dict[str, object]", providers_doc["tai-test"])
        entries = cast("list[dict[str, object]]", tai_doc["models"])
        self.assertIn({"id": "glm-5.3-flash", "disabled": True}, entries)
        self.assertNotIn(
            "glm-5.3-flash",
            [model.id for model in find_provider("tai-test").models],
        )

    def test_delete_user_model_removes_entry(self) -> None:
        self.write_models(
            {
                "mycompat": {
                    "baseUrl": "https://api.example.com/v1",
                    "api": "openai-completions",
                    "apiKey": "$MYCOMPAT_API_KEY",
                    "models": [{"id": "a"}, {"id": "b"}],
                }
            }
        )
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        mycompat = self.provider_from(providers, "mycompat")
        models = self.models_from(mycompat)
        kept = [item for item in models if item["id"] != "b"]

        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "mycompat", "models": kept}]},
        )

        self.assertEqual(status, 200)
        document = self.user_document()
        providers_doc = cast("dict[str, object]", document["providers"])
        custom_doc = cast("dict[str, object]", providers_doc["mycompat"])
        entries = cast("list[dict[str, object]]", custom_doc["models"])
        self.assertEqual([entry["id"] for entry in entries], ["a"])
        self.assertTrue(all(entry.get("disabled") is not True for entry in entries))
        self.assertEqual([model.id for model in find_provider("mycompat").models], ["a"])

    def test_current_model_cannot_be_deleted_or_renamed(self) -> None:
        runtime = Runtime(
            stream=FauxStream([]),
            provider="tai-test",
            model="deepseek-v4.1-flash-1017",
            cwd=str(self.root),
        )
        app = WebApp(
            runtime,
            provider="tai-test",
            model="deepseek-v4.1-flash-1017",
            cwd=str(self.root),
        )
        self.addCleanup(app.close)
        server = self.start_app(app)
        before = self.models_file.read_text(encoding="utf-8")
        providers = self.catalog_providers(server)
        tai = self.provider_from(providers, "tai-test")
        models = self.models_from(tai)

        deleted = [item for item in models if item["id"] != "deepseek-v4.1-flash-1017"]
        status, payload = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "tai-test", "models": deleted}]},
        )
        self.assertEqual(status, 400)
        self.assertIn("当前正在使用", cast(str, payload["error"]))

        renamed = [dict(item) for item in models]
        for item in renamed:
            if item["id"] == "deepseek-v4.1-flash-1017":
                item["id"] = "renamed-current"
        status, payload = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "tai-test", "models": renamed}]},
        )
        self.assertEqual(status, 400)
        self.assertIn("当前正在使用", cast(str, payload["error"]))
        self.assertEqual(self.models_file.read_text(encoding="utf-8"), before)

    def test_save_rejects_invalid_payloads_without_writing(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        before = self.models_file.read_text(encoding="utf-8")
        providers = self.catalog_providers(server)
        tai = self.provider_from(providers, "tai-test")
        model = self.models_from(tai)[0]

        cases: list[object] = [
            {"providers": [{"id": "nope", "models": [model]}]},
            {"providers": [{"id": "tai-test", "models": [model, dict(model)]}]},
            {
                "providers": [
                    {
                        "id": "tai-test",
                        "models": [{**model, "context_window": "1000"}],
                    }
                ]
            },
            {"providers": [{"id": "tai-test", "models": [{**model, "input": []}]}]},
            {
                "providers": [
                    {
                        "id": "tai-test",
                        "models": [{**model, "input": ["video"]}],
                    }
                ]
            },
            {
                "providers": [
                    {
                        "id": "tai-test",
                        "models": [{**model, "reasoning": "yes"}],
                    }
                ]
            },
            {"providers": "nope"},
        ]
        for payload in cases:
            status, _ = self.post_json(server, "/api/models", payload)
            self.assertEqual(status, 400, payload)
        self.assertEqual(self.models_file.read_text(encoding="utf-8"), before)

    def test_reasoning_toggle_sets_default_map_and_custom_map_is_preserved(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        deepseek = self.provider_from(providers, "deepseek")
        models = self.models_from(deepseek)
        target = models[0]
        self.assertFalse(target["reasoning"])
        target["reasoning"] = True

        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "deepseek", "models": models}]},
        )

        self.assertEqual(status, 200)
        model = find_model(find_provider("deepseek"), "deepseek-chat")
        self.assertEqual(
            model.reasoning_efforts,
            {"off": None, "low": "low", "medium": "medium", "high": "high"},
        )

        self.write_models(
            {"deepseek": {"models": [{"id": "deepseek-chat", "thinkingLevelMap": {"low": "LOW"}}]}}
        )
        providers = self.catalog_providers(server)
        deepseek = self.provider_from(providers, "deepseek")
        models = self.models_from(deepseek)
        models[0]["reasoning"] = True
        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "deepseek", "models": models}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            find_model(find_provider("deepseek"), "deepseek-chat").reasoning_efforts,
            {"low": "LOW"},
        )

        models[0]["reasoning"] = False
        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "deepseek", "models": models}]},
        )
        self.assertEqual(status, 200)
        self.assertIsNone(find_model(find_provider("deepseek"), "deepseek-chat").reasoning_efforts)

    def test_save_refreshes_current_stream(self) -> None:
        calls: list[tuple[str, str]] = []

        def factory(provider: str, model: str) -> StreamFn:
            calls.append((provider, model))
            return FauxStream([])

        runtime = Runtime(
            stream=FauxStream([]),
            provider="tai-test",
            model="deepseek-v4.1-flash-1017",
            cwd=str(self.root),
        )
        app = WebApp(
            runtime,
            provider="tai-test",
            model="deepseek-v4.1-flash-1017",
            stream_factory=factory,
            cwd=str(self.root),
        )
        self.addCleanup(app.close)
        server = self.start_app(app)
        providers = self.catalog_providers(server)
        tai = self.provider_from(providers, "tai-test")
        models = self.models_from(tai)
        for item in models:
            if item["id"] == "deepseek-v4.1-flash-1017":
                item["context_window"] = 500_000

        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "tai-test", "models": models}]},
        )

        self.assertEqual(status, 200)
        self.assertEqual(calls, [("tai-test", "deepseek-v4.1-flash-1017")])

    def test_save_is_rejected_while_running(self) -> None:
        runtime, _ = self.slow_runtime(delay=0.2, answer="不该出现")
        server = self.start(runtime)
        self.post_json(server, "/api/chat", {"text": "问"})

        status, payload = self.post_json(server, "/api/models", {"providers": []})

        self.assertEqual(status, 409)
        self.assertIn("运行中", cast(str, payload["error"]))
        self.post_json(server, "/api/abort")


class EventsTest(ServerTest):
    def test_since_replays_only_later_events(self) -> None:
        stream = FauxStream([FauxStep(text="第一答"), FauxStep(text="第二答")])
        server = self.start(self.runtime(stream))
        first = EventStream(server)
        self.addCleanup(first.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        end = first.wait("agent_end")
        middle = cast(int, end["id"])
        first.close()

        second = EventStream(server, f"/api/events?since={middle}&format=tao/v1")
        self.addCleanup(second.close)
        self.post_json(server, "/api/chat", {"text": "第二问"})
        second.wait("agent_end")
        events = second.snapshot()
        self.assertTrue(events)
        self.assertGreater(cast(int, events[0]["id"]), middle)
        self.assertEqual(text_deltas(events), "第二答")

    def test_last_event_id_header_is_used_for_resume(self) -> None:
        stream = FauxStream([FauxStep(text="第一答"), FauxStep(text="第二答")])
        server = self.start(self.runtime(stream))
        first = EventStream(server)
        self.addCleanup(first.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        middle = cast(int, first.wait("agent_end")["id"])
        first.close()

        second = EventStream(server, headers={"Last-Event-ID": str(middle)})
        self.addCleanup(second.close)
        self.post_json(server, "/api/chat", {"text": "第二问"})
        second.wait("agent_end")
        events = second.snapshot()
        self.assertGreater(cast(int, events[0]["id"]), middle)
        self.assertEqual(text_deltas(events), "第二答")

    def test_comments_keep_the_stream_alive(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
        try:
            connection.request("GET", "/api/events")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            line = response.readline()
            self.assertEqual(line, b": keep-alive\n")
        finally:
            connection.close()

    def test_stream_ends_when_the_server_closes(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        events = EventStream(server)
        self.addCleanup(events.close)
        self.stop(server)
        events.wait_closed()

    def test_bad_since_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.get_json(server, "/api/events?since=abc")
        self.assertEqual(status, 400)
        self.assertIn("since", cast(str, payload["error"]))
        self.assertEqual(self.get_json(server, "/api/events?since=-1")[0], 400)

    def test_unknown_format_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.get_json(server, "/api/events?format=nope")
        self.assertEqual(status, 400)
        self.assertIn("nope", cast(str, payload["error"]))

    def test_explicit_format_is_accepted(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        events = EventStream(server, f"/api/events?format={DEFAULT_FORMAT}")
        self.addCleanup(events.close)
        self.assertEqual(events.status, 200)


class KeepOpenServer:
    """替身服务: 截住 run_web 装配的 WebApp, 退出时不关闭它.

    会话切换测试要 run_web 的真实装配, 又要在 run_web 返回后继续用 HTTP 驱动
    这个 app, 所以不像 FakeWebServer 那样在 __exit__ 里 close.
    """

    instances: ClassVar[list[KeepOpenServer]] = []

    def __init__(self, app: WebApp, *, host: str, port: int) -> None:
        self.app = app
        self.host = host
        self.port = port
        KeepOpenServer.instances.append(self)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def __enter__(self) -> KeepOpenServer:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def serve_forever(self) -> None:
        return None


class SessionTestCase(ServerTest):
    """会话类测试共用的装配: sessions 目录, run_web 的真实构建, 再包一个真服务发 HTTP."""

    def setUp(self) -> None:
        super().setUp()
        self.sessions_dir = self.root / ".tao" / "sessions"
        self.sessions_dir.mkdir(parents=True)
        self.initial = self.sessions_dir / "20261211-100000.jsonl"
        self.initial.touch()
        self.stream = FauxStream([])

    def write_session(self, name: str, text: str = "旧问题") -> Path:
        """在 sessions 目录写一个有历史的会话文件."""
        path = self.sessions_dir / name
        SessionStore(str(path), cwd=str(self.root)).append_message(
            UserMessage(content=text, timestamp=0)
        )
        return path

    def serve(self, app: WebApp) -> WebServer:
        server = WebServer(app, port=0)
        threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="test-sessions",
            daemon=True,
        ).start()
        self.addCleanup(self.stop, server)
        return server

    def start_with_sessions(
        self,
        *,
        stream: FauxStream | None = None,
        skills: Sequence[Path] = (),
        new: bool = False,
        path: Path | None = None,
    ) -> WebServer:
        KeepOpenServer.instances.clear()
        fallback = stream if stream is not None else FauxStream([FauxStep(text="好")])
        self.stream = fallback
        options = ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=None if new else str(path if path is not None else self.initial),
            new_session=new,
            skills=tuple(skills) if skills else None,
        )
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            code = run_web(options, stream=fallback, out=io.StringIO(), err=io.StringIO())
        self.assertEqual(code, 0)
        self.assertEqual(len(KeepOpenServer.instances), 1)
        return self.serve(KeepOpenServer.instances[0].app)


class SessionsTest(SessionTestCase):
    """会话列表, 切换与新建."""

    def test_sessions_lists_the_current_file_and_others(self) -> None:
        self.write_session("20261211-110000.jsonl", "旧")
        self.write_session("20261211-120000.jsonl", "新")
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], str(self.initial.resolve()))
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["sessions"])
        ]
        names = [cast(str, row["name"]) for row in rows]
        self.assertEqual(names[0], "20261211-120000.jsonl")
        self.assertIn(self.initial.name, names)
        current_rows = [row for row in rows if row["current"]]
        self.assertEqual(
            [cast(str, row["path"]) for row in current_rows], [str(self.initial.resolve())]
        )
        for row in rows:
            self.assertIsInstance(row["bytes"], int)
            self.assertIsInstance(row["updated_at"], str)

    def test_sessions_list_skips_non_file_jsonl_entries(self) -> None:
        (self.sessions_dir / "directory.jsonl").mkdir()
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        names = [
            cast(str, cast(dict[str, JsonValue], row)["name"])
            for row in cast(list[JsonValue], payload["sessions"])
            if isinstance(row, dict)
        ]
        self.assertNotIn("directory.jsonl", names)

    def test_current_session_without_file_is_listed_and_openable(self) -> None:
        server = self.start_with_sessions(new=True)
        status, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        current = cast(str, listed["current"])
        self.assertFalse(Path(current).exists())
        rows = [
            cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], listed["sessions"])
            if isinstance(row, dict)
        ]
        current_rows = [row for row in rows if row["path"] == current]
        self.assertEqual(len(current_rows), 1)
        self.assertEqual(current_rows[0]["bytes"], 0)
        self.assertTrue(current_rows[0]["current"])

        status, opened = self.post_json(server, "/api/sessions/open", {"path": current})
        self.assertEqual(status, 200)
        self.assertEqual(opened["current"], current)

    def test_sessions_without_a_directory_is_empty(self) -> None:
        app = WebApp(
            self.runtime(FauxStream([])),
            provider="faux",
            model="faux-1",
            session_backend=JsonlBackend(self.root / "absent"),
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        self.assertIsNone(payload["current"])
        self.assertEqual(payload["sessions"], [])

    def test_open_switches_history_and_emits_session_changed(self) -> None:
        other = self.write_session("20261211-110000.jsonl", "旧问题")
        server = self.start_with_sessions()
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(server, "/api/sessions/open", {"path": str(other)})
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], str(other.resolve()))
        changed = events.wait("session_changed")
        self.assertEqual(event_data(changed)["path"], str(other.resolve()))
        status, _ = self.post_json(server, "/api/chat", {"text": "新问题"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        users = [
            message.content
            for message in self.stream.requests[-1].messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        self.assertIn("旧问题", users)
        self.assertIn("新问题", users)

    def test_open_preserves_provider_model_thinking_and_skills(self) -> None:
        skill_root = self.write_skill()
        server = self.start_with_sessions(skills=(skill_root,))
        catalog = server.app.runtime.skills
        if catalog is None:
            self.fail("Runtime 应有技能目录")
        server.app.runtime.set_thinking_level("high")
        other = self.write_session("20261211-110000.jsonl", "旧问题")
        status, _ = self.post_json(server, "/api/sessions/open", {"path": str(other)})
        self.assertEqual(status, 200)
        runtime = server.app.runtime
        self.assertEqual(runtime.thinking_level, "high")
        self.assertIs(runtime.skills, catalog)
        self.assertEqual((server.app.provider, server.app.model), ("faux", "faux-1"))
        self.assertIn("/skill:demo", [entry.name for entry in server.app.commands()])

    def test_new_creates_a_different_file_without_deleting_the_old(self) -> None:
        server = self.start_with_sessions()
        original = str(self.initial.resolve())
        status, payload = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200)
        current = cast(str, payload["current"])
        self.assertNotEqual(current, original)
        self.assertEqual(Path(current).parent, self.sessions_dir.resolve())
        self.assertTrue(Path(current).is_file())
        self.assertTrue(self.initial.is_file())
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["sessions"])
        ]
        paths = [cast(str, row["path"]) for row in rows]
        self.assertIn(current, paths)
        self.assertIn(original, paths)

    def test_open_and_new_are_conflicts_while_a_turn_runs(self) -> None:
        server = self.start_with_sessions()
        runtime = server.app.runtime

        async def slow_run(prompt: str) -> AsyncIterator[AgentEvent]:
            del prompt
            await asyncio.sleep(0.4)
            yield AgentStart()

        other = self.write_session("20261211-110000.jsonl", "旧问题")
        with mock.patch.object(runtime, "run", slow_run):
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "问"})[0], 200)
            status, payload = self.post_json(server, "/api/sessions/open", {"path": str(other)})
            self.assertEqual(status, 409)
            self.assertIn("运行中", cast(str, payload["error"]))
            self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 409)
        # 等这一轮收尾, 免得清理临时目录时后台线程还在跑.
        time.sleep(0.5)

    def test_open_rejects_paths_outside_the_sessions_dir(self) -> None:
        server = self.start_with_sessions()
        outside = self.root / "outside.jsonl"
        outside.write_text("", encoding="utf-8")
        for raw in (str(outside), "../outside.jsonl"):
            status, payload = self.post_json(server, "/api/sessions/open", {"path": raw})
            self.assertEqual(status, 400, raw)
            self.assertIn("之内", cast(str, payload["error"]))
        self.assertEqual(server.app.session_path, str(self.initial))

    def test_open_requires_an_existing_jsonl_file(self) -> None:
        server = self.start_with_sessions()
        missing = self.sessions_dir / "absent.jsonl"
        status, _ = self.post_json(server, "/api/sessions/open", {"path": str(missing)})
        self.assertEqual(status, 404)
        notes = self.sessions_dir / "notes.txt"
        notes.write_text("", encoding="utf-8")
        status, payload = self.post_json(server, "/api/sessions/open", {"path": str(notes)})
        self.assertEqual(status, 400)
        self.assertIn(".jsonl", cast(str, payload["error"]))

    def test_open_without_a_string_path_is_a_400(self) -> None:
        server = self.start_with_sessions()
        for payload in ({}, {"path": 3}, {"path": "  "}):
            status, _ = self.post_json(server, "/api/sessions/open", payload)
            self.assertEqual(status, 400, payload)

    def test_switching_sessions_needs_a_session_builder(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, payload = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 400)
        self.assertIn("装配器", cast(str, payload["error"]))

    def test_failed_switch_keeps_the_current_session(self) -> None:
        other = self.write_session("20261211-110000.jsonl", "旧问题")

        def broken(target: SessionSwitch) -> Runtime:
            del target
            raise RuntimeError("装配炸了")

        app = WebApp(
            self.runtime(FauxStream([])),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(self.initial),
            session_builder=broken,
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        status, payload = self.post_json(server, "/api/sessions/open", {"path": str(other)})
        self.assertEqual(status, 400)
        self.assertIn("切换会话失败", cast(str, payload["error"]))
        self.assertEqual(app.session_path, str(self.initial))


class SessionActionsTest(SessionTestCase):
    """会话改名与删除: 只动 sessions 目录里的文件, 当前会话要跟着走."""

    def session_names(self, server: WebServer) -> list[str]:
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        rows = cast(list[JsonValue], payload["sessions"])
        return [cast(str, cast(dict[str, JsonValue], row)["name"]) for row in rows]

    def test_rename_moves_the_file_and_returns_the_list(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": "联调记录"}
        )
        self.assertEqual(status, 200)
        renamed = self.sessions_dir / "联调记录.jsonl"
        self.assertTrue(renamed.is_file())
        self.assertFalse(other.exists())
        self.assertIn("联调记录.jsonl", self.session_names(server))
        rows = [
            cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], payload["sessions"])
            if isinstance(row, dict)
        ]
        self.assertIn(str(renamed.resolve()), [cast(str, row["path"]) for row in rows])

    def test_rename_keeps_a_single_jsonl_suffix(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": "记录.jsonl"}
        )
        self.assertEqual(status, 200)
        self.assertTrue((self.sessions_dir / "记录.jsonl").is_file())
        self.assertFalse((self.sessions_dir / "记录.jsonl.jsonl").exists())

    def test_rename_rejects_unusable_names(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        for name in (
            "",
            "  ",
            "..",
            "a/b",
            "a\\b",
            "a:b",
            "a*b",
            "CON",
            "CONIN$",
            "x" * 61,
            "\x7f",
            "\u202eabc",
            "\u200b",
        ):
            status, _ = self.post_json(
                server, "/api/sessions/rename", {"path": str(other), "name": name}
            )
            self.assertEqual(status, 400, name)
        self.assertTrue(other.exists())

    def test_rename_without_a_string_name_is_a_400(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        for payload in ({}, {"path": str(other)}, {"path": str(other), "name": 3}):
            status, _ = self.post_json(server, "/api/sessions/rename", payload)
            self.assertEqual(status, 400, payload)

    def test_rename_rejects_an_existing_target(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        self.write_session("占位.jsonl")
        server = self.start_with_sessions()
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": "占位"}
        )
        self.assertEqual(status, 409)
        self.assertIn("同名", cast(str, payload["error"]))
        self.assertTrue(other.exists())

    def test_rename_current_reopens_on_the_new_path(self) -> None:
        server = self.start_with_sessions()
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(self.initial), "name": "今天"}
        )
        self.assertEqual(status, 200)
        renamed = self.sessions_dir / "今天.jsonl"
        self.assertEqual(payload["current"], str(renamed.resolve()))
        self.assertFalse(self.initial.exists())

        status, _ = self.post_json(server, "/api/chat", {"text": "你好"})
        self.assertEqual(status, 200)
        deadline = time.time() + 3.0
        while time.time() < deadline and renamed.stat().st_size == 0:
            time.sleep(0.02)
        self.assertGreater(renamed.stat().st_size, 0)

    def test_rename_accepts_a_sixty_character_name(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        name = "名" * 60
        status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": name}
        )
        self.assertEqual(status, 200)
        self.assertTrue((self.sessions_dir / f"{name}.jsonl").is_file())

    def test_rename_an_unwritten_current_session_says_so(self) -> None:
        server = self.start_with_sessions(new=True)
        _, listed = self.get_json(server, "/api/sessions")
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": cast(str, listed["current"]), "name": "新名"}
        )
        self.assertEqual(status, 400)
        self.assertIn("落盘", cast(str, payload["error"]))

    def test_rename_to_the_same_name_is_a_noop(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": other.stem}
        )
        self.assertEqual(status, 200)
        self.assertTrue(other.exists())
        self.assertNotIn("20261211-110000-1.jsonl", self.session_names(server))

    def test_rename_can_change_case_of_a_session_file(self) -> None:
        other = self.write_session("OtherName.jsonl")
        server = self.start_with_sessions()
        status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": "othername"}
        )
        self.assertEqual(status, 200)
        names = [path.name for path in self.sessions_dir.iterdir() if path.is_file()]
        self.assertIn("othername.jsonl", names)

    def test_rename_can_change_case_of_the_current_session(self) -> None:
        case_file = self.sessions_dir / "CaseName.jsonl"
        self.initial.rename(case_file)
        server = self.start_with_sessions(path=case_file)
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(case_file), "name": "casename"}
        )
        self.assertEqual(status, 200)
        current = Path(cast(str, payload["current"]))
        self.assertEqual(current.name.lower(), "casename.jsonl")
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["sessions"])
        ]
        self.assertEqual(len([row for row in rows if row["current"]]), 1)
        self.assertFalse(self.initial.exists())

    def test_rename_cannot_take_the_unwritten_current_session_name(self) -> None:
        server = self.start_with_sessions(new=True)
        _, listed = self.get_json(server, "/api/sessions")
        current = Path(cast(str, listed["current"]))
        other = self.write_session("20261211-110000.jsonl")
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": current.stem}
        )
        self.assertEqual(status, 409)
        self.assertEqual(
            payload["error"],
            f"已经有同名会话: {current.name}",
        )
        self.assertTrue(other.exists())
        _, history = self.get_json(server, "/api/history")
        self.assertEqual(history["messages"], [])

    def test_delete_current_keeps_state_when_unlink_fails(self) -> None:
        server = self.start_with_sessions()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("只读")):
            status, _ = self.post_json(server, "/api/sessions/delete", {"path": str(self.initial)})
        self.assertEqual(status, 400)
        self.assertTrue(self.initial.exists())
        _, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(listed["current"], str(self.initial.resolve()))

    def test_delete_current_keeps_the_file_when_the_builder_fails(self) -> None:
        def broken(target: SessionSwitch) -> Runtime:
            del target
            raise RuntimeError("装配炸了")

        app = WebApp(
            self.runtime(FauxStream([])),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(self.initial),
            session_builder=broken,
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        status, _ = self.post_json(server, "/api/sessions/delete", {"path": str(self.initial)})
        self.assertEqual(status, 400)
        self.assertTrue(self.initial.exists())
        self.assertEqual(app.session_path, str(self.initial))

    def test_rename_rejects_paths_outside_the_sessions_dir(self) -> None:
        outside = self.root / "notes.jsonl"
        outside.write_text("", encoding="utf-8")
        server = self.start_with_sessions()
        status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(outside), "name": "挪走"}
        )
        self.assertEqual(status, 400)
        self.assertTrue(outside.exists())

    def test_delete_removes_the_file(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        status, _ = self.post_json(server, "/api/sessions/delete", {"path": str(other)})
        self.assertEqual(status, 200)
        self.assertFalse(other.exists())
        self.assertNotIn(other.name, self.session_names(server))

    def test_delete_current_switches_to_a_new_session(self) -> None:
        server = self.start_with_sessions()
        status, payload = self.post_json(
            server, "/api/sessions/delete", {"path": str(self.initial)}
        )
        self.assertEqual(status, 200)
        self.assertFalse(self.initial.exists())
        current = cast(str, payload["current"])
        self.assertNotEqual(current, str(self.initial.resolve()))
        self.assertTrue(Path(current).is_file())

    def test_delete_an_unwritten_current_session_is_ok(self) -> None:
        server = self.start_with_sessions(new=True)
        _, listed = self.get_json(server, "/api/sessions")
        current = cast(str, listed["current"])
        self.assertFalse(Path(current).exists())
        status, payload = self.post_json(server, "/api/sessions/delete", {"path": current})
        self.assertEqual(status, 200)
        self.assertNotEqual(payload["current"], current)

    def test_delete_rejects_paths_outside_the_sessions_dir(self) -> None:
        outside = self.root / "notes.jsonl"
        outside.write_text("", encoding="utf-8")
        server = self.start_with_sessions()
        status, _ = self.post_json(server, "/api/sessions/delete", {"path": str(outside)})
        self.assertEqual(status, 400)
        self.assertTrue(outside.exists())

    def test_running_current_session_rejects_rename_and_delete(self) -> None:
        runtime = self.runtime(self.slow_stream(), tools={"slow": SlowTool(0.4)})
        app = WebApp(
            runtime,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(self.initial),
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "跑"})[0], 200)

        rename_status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(self.initial), "name": "新名"}
        )
        delete_status, _ = self.post_json(
            server, "/api/sessions/delete", {"path": str(self.initial)}
        )
        self.assertEqual(rename_status, 409)
        self.assertEqual(delete_status, 409)
        self.assertTrue(self.initial.exists())
        self.post_json(server, "/api/abort", {})


class HistoryTest(SessionTestCase):
    """GET /api/history: 从磁盘投影消息, 默认当前文件, ?path= 换文件."""

    def test_history_projects_mixed_messages_in_order(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        store.append_message(SystemMessage(content="提示", timestamp=0))
        store.append_message(UserMessage(content="问题", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[
                    ThinkingContent(thinking="想一下"),
                    TextContent(text="回答"),
                    ToolCall(id="call-1", name="read", arguments={"path": "a.txt"}),
                ],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="call-1",
                tool_name="read",
                content=[TextContent(text="文件内容")],
                is_error=False,
                timestamp=3,
            )
        )
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], str(self.initial.resolve()))
        self.assertIsInstance(payload["last_event_id"], int)
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["messages"])
        ]
        self.assertEqual([row["role"] for row in rows], ["user", "assistant", "tool"])
        self.assertEqual(rows[0], {"role": "user", "text": "问题", "timestamp": 1})
        self.assertEqual(
            rows[1],
            {
                "role": "assistant",
                "text": "回答",
                "thinking": "想一下",
                "tool_calls": [{"id": "call-1", "name": "read", "arguments": {"path": "a.txt"}}],
                "timestamp": 2,
            },
        )
        self.assertEqual(
            rows[2],
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "text": "文件内容",
                "is_error": False,
                "timestamp": 3,
            },
        )

    def test_history_carries_user_images(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        store.append_message(
            UserMessage(
                content=[
                    TextContent(text="看图"),
                    ImageContent(data=PNG_ABC, mime_type="image/png"),
                ],
                timestamp=1,
            )
        )
        store.append_message(UserMessage(content="纯文字", timestamp=2))
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["messages"])
        ]
        self.assertEqual(rows[0]["role"], "user")
        self.assertEqual(rows[0]["text"], "看图")
        self.assertEqual(rows[0]["images"], [{"mime_type": "image/png", "data": PNG_ABC}])
        # 没有图片的旧行不加 images 字段, 线形状保持原样.
        self.assertNotIn("images", rows[1])

    def test_history_joins_text_blocks_and_marks_failed_tools(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        store.append_message(
            UserMessage(
                content=[TextContent(text="第一段"), TextContent(text="第二段")],
                timestamp=1,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="答")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="call-gone",
                tool_name="bash",
                content=[TextContent(text="失败")],
                is_error=True,
                timestamp=3,
            )
        )
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["messages"])
        ]
        self.assertEqual(rows[0]["text"], "第一段第二段")
        self.assertEqual(rows[1]["tool_calls"], [])
        self.assertIs(rows[2]["is_error"], True)

    def test_history_without_path_uses_the_current_file(self) -> None:
        self.write_session(self.initial.name, "当前问题")
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], str(self.initial.resolve()))
        rows = cast(list[JsonValue], payload["messages"])
        self.assertEqual(cast(dict[str, JsonValue], rows[0])["text"], "当前问题")

    def test_history_path_switches_to_another_file(self) -> None:
        self.write_session(self.initial.name, "当前问题")
        other = self.write_session("20261211-110000.jsonl", "另一份问题")
        server = self.start_with_sessions()
        status, payload = self.get_json(server, f"/api/history?path={quote(str(other))}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], str(other.resolve()))
        rows = cast(list[JsonValue], payload["messages"])
        self.assertEqual(cast(dict[str, JsonValue], rows[0])["text"], "另一份问题")

    def test_history_follows_open(self) -> None:
        self.write_session(self.initial.name, "当前问题")
        other = self.write_session("20261211-110000.jsonl", "旧问题")
        server = self.start_with_sessions()
        status, _ = self.post_json(server, "/api/sessions/open", {"path": str(other)})
        self.assertEqual(status, 200)
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], str(other.resolve()))
        rows = cast(list[JsonValue], payload["messages"])
        self.assertEqual(cast(dict[str, JsonValue], rows[0])["text"], "旧问题")

    def test_history_rejects_paths_outside_the_sessions_dir(self) -> None:
        outside = self.root / "outside.jsonl"
        outside.write_text("", encoding="utf-8")
        server = self.start_with_sessions()
        for raw in (str(outside), "../outside.jsonl"):
            status, payload = self.get_json(server, f"/api/history?path={quote(raw)}")
            self.assertEqual(status, 400, raw)
            self.assertIn("之内", cast(str, payload["error"]))

    def test_history_requires_a_jsonl_file(self) -> None:
        notes = self.sessions_dir / "notes.txt"
        notes.write_text("", encoding="utf-8")
        server = self.start_with_sessions()
        status, payload = self.get_json(server, f"/api/history?path={quote(str(notes))}")
        self.assertEqual(status, 400)
        self.assertIn(".jsonl", cast(str, payload["error"]))

    def test_history_missing_file_is_a_404(self) -> None:
        missing = self.sessions_dir / "absent.jsonl"
        server = self.start_with_sessions()
        status, payload = self.get_json(server, f"/api/history?path={quote(str(missing))}")
        self.assertEqual(status, 404)
        self.assertIn("absent.jsonl", cast(str, payload["error"]))

    def test_history_empty_path_is_a_400(self) -> None:
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/history?path=")
        self.assertEqual(status, 400)
        self.assertIn("path", cast(str, payload["error"]))

    def test_history_for_an_unwritten_current_session_is_empty(self) -> None:
        server = self.start_with_sessions(new=True)
        status, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        current = cast(str, listed["current"])
        self.assertFalse(Path(current).exists())
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], current)
        self.assertEqual(payload["messages"], [])
        status, payload = self.get_json(server, f"/api/history?path={quote(current)}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["messages"], [])

    def test_history_without_a_current_session_is_empty(self) -> None:
        app = WebApp(
            self.runtime(FauxStream([])),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        status, payload = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        self.assertIsNone(payload["path"])
        self.assertEqual(payload["messages"], [])


class FakeWebServer:
    """替身服务: 只证明 run_web 装配并进入了 serve_forever."""

    instances: ClassVar[list[FakeWebServer]] = []

    def __init__(self, app: WebApp, *, host: str, port: int) -> None:
        self.app = app
        self.host = host
        self.port = port
        self.served = False
        FakeWebServer.instances.append(self)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def __enter__(self) -> FakeWebServer:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.app.close()

    def serve_forever(self) -> None:
        self.served = True


class RunWebTest(ServerTest):
    def test_run_web_builds_the_app_and_serves(self) -> None:
        FakeWebServer.instances.clear()
        out = io.StringIO()
        err = io.StringIO()
        options = ServeOptions(provider="faux", model="faux-1", cwd=str(self.root), port=8123)
        with mock.patch("app.web.server.WebServer", FakeWebServer):
            code = run_web(options, stream=FauxStream([FauxStep(text="好")]), out=out, err=err)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue(), "http://127.0.0.1:8123\n")
        self.assertEqual(len(FakeWebServer.instances), 1)
        self.assertTrue(FakeWebServer.instances[0].served)

    def start_without_credentials(self, env: Mapping[str, str] | None = None) -> WebServer:
        KeepOpenServer.instances.clear()
        err = io.StringIO()
        options = ServeOptions(provider=DEFAULT_PROVIDER, model=DEFAULT_MODEL, cwd=str(self.root))
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            code = run_web(options, env=env, out=io.StringIO(), err=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        return self.start_app(KeepOpenServer.instances[0].app)

    def test_management_is_per_session_and_child_history_is_read_only(self) -> None:
        server = self.start_without_credentials(env={})
        settings = "/api/settings"
        self.assertIs(self.post_json(server, settings, {})[1]["management"], False)
        self.assertEqual(self.post_json(server, settings, {"management": "false"})[0], 400)
        self.assertIs(self.post_json(server, settings, {"management": True})[1]["management"], True)
        path = self.get_json(server, "/api/sessions")[1]["current"]
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        self.assertIs(self.post_json(server, settings, {})[1]["management"], False)
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": path})[0], 200)
        self.assertIs(self.post_json(server, settings, {})[1]["management"], True)
        for name in ("lead", "../lead.jsonl", "lead/missing"):
            self.assertEqual(self.get_json(server, f"/api/subagents/history?name={name}")[0], 404)

    def test_web_defaults_to_high_and_respects_saved_and_explicit_thinking(self) -> None:
        path = self.root / "thinking.jsonl"

        def start(thinking: str | None = None) -> str | None:
            options = ServeOptions(
                provider="faux",
                model="faux-1",
                cwd=str(self.root),
                session_path=str(path),
                thinking=thinking,
            )
            with mock.patch("app.web.server.WebServer", FakeWebServer):
                self.assertEqual(run_web(options, stream=FauxStream([]), out=io.StringIO()), 0)
            return FakeWebServer.instances[-1].app.runtime.thinking_level

        self.assertEqual(start(), "high")
        SessionStore(path, cwd=str(self.root)).append_thinking_level_change("low")
        self.assertEqual(start(), "low")
        self.assertEqual(start("off"), "off")

    def test_serve_without_key_allows_model_edits_and_session_switch(self) -> None:
        server = self.start_without_credentials(env={})
        status, data = self.get_json(server, "/api/models")
        self.assertEqual(status, 200)
        self.assertEqual(
            self.post_json(server, "/api/models", {"providers": data["providers"]})[0], 200
        )
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        status, _ = self.post_json(
            server, "/api/settings", {"provider": "deepseek", "model": "deepseek-chat"}
        )
        self.assertEqual(status, 200)
        status, _ = self.post_json(
            server, "/api/settings", {"provider": "deepseek", "model": "invalid"}
        )
        self.assertEqual(status, 400)

    def test_missing_key_only_fails_chat_and_credentials_reload(self) -> None:
        from tests.test_provider import fake_server, sse

        credentials = self.root / "missing.yaml"
        chunks = sse([{"choices": [{"delta": {"content": "ready"}, "finish_reason": "stop"}]}])
        with (
            fake_server(chunks=chunks) as upstream,
            mock.patch.dict(
                os.environ,
                {
                    "DSH_CREDENTIALS": str(credentials),
                    "TAI_TEST_API_KEY": "",
                },
            ),
        ):
            Path(os.environ["TAO_MODELS_FILE"]).write_text(
                json.dumps({"providers": {DEFAULT_PROVIDER: {"baseUrl": upstream.base_url}}}),
                encoding="utf-8",
            )
            server = self.start_without_credentials()
            events = EventStream(server)
            self.addCleanup(events.close)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "first"})[0], 200)
            error = events.wait("run_error")
            self.assertIn("TAI_TEST_API_KEY", str(event_data(error)))
            self.assertEqual(upstream.auths, [])
            credentials.write_text("refs:\n  TAI_TEST_API_KEY: test-only\n", encoding="utf-8")
            retry = EventStream(server, f"/api/events?format=tao/v1&since={error['id']}")
            self.addCleanup(retry.close)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "again"})[0], 200)
            retry.wait("agent_end")
            self.assertEqual(text_deltas(retry.snapshot()), "ready")
            self.assertEqual(upstream.auths, ["Bearer test-only"])

    def test_run_web_reports_bind_failure(self) -> None:
        class BrokenServer:
            def __init__(self, app: WebApp, *, host: str, port: int) -> None:
                del app, host, port
                raise OSError("端口被占用")

        err = io.StringIO()
        with mock.patch("app.web.server.WebServer", BrokenServer):
            code = run_web(
                ServeOptions(provider="faux", model="faux-1", cwd=str(self.root)),
                stream=FauxStream([]),
                out=io.StringIO(),
                err=err,
            )
        self.assertEqual(code, 1)
        self.assertIn("端口被占用", err.getvalue())


class CliTest(unittest.TestCase):
    def test_serve_subcommand_builds_serve_options(self) -> None:
        captured: list[ServeOptions] = []

        def fake_run_web(options: ServeOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_web", fake_run_web):
            code = main(
                [
                    "serve",
                    "--provider",
                    "faux",
                    "--model",
                    "faux-1",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8123",
                    "--thinking",
                    "low",
                    "--approval",
                    "allow",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(captured), 1)
        options = captured[0]
        self.assertEqual((options.provider, options.model), ("faux", "faux-1"))
        self.assertEqual((options.host, options.port), ("0.0.0.0", 8123))
        self.assertEqual(options.thinking, "low")
        self.assertEqual(options.approval, "allow")
        self.assertEqual(options.format_name, DEFAULT_FORMAT)
        self.assertFalse(options.new_session)
        self.assertIsNone(options.session_path)

    def test_serve_defaults_to_port_8000(self) -> None:
        captured: list[ServeOptions] = []

        def fake_run_web(options: ServeOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_web", fake_run_web):
            code = main(["serve", "--provider", "faux", "--model", "faux-1"])
        self.assertEqual(code, 0)
        self.assertEqual((captured[0].host, captured[0].port), ("127.0.0.1", 8000))

    def test_serve_rejects_conflicting_session_flags(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["serve", "--new", "--session", "x.jsonl"])

    def test_serve_options_keep_session_rules(self) -> None:
        options = ServeOptions(
            provider="faux", model="faux-1", session_path="x.jsonl"
        ).repl_options()
        self.assertEqual(options.session_path, "x.jsonl")
        self.assertEqual(options.approval, "ask")

    def test_serve_options_keep_read_only(self) -> None:
        options = ServeOptions(provider="faux", model="faux-1", approval="read-only").repl_options()
        self.assertEqual(options.approval, "read-only")


if __name__ == "__main__":
    unittest.main()
