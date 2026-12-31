"""Web 外壳自检: 静态页, 命令表, SSE 流, chat/steer/abort/settings 与 CLI.

跑法 (在仓库根目录): uv run pytest tests/test_web_server.py -q --no-cov
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gc
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import textwrap
import threading
import time
import unittest
import weakref
import zipfile
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar, Literal, cast
from unittest import mock
from urllib.parse import quote, urlencode

from agent.agents import AgentDescriptor, descriptor_event
from agent.general import GeneralAgent
from agent.lead import LeadStore
from agent.permissions import Permissions
from agent.profile import AgentProfile
from agent.runtime import Runtime
from agent.schedule import ScheduleService
from agent.session import (
    JsonlBackend,
    MessageEntry,
    SessionStore,
    session_id_from_path,
    workspace_sessions_dir,
)
from agent.team import TeamBoard
from agent.workspace_note import WorkspaceNotes
from ai.event import AgentEvent, AgentStart, RunIssue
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
from ai.sse import WireEvent
from ai.stream import StreamChunk, StreamDone, StreamFn, StreamRequest, ToolArgsProgress
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    Tool,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)
from app.changeset import ChangeVersion, change_version, record_changeset, record_review
from app.main import DEFAULT_MODEL, DEFAULT_PROVIDER, main
from app.profiles.default import build_profile
from app.repl import StreamFactory
from app.web import (
    DEFAULT_FORMAT,
    MAX_FILES,
    MAX_IMAGES,
    MAX_REQUEST_BYTES,
    ServeOptions,
    SessionSwitch,
    WebApp,
    WebRequestHandler,
    WebServer,
    run_web,
)
from app.web.folder_dialog import FolderDialogError, FolderPick
from app.web.server import build_app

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
    """停在里面等测试放行的只读工具, 让测试在运行中发 steer 与 abort."""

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

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate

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
        deadline = time.monotonic() + 30.0
        while not self.gate.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        return ToolResult(content=[TextContent(text="done")])


class EventStream:
    """读一条 SSE 响应, 在后台线程里按帧收集事件."""

    def __init__(
        self,
        server: WebServer,
        path: str = "/api/events?format=tao/v1",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30.0)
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

    def wait(self, name: str, timeout: float = 15.0) -> dict[str, JsonValue]:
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

    def wait_closed(self, timeout: float = 15.0) -> None:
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
        self.root = Path(self._tmp.name).resolve()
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
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15.0)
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

    def slow_stream(self, answer: str = "不该出现", more: tuple[str, ...] = ()) -> FauxStream:
        call = ToolCall(id="call-slow", name="slow", arguments={})
        steps = [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text=answer)]
        steps.extend(FauxStep(text=text) for text in more)
        return FauxStream(steps)

    def slow_runtime(
        self,
        answer: str = "不该出现",
        more: tuple[str, ...] = (),
        *,
        gate: threading.Event,
    ) -> tuple[Runtime, FauxStream]:
        stream = self.slow_stream(answer, more)
        return self.runtime(stream, tools={"slow": SlowTool(gate)}), stream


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


_DOCUMENT_TITLE = re.compile(r"<title\s*>[\s\S]*?</title\s*>", re.IGNORECASE)
_NATIVE_TITLE = re.compile(
    r"<[a-zA-Z][^>]*\s+title\s*="
    r"|\.title\s*=(?!=)"
    r"""|setAttribute\(\s*[`'"]title[`'"]""",
    re.IGNORECASE,
)


def _mask_document_title(source: str) -> str:
    """只放行不带属性的文档标题 <title>, 其余字符改成空格以保住行号."""

    def blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    return _DOCUMENT_TITLE.sub(blank, source)


def native_title_hits(source: str) -> list[tuple[int, str]]:
    masked = _mask_document_title(source)
    return [
        (masked.count("\n", 0, match.start()) + 1, match.group())
        for match in _NATIVE_TITLE.finditer(masked)
    ]


def test_native_title_detector_allows_document_title_only() -> None:
    """探测器要抓住 title=、setAttribute("title") 和 .title =, 且不误伤文档标题."""
    assert native_title_hits('<button title="选择文件夹"></button>')
    assert native_title_hits("el.title = '提示'")
    assert native_title_hits('el.title="提示"')
    assert native_title_hits('node.setAttribute("title", "提示")')
    assert native_title_hits("node.setAttribute('title', '提示')")
    assert native_title_hits("node.setAttribute(`title`, `提示`)")
    assert not native_title_hits("<title>tao · 本地 agent 会话</title>")
    assert not native_title_hits("const title = '会话性能'")
    assert not native_title_hits("row.title === 'a'")
    assert not native_title_hits('button.dataset.tip = "回到底部"')
    assert not native_title_hits('document.head.querySelector("title").textContent = "tao"')


def test_web_forbids_native_title_tooltips() -> None:
    """静态源码里的原生 title 会漏过只检查个别节点的浏览器脚本.

    verify_web_ui 曾经只看回到底部按钮和任务树, 工作区按钮上的 title
    因此不会失败. 这里扫描整个 static 目录, just check 会跑到.
    """
    root = Path(__file__).resolve().parents[1] / "src/app/static"
    violations: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in {".html", ".js", ".mjs"}:
            continue
        source = path.read_text(encoding="utf-8")
        for line, snippet in native_title_hits(source):
            violations.append(f"{path.relative_to(root)}:{line}: {snippet}")
    assert not violations, "悬停提示请使用 data-tip:\n" + "\n".join(violations)


class WebConnectionTest(unittest.TestCase):
    def test_disconnect_while_waiting_for_next_request(self) -> None:
        for error in (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            with self.subTest(error=error), mock.patch.object(WebRequestHandler, "do_GET") as get:
                sock = mock.Mock()
                sock.makefile.return_value.readline.side_effect = [
                    b"GET / HTTP/1.1\r\n",
                    b"\r\n",
                    error(),
                ]
                WebRequestHandler(sock, ("127.0.0.1", 12345), mock.Mock())
                get.assert_called_once()

    def test_other_read_errors_propagate(self) -> None:
        sock = mock.Mock()
        sock.makefile.return_value.readline.side_effect = OSError("read failed")
        with self.assertRaisesRegex(OSError, "read failed"):
            WebRequestHandler(sock, ("127.0.0.1", 12345), mock.Mock())


class StaticTest(ServerTest):
    def test_index_is_served(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, headers, body = self.request(server, "GET", "/")
        self.assertEqual(server.url, f"http://127.0.0.1:{server.port}")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b'id="chat"', body)
        self.assertIn(b"/app.js", body)

    def test_every_text_field_turns_off_spellcheck(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        html = body.decode()
        self.assertIn('<body spellcheck="false">', html)
        for tag in re.findall(r"<(?:input|textarea)\b[^>]*>", html):
            if re.search(r'type="(?:checkbox|radio|file)"', tag):
                continue
            self.assertIn('spellcheck="false"', tag)
        self.assertIn('id="attachment-input"', html)
        self.assertIn("添加附件".encode(), body)
        script = self.request(server, "GET", "/app.js")[2].decode()
        self.assertIn("addAttachments", script)
        self.assertNotIn('id="image-input"', script)

    def test_index_uses_folder_picker_and_stats_popover(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="workspace-pick"', body)
        self.assertIn("选择文件夹".encode(), body)
        self.assertIn(b'id="stats-popover"', body)
        self.assertIn(b'aria-haspopup="dialog"', body)
        self.assertIn(b'aria-expanded="false"', body)
        self.assertNotIn(b'id="stats-dialog"', body)
        self.assertNotIn(b"webkitdirectory", body)
        script = self.request(server, "GET", "/app.js")[2]
        self.assertIn(b"/api/workspaces/pick", script)
        self.assertIn(b"webkitRelativePath", script)
        self.assertNotIn(b"stats-dialog", script)
        popover = self.request(server, "GET", "/stats-popover.js")[2]
        self.assertIn(b"createStatsPopover", popover)

    def test_index_has_the_session_bar(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        for marker in (b'id="session-list"', b'id="session-new"', b'id="session-current"'):
            self.assertIn(marker, body)
        self.assertIn(b"side-note", body)

    def test_index_has_model_selects_gear_and_config_dialog(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        for marker in (
            b'id="provider" data-setting="provider" role="combobox"',
            b'id="model" data-setting="model" role="combobox"',
            b'id="thinking" data-setting="thinking" role="combobox"',
            b'id="sse-format" data-setting="format" role="combobox"',
            b'id="default-approval" data-setting="approval" role="combobox"',
            b'id="worktree-location" data-setting="worktree" role="combobox"',
            b'id="sandbox" data-setting="sandbox"',
            b'id="models-settings-button"',
            b'href="#i-gear"',
            b'id="settings-button"',
            b'aria-controls="model-menu"',
            b'id="model-menu"',
            b'id="model-menu-providers"',
            b'id="model-menu-search"',
            b'id="model-menu-models"',
            b'id="model-menu-thinking"',
            b'id="settings-panel"',
            b'id="settings-tab-general"',
            b'id="settings-tab-models"',
            b'id="settings-pane-general"',
            b'id="settings-pane-models"',
            b'data-settings-tab="general"',
            b'data-settings-tab="models"',
            b'id="providers-list"',
            b'id="models-add-provider"',
        ):
            self.assertIn(marker, body)
        self.assertNotIn(b'id="process-view"', body)
        self.assertNotIn(b'id="models-panel"', body)
        self.assertNotIn(b'id="models-provider"', body)
        self.assertNotIn(b'id="models-list"', body)
        self.assertIn('placeholder="输入消息\uff0c按 / 查看命令"'.encode(), body)
        self.assertNotIn(b'id="session-title"', body)
        self.assertNotIn(b'id="mode-team"', body)

    def test_javascript_talks_to_the_models_api(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"/api/models", body)
        self.assertIn(b"settings-panel", body)
        self.assertIn(b"data-settings-tab", body)
        status, _, body = self.request(server, "GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn(b".model-card", body)
        self.assertIn(b".provider-card", body)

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
            b'id="activity-pin"',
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
        self.assertIn(b".task-card", body)
        self.assertIn(b".task-detail", body)
        self.assertIn(b".schedule-group", body)
        self.assertNotIn(b".panel-row__close", body)

    def test_mode_rail_uses_fixed_row_with_overflow_menu(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        status, _, body = self.request(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="mode-more-wrap"', body)
        self.assertIn(b'id="mode-more-menu"', body)
        self.assertNotIn(b'id="management-mode"', body)
        self.assertIn(b'id="lead-tab"', body)
        self.assertIn(b'id="pr-mode"', body)
        self.assertIn(b'id="mode-rail-sep"', body)
        self.assertIn(b'id="brief-mode"', body)
        self.assertNotIn(b"mode-rail-track", body)
        self.assertNotIn(b"mode-rail__track", body)
        status, _, body = self.request(server, "GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"layoutModeRail", body)
        self.assertIn(b"syncQuickActions", body)
        self.assertIn(b'matchMedia("(max-width: 640px)")', body)
        self.assertNotIn(b"syncModeRail", body)
        self.assertNotIn(b"modeRailTrack", body)
        status, _, body = self.request(server, "GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn(b".mode-more__menu", body)
        self.assertIn(b".mode-rail__sep", body)
        self.assertNotIn(b".mode-rail__track", body)
        self.assertNotIn(b"mode-rail-sheen", body)
        self.assertNotIn(b"mode-rail-bg", body)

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
            await agent.subagent_manager.wait_agent(names=["lead/scout"], timeout=30.0)
            return agent

        agent = asyncio.run(prepare())
        task = ScheduleService(schedule.path).create(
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
        self.assertIn("/demo", names)
        self.assertNotIn("/skill:demo", names)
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


class ReloadTest(ServerTest):
    """`/reload` 重建当前会话的 Runtime 并重读扩展与技能目录."""

    def build(
        self,
        *,
        extensions: Sequence[Path] = (),
        skills: Sequence[Path] = (),
        stream: StreamFn | None = None,
    ) -> WebServer:
        options = ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(self.root / "session.jsonl"),
            extensions=tuple(str(path) for path in extensions),
            skills=tuple(skills) if skills else None,
        )
        app = build_app(options, stream=stream or FauxStream([]), err=io.StringIO())
        self.addCleanup(app.close)
        return self.start_app(app)

    def write_command_extension(self, note: str) -> Path:
        directory = self.root / "ext"
        directory.mkdir(exist_ok=True)
        path = directory / "commands.py"
        path.write_text(
            textwrap.dedent(
                f"""
                from agent.extensions import RegisteredCommand


                def handler(args: str) -> str:
                    return "{note} " + args


                def activate(api) -> None:
                    api.register_command(
                        RegisteredCommand(name="{note}", description="测试命令", handler=handler)
                    )
                """
            ).lstrip(),
            encoding="utf-8",
        )
        return path

    def command_names(self, server: WebServer) -> list[str]:
        status, payload = self.get_json(server, "/api/commands")
        self.assertEqual(status, 200)
        entries = cast(list[JsonValue], payload["commands"])
        return [cast(str, cast(dict[str, JsonValue], entry)["name"]) for entry in entries]

    def test_reload_rereads_extension_files(self) -> None:
        (self.root / "ext").mkdir()
        server = self.build(extensions=(self.root / "ext",))
        self.assertNotIn("first", self.command_names(server))
        self.write_command_extension("first")
        status, payload = self.post_json(server, "/api/chat", {"text": "/reload"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["output"], "已重新加载扩展与技能")
        names = self.command_names(server)
        self.assertIn("first", names)
        self.assertIn("/reload", names)
        self.write_command_extension("second")
        status, payload = self.post_json(server, "/api/chat", {"text": "/reload"})
        self.assertEqual(status, 200, payload)
        names = self.command_names(server)
        self.assertIn("second", names)
        self.assertNotIn("first", names)
        status, payload = self.post_json(server, "/api/chat", {"text": "/cmd second 参数"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["output"], "second 参数")

    def test_reload_rereads_skill_dirs(self) -> None:
        root = self.root / "skills"
        skill = root / "demo" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: alpha\ndescription: 技能\n---\n正文\n", encoding="utf-8")
        server = self.build(skills=(root,))
        self.assertIn("/alpha", self.command_names(server))
        skill.write_text("---\nname: beta\ndescription: 技能\n---\n正文\n", encoding="utf-8")
        status, payload = self.post_json(server, "/api/chat", {"text": "/reload"})
        self.assertEqual(status, 200, payload)
        names = self.command_names(server)
        self.assertIn("/beta", names)
        self.assertNotIn("/alpha", names)

    def test_reload_rejects_arguments(self) -> None:
        server = self.build()
        status, payload = self.post_json(server, "/api/chat", {"text": "/reload x"})
        self.assertEqual(status, 400)
        self.assertIn("用法: /reload", cast(str, payload["error"]))

    def test_reload_is_refused_while_a_turn_runs(self) -> None:
        gate = threading.Event()

        def blocking(request: StreamRequest) -> Iterator[StreamChunk]:
            del request
            gate.wait(timeout=5)
            yield StreamDone(
                content="好", tool_calls=[], stop_reason="stop", usage=Usage(), thinking=""
            )

        server = self.build(stream=blocking)
        status, _ = self.post_json(server, "/api/chat", {"text": "第一问"})
        self.assertEqual(status, 200)
        status, payload = self.post_json(server, "/api/chat", {"text": "/reload"})
        self.assertEqual(status, 409)
        self.assertIn("本轮结束后重新加载", cast(str, payload["error"]))
        gate.set()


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
        app.archive_session.return_value = {"current": None, "sessions": []}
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
                mock.call.archive_session({"path": "x"}, archived=True),
            ]
        )
        self.assertEqual(len(app.method_calls), 15)
        app.chat.assert_called_once_with("你好")

    def test_send_without_display_is_refused_at_the_http_boundary(self) -> None:
        app = mock.Mock(spec=WebApp)
        app.run_changeset.return_value = {
            "ok": True,
            "send": ["The user approved the reviewed changeset"],
        }
        app.run_quick_action.return_value = {
            "ok": True,
            "send": [{"text": "提示", "display": "快捷动作"}],
        }
        server = self.start_app(cast(WebApp, app))
        status, data = self.post_json(server, "/api/changeset/run", {})
        self.assertEqual(status, 500)
        self.assertIn("send", cast(str, data["error"]))
        status, data = self.post_json(server, "/api/quick-actions", {"id": "x"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["send"], [{"text": "提示", "display": "快捷动作"}])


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

    def test_overview_keeps_context_tokens_when_a_turn_ends(self) -> None:
        class UsageStream:
            def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
                del request
                yield StreamDone(
                    content="好",
                    tool_calls=[],
                    stop_reason="stop",
                    usage=Usage(input=2500, cache_read=500, output=20, total_tokens=3020),
                )

        runtime = Runtime(
            stream=UsageStream(),
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            context_window=10_000,
        )
        server = self.start(runtime)
        events = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(events.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "问"})[0], 200)
        events.wait("agent_end")
        stats = self.get_json(server, "/api/overview")[1]["stats"]
        assert isinstance(stats, dict)
        self.assertEqual(stats["context_tokens"], 3000)
        self.assertEqual(stats["context_window"], 10_000)
        self.assertEqual(stats["steps"], 1)
        self.assertEqual(self.get_json(server, "/api/overview")[1]["stats"], stats)
        cursor = server.app.events.latest_id
        second = EventStream(server, f"/api/events?since={cursor}&format=tao/v1")
        self.addCleanup(second.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "追问"})[0], 200)
        second.wait("agent_end")
        updated = self.get_json(server, "/api/overview")[1]["stats"]
        assert isinstance(updated, dict)
        self.assertEqual(updated["steps"], 2)
        self.assertEqual(updated["total"], 6040)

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
        gate = threading.Event()
        runtime, _ = self.slow_runtime(answer="不该出现", gate=gate)
        server = self.start(runtime)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "第一问"})[0], 200)
        status, payload = self.post_json(server, "/api/chat", {"text": "第二问"})
        self.assertEqual(status, 409)
        self.assertIn("运行中", cast(str, payload["error"]))
        self.post_json(server, "/api/abort")
        gate.set()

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
        self.assertEqual(cast(UserMessage, first).content, "# 步骤\n先做这个.\n\n/skill:demo")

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
        self.assertEqual(cast(UserMessage, first).content, "# 步骤\n先做这个.\n\nskill:demo")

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

    def test_slash_name_loads_the_skill(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(self.write_skill(),)))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "/demo"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(cast(UserMessage, first).content, "# 步骤\n先做这个.\n\n/demo")

    def test_skill_forms_keep_the_trailing_request(self) -> None:
        root = self.write_skill()
        hyphen = root / "demo-two" / "SKILL.md"
        hyphen.parent.mkdir()
        hyphen.write_text(
            "---\nname: demo-two\ndescription: 连字符\n---\n连字符正文\n",
            encoding="utf-8",
        )
        expected = {
            "/demo 请做这个": "# 步骤\n先做这个.\n\n/demo 请做这个",
            "/skill:demo 请做这个": "# 步骤\n先做这个.\n\n/skill:demo 请做这个",
            "skill:demo 再看一眼": "# 步骤\n先做这个.\n\nskill:demo 再看一眼",
            "/demo-two 用连字符": "连字符正文\n\n/demo-two 用连字符",
        }
        for text, body in expected.items():
            stream = FauxStream([FauxStep(text="好")])
            server = self.start(self.runtime(stream, skills=(root,)))
            events = EventStream(server)
            self.addCleanup(events.close)
            status, _ = self.post_json(server, "/api/chat", {"text": text})
            self.assertEqual(status, 200, text)
            events.wait("agent_end")
            first = stream.requests[0].messages[-1]
            self.assertIsInstance(first, UserMessage, text)
            self.assertEqual(cast(UserMessage, first).content, body, text)

    def test_skill_gesture_is_recognized_anywhere(self) -> None:
        root = self.write_skill()
        hyphen = root / "demo-two" / "SKILL.md"
        hyphen.parent.mkdir()
        hyphen.write_text(
            "---\nname: demo-two\ndescription: 连字符\n---\n连字符正文\n",
            encoding="utf-8",
        )
        help_skill = root / "help" / "SKILL.md"
        help_skill.parent.mkdir()
        help_skill.write_text(
            "---\nname: help\ndescription: 不是帮助\n---\n帮助技能\n",
            encoding="utf-8",
        )
        demo = "# 步骤\n先做这个."
        cases = {
            "请用/demo处理这个": f"{demo}\n\n请用/demo处理这个",
            "先看\uff1a/skill:demo\uff0c继续": f"{demo}\n\n先看\uff1a/skill:demo\uff0c继续",
            "前文\n/demo\n后文": f"{demo}\n\n前文\n/demo\n后文",
            "请用 /demo 处理这个": f"{demo}\n\n请用 /demo 处理这个",
            "处理完再调用 /demo": f"{demo}\n\n处理完再调用 /demo",
            "请看 /skill:demo 这里": f"{demo}\n\n请看 /skill:demo 这里",
            "用 /demo 读 /usr/bin 不要管 5/8": f"{demo}\n\n用 /demo 读 /usr/bin 不要管 5/8",
            "句子里的 /help 仍是文字": "句子里的 /help 仍是文字",
        }
        for text, body in cases.items():
            stream = FauxStream([FauxStep(text="好")])
            server = self.start(self.runtime(stream, skills=(root,)))
            events = EventStream(server)
            self.addCleanup(events.close)
            status, _ = self.post_json(server, "/api/chat", {"text": text})
            self.assertEqual(status, 200, text)
            events.wait("agent_end")
            first = stream.requests[0].messages[-1]
            self.assertIsInstance(first, UserMessage, text)
            self.assertEqual(cast(UserMessage, first).content, body, text)

        both = "先 /demo-two 再 /demo 然后再 /demo"
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(root,)))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": both})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(
            cast(UserMessage, first).content,
            f"连字符正文\n\n{demo}\n\n{both}",
        )

    def test_unknown_explicit_skill_reports_only_the_name(self) -> None:
        server = self.start(self.runtime(FauxStream([]), skills=(self.write_skill(),)))
        status, payload = self.post_json(server, "/api/chat", {"text": "/skill:nope 请做"})
        self.assertEqual(status, 404)
        error = cast(str, payload["error"])
        self.assertIn("未知技能: nope", error)
        self.assertNotIn("请做", error)
        status, payload = self.post_json(server, "/api/chat", {"text": "skill:nope"})
        self.assertEqual(status, 404)
        self.assertIn("未知技能: nope", cast(str, payload["error"]))
        status, payload = self.post_json(server, "/api/chat", {"text": "请看 /skill:nope 这里"})
        self.assertEqual(status, 404)
        error = cast(str, payload["error"])
        self.assertIn("未知技能: nope", error)
        self.assertNotIn("这里", error)

    def test_unknown_slash_name_stays_ordinary_text(self) -> None:
        root = self.write_skill()
        for text in (
            "/missing",
            "/demo.",
            "/",
            "看 /usr/bin 与 5/8",
            "https://x/demo foo/demo /demo/sub",
            "提到 skill:demo 即可",
        ):
            stream = FauxStream([FauxStep(text="好")])
            server = self.start(self.runtime(stream, skills=(root,)))
            events = EventStream(server)
            self.addCleanup(events.close)
            status, _ = self.post_json(server, "/api/chat", {"text": text})
            self.assertEqual(status, 200, text)
            events.wait("agent_end")
            first = stream.requests[0].messages[-1]
            self.assertIsInstance(first, UserMessage, text)
            self.assertEqual(cast(UserMessage, first).content, text, text)

    def test_skill_does_not_replace_a_builtin_command(self) -> None:
        root = self.write_skill()
        help_skill = root / "help" / "SKILL.md"
        help_skill.parent.mkdir()
        help_skill.write_text(
            "---\nname: help\ndescription: 不是帮助\n---\n帮助技能\n",
            encoding="utf-8",
        )
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(root,)))
        names = [entry.name for entry in server.app.commands()]
        self.assertEqual(names.count("/help"), 1)
        self.assertIn("/skill:help", names)
        self.assertIn("/demo", names)
        status, payload = self.post_json(server, "/api/chat", {"text": "/help"})
        self.assertEqual(status, 200)
        self.assertIn("命令:", cast(str, payload["output"]))
        self.assertEqual(stream.requests, [])
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "/skill:help 请用"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(cast(UserMessage, first).content, "帮助技能\n\n/skill:help 请用")

    def test_skill_named_like_an_extension_requires_explicit_prefix(self) -> None:
        root = self.write_skill()
        ping = root / "ping" / "SKILL.md"
        ping.parent.mkdir()
        ping.write_text("---\nname: ping\ndescription: 技能\n---\n技能正文\n", encoding="utf-8")
        extension = self.write_extension()
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, extensions=(extension,), skills=(root,)))
        names = [entry.name for entry in server.app.commands()]
        self.assertIn("ping", names)
        self.assertIn("/skill:ping", names)
        self.assertNotIn("/ping", names)
        self.assertEqual(stream.requests, [])
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "/skill:ping 请用"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(cast(UserMessage, first).content, "技能正文\n\n/skill:ping 请用")
        prose = FauxStream([FauxStep(text="好")])
        prose_server = self.start(self.runtime(prose, extensions=(extension,), skills=(root,)))
        prose_events = EventStream(prose_server)
        self.addCleanup(prose_events.close)
        status, _ = self.post_json(prose_server, "/api/chat", {"text": "请调用 /ping"})
        self.assertEqual(status, 200)
        prose_events.wait("agent_end")
        prose_message = prose.requests[0].messages[-1]
        self.assertIsInstance(prose_message, UserMessage)
        self.assertEqual(cast(UserMessage, prose_message).content, "请调用 /ping")

    def test_extension_name_without_a_skill_stays_text(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(
            self.runtime(stream, extensions=(self.write_extension(),), skills=(self.write_skill(),))
        )
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "/slow"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        first = stream.requests[0].messages[-1]
        self.assertIsInstance(first, UserMessage)
        self.assertEqual(cast(UserMessage, first).content, "/slow")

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
        self.assertIn("/compact", cast(str, help_payload["output"]))
        result = self.post_json(server, "/api/chat", {"text": "/compact"})[1]
        self.assertEqual(result["output"], "暂无可压缩的历史")
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "/compact 1"})[0], 400)
        self.assertIn("/skill:", cast(str, help_payload["output"]))
        self.assertIn("/<技能名>", cast(str, help_payload["output"]))
        commands = self.post_json(server, "/api/chat", {"text": "/commands"})[1]
        self.assertIn("/demo", cast(str, commands["output"]))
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

    def test_steer_accepts_an_image_without_text(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="本轮答完", more=("看到了",), gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.addCleanup(gate.set)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        status, payload = self.post_json(
            server, "/api/steer", {"text": "", "images": [self.image()]}
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(
            payload["queued_messages"],
            [{"id": payload["id"], "text": "", "mode": "follow_up", "image_count": 1}],
        )
        gate.set()
        events.wait("agent_end")
        self.assertEqual(
            self.last_user(stream).content, [ImageContent(data=PNG_ABC, mime_type="image/png")]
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
        with mock.patch("app.web.inputs.MAX_IMAGE_BYTES", 2):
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

    def test_text_only_deepseek_does_not_accept_queued_images(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="收到", gate=gate)
        app = WebApp(runtime, provider="deepseek", model="deepseek-chat")
        server = self.start_app(app)
        self.addCleanup(gate.set)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        status, result = self.post_json(
            server, "/api/steer", {"text": "看图", "images": [self.image()]}
        )
        self.assertEqual(status, 400)
        self.assertIn("不支持图片", str(result))
        self.assertEqual(self.get_json(server, "/api/overview")[1]["queued_messages"], [])
        gate.set()
        events.wait("agent_end")
        users = [m.content for m in stream.requests[-1].messages if isinstance(m, UserMessage)]
        self.assertEqual(users, ["第一问"])

    def test_queued_image_survives_attempt_to_switch_to_text_only_model(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="完成", more=("看到了",), gate=gate)
        server = self.start(runtime, stream_factory=lambda provider, model: FauxStream([]))
        self.addCleanup(gate.set)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        self.post_json(server, "/api/steer", {"text": "", "images": [self.image()]})
        switch = {"provider": "deepseek", "model": "deepseek-chat"}
        status, result = self.post_json(server, "/api/settings", switch)
        self.assertEqual(status, 409, result)
        self.assertIn("图片", str(result))
        gate.set()
        events.wait("agent_end")
        self.assertEqual(
            self.last_user(stream).content, [ImageContent(data=PNG_ABC, mime_type="image/png")]
        )
        self.assertEqual(self.post_json(server, "/api/settings", switch)[0], 200)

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
        for command in ("/help", "/commands", "/settings", "/cmd", "/compact", "/reload"):
            status, payload = self.post_json(
                server, "/api/chat", {"text": command, "images": [self.image()]}
            )
            self.assertEqual(status, 400, command)
            self.assertIn("附件", cast(str, payload["error"]))

    def test_skill_slash_with_images_expands_with_images(self) -> None:
        skills = (self.write_skill(),)
        for command in ("/demo", "/skill:demo 请看", "skill:demo 看图", "请用 /demo 看图"):
            stream = FauxStream([FauxStep(text="好")])
            server = self.start(self.runtime(stream, skills=skills))
            events = EventStream(server)
            self.addCleanup(events.close)
            status, payload = self.post_json(
                server, "/api/chat", {"text": command, "images": [self.image()]}
            )
            self.assertEqual(status, 200, (command, payload))
            events.wait("agent_end")
            blocks = cast(list[TextContent | ImageContent], self.last_user(stream).content)
            self.assertEqual(blocks[0].type, "text")
            text = cast(TextContent, blocks[0]).text
            self.assertIn("先做这个", text)
            self.assertEqual(blocks[-1], ImageContent(data=PNG_ABC, mime_type="image/png"))

    def test_unknown_slash_with_images_stays_a_message(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(self.write_skill(),)))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(
            server, "/api/chat", {"text": "/missing", "images": [self.image()]}
        )
        self.assertEqual(status, 200)
        events.wait("agent_end")
        content = self.last_user(stream).content
        self.assertIsInstance(content, list)
        blocks = cast(list[TextContent | ImageContent], content)
        self.assertEqual(blocks[0], TextContent(text="/missing"))


class AttachmentsTest(ServerTest):
    """非图片附件落盘后在文本里给出路径; 图片仍走图片块."""

    def setUp(self) -> None:
        super().setUp()
        self.attachments = self.root / "attachments"
        self.enterContext(
            mock.patch("app.web.handlers.attachments_dir", return_value=self.attachments)
        )

    def file(self, data: bytes = b"hello", name: str = "notes.txt") -> dict[str, JsonValue]:
        return {
            "name": name,
            "mime_type": "text/plain",
            "data": base64.b64encode(data).decode("ascii"),
        }

    def last_user(self, stream: FauxStream) -> UserMessage:
        message = stream.requests[-1].messages[-1]
        self.assertIsInstance(message, UserMessage)
        return cast(UserMessage, message)

    def test_tui_attachments_reach_model_without_text(self) -> None:
        from app.client import Client, ClientError

        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream))
        client = Client(server.url)
        sid = client.snapshot().session_id
        with self.assertRaisesRegex(ClientError, "base64"):
            client.start(sid, "", images=[{"mime_type": "image/png", "data": "!"}])
        turn = client.start(
            sid, "", files=[self.file()], images=[{"mime_type": "image/png", "data": PNG_ABC}]
        )
        list(client.events(turn))
        blocks = cast(list[TextContent | ImageContent], self.last_user(stream).content)
        self.assertIn("notes.txt", cast(TextContent, blocks[0]).text)
        self.assertEqual(blocks[1], ImageContent(data=PNG_ABC, mime_type="image/png"))
        self.assertEqual(next(self.attachments.iterdir()).read_bytes(), b"hello")
        message = client.snapshot().messages[0]
        self.assertNotIn("images", message)
        self.assertIn("notes.txt", str(message["files"]))

    def test_file_is_stored_and_referenced_in_text(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server, "/api/chat", {"text": "读附件", "files": [self.file()]}
        )
        self.assertEqual(status, 200, payload)
        events.wait("agent_end")
        blocks = cast(list[TextContent | ImageContent], self.last_user(stream).content)
        self.assertEqual(blocks[0].type, "text")
        text = cast(TextContent, blocks[0]).text
        self.assertIn("读附件", text)
        self.assertIn("<attachments>", text)
        self.assertIn("notes.txt", text)
        stored = list(self.attachments.iterdir())
        self.assertEqual(len(stored), 1)
        self.assertTrue(stored[0].name.endswith("-notes.txt"))
        self.assertEqual(stored[0].read_bytes(), b"hello")
        self.assertIn(str(stored[0]), text)

    def test_text_then_images_then_file_reference(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        image = {"mime_type": "image/png", "data": PNG_ABC}
        status, _ = self.post_json(
            server, "/api/chat", {"text": "看图", "images": [image], "files": [self.file()]}
        )
        self.assertEqual(status, 200)
        events.wait("agent_end")
        blocks = cast(list[TextContent | ImageContent], self.last_user(stream).content)
        self.assertEqual(len(blocks), 2)
        text = cast(TextContent, blocks[0]).text
        self.assertIn("看图", text)
        self.assertIn("notes.txt", text)
        self.assertEqual(blocks[1], ImageContent(data=PNG_ABC, mime_type="image/png"))

    def test_file_without_text_is_allowed(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "", "files": [self.file()]})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        blocks = cast(list[TextContent | ImageContent], self.last_user(stream).content)
        self.assertIn("notes.txt", cast(TextContent, blocks[0]).text)

    def test_text_only_model_accepts_files(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        app = WebApp(self.runtime(stream), provider="moonshot", model="kimi-k2")
        self.addCleanup(app.close)
        server = self.start_app(app)
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server, "/api/chat", {"text": "读", "files": [self.file()]}
        )
        self.assertEqual(status, 200, payload)
        events.wait("agent_end")

    def test_path_like_name_stays_under_attachments_dir(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(
            server, "/api/chat", {"text": "读", "files": [self.file(name="../../evil.txt")]}
        )
        self.assertEqual(status, 200)
        events.wait("agent_end")
        stored = list(self.attachments.iterdir())
        self.assertEqual(len(stored), 1)
        self.assertTrue(stored[0].name.endswith("-evil.txt"))
        self.assertFalse((self.root / "evil.txt").exists())

    def test_slash_command_with_files_is_a_400(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        for command in ("/help", "/commands", "/settings", "/cmd", "/compact", "/reload"):
            status, payload = self.post_json(
                server, "/api/chat", {"text": command, "files": [self.file()]}
            )
            self.assertEqual(status, 400, command)
            self.assertIn("附件", cast(str, payload["error"]))
            self.assertFalse(self.attachments.exists())

    def test_busy_turn_does_not_store_rejected_files(self) -> None:
        gate = threading.Event()
        runtime, _ = self.slow_runtime(answer="好", gate=gate)
        server = self.start(runtime)
        self.addCleanup(gate.set)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "第一问"})[0], 200)
        payload = {"text": "第二问", "files": [self.file()]}
        self.assertEqual(self.post_json(server, "/api/chat", payload)[0], 409)
        self.assertEqual(self.post_json(server, "/api/steer", payload)[0], 400)
        self.assertEqual(self.get_json(server, "/api/overview")[1]["queued_messages"], [])
        self.assertFalse(self.attachments.exists())
        self.post_json(server, "/api/abort")
        gate.set()

    def test_skill_slash_with_files_is_allowed(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        server = self.start(self.runtime(stream, skills=(self.write_skill(),)))
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server, "/api/chat", {"text": "/skill:demo 请看", "files": [self.file()]}
        )
        self.assertEqual(status, 200, payload)
        events.wait("agent_end")
        blocks = cast(list[TextContent | ImageContent], self.last_user(stream).content)
        text = cast(TextContent, blocks[0]).text
        self.assertIn("先做这个", text)
        self.assertIn("notes.txt", text)
        self.assertNotIn("先做这个", self.last_user(stream).source_text or "")

    def test_file_validation_rejects_bad_payloads(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        bad: list[dict[str, JsonValue]] = [
            {"text": "问", "files": {}},
            {"text": "问", "files": [3]},
            {"text": "问", "files": [{**self.file(), "name": " "}]},
            {"text": "问", "files": [self.file(), self.file(name="bad\nname")]},
            {"text": "问", "files": [self.file(name="bad:stream")]},
            {"text": "问", "files": [self.file(data=b"")]},
            {"text": "问", "files": [{**self.file(), "data": "!!!!"}]},
        ]
        for payload in bad:
            status, _ = self.post_json(server, "/api/chat", payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(self.attachments.exists())
        too_many = [self.file() for _ in range(MAX_FILES + 1)]
        self.assertEqual(
            self.post_json(server, "/api/chat", {"text": "问", "files": too_many})[0], 400
        )
        with mock.patch("app.web.inputs.MAX_FILE_BYTES", 2):
            status, payload = self.post_json(
                server, "/api/chat", {"text": "问", "files": [self.file(data=b"abc")]}
            )
        self.assertEqual(status, 400)
        self.assertIn("上限", cast(str, payload["error"]))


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

    def test_steer_waits_in_follow_up_until_the_turn_finishes(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="本轮先答完", more=("排队收到了",), gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        status, payload = self.post_json(server, "/api/steer", {"text": "稍后"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(runtime.pending.steering)
        self.assertEqual(
            [item.content for item in runtime.pending.follow_up if isinstance(item, UserMessage)],
            ["稍后"],
        )
        self.assertEqual(
            payload["queued_messages"],
            [{"id": payload["id"], "text": "稍后", "mode": "follow_up"}],
        )
        gate.set()
        events.wait("agent_end")
        self.assertEqual(len(stream.requests), 3)
        after_tool = [
            message.content
            for message in stream.requests[1].messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        after_turn = [
            message.content
            for message in stream.requests[2].messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        self.assertEqual(after_tool, ["第一问"])
        self.assertEqual(after_turn, ["第一问", "稍后"])

    def test_follow_up_does_not_interrupt_a_multi_tool_turn(self) -> None:
        first = ToolCall(id="call-slow-1", name="slow", arguments={})
        second = ToolCall(id="call-slow-2", name="slow", arguments={})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(first,), stop_reason="toolUse"),
                FauxStep(tool_calls=(second,), stop_reason="toolUse"),
                FauxStep(text="两步都做完"),
                FauxStep(text="排队跟上"),
            ]
        )
        gate = threading.Event()
        runtime = self.runtime(stream, tools={"slow": SlowTool(gate=gate)})
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        self.assertEqual(self.post_json(server, "/api/steer", {"text": "别打断"})[0], 200)
        gate.set()
        events.wait("agent_end")
        self.assertEqual(len(stream.requests), 4)
        for index in (1, 2):
            users = [
                message.content
                for message in stream.requests[index].messages
                if isinstance(message, UserMessage) and isinstance(message.content, str)
            ]
            self.assertEqual(users, ["第一问"])
        queued = [
            message.content
            for message in stream.requests[3].messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        self.assertEqual(queued, ["第一问", "别打断"])

    def test_promote_moves_follow_up_into_steering(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="收到", gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        queued = self.post_json(server, "/api/steer", {"text": "插队这句"})[1]
        status, payload = self.post_json(
            server, "/api/queue", {"id": queued["id"], "action": "promote"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["queued_messages"],
            [{"id": queued["id"], "text": "插队这句", "mode": "steer"}],
        )
        self.assertFalse(runtime.pending.follow_up)
        self.assertEqual(
            [item.content for item in runtime.pending.steering if isinstance(item, UserMessage)],
            ["插队这句"],
        )
        gate.set()
        events.wait("agent_end")
        self.assertEqual(len(stream.requests), 2)
        users = [
            message.content
            for message in stream.requests[1].messages
            if isinstance(message, UserMessage) and isinstance(message.content, str)
        ]
        self.assertEqual(users, ["第一问", "插队这句"])

    def test_queue_changes_apply_to_the_actual_request_and_history(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="收到", more=("跟上",), gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        first, second, last = [
            self.post_json(server, "/api/steer", {"text": text})[1]["id"]
            for text in ["甲", "甲", "丙"]
        ]
        self.assertNotEqual(first, second)
        for ident, action in [(second, "edit"), (second, "promote"), (last, "remove")]:
            status, _ = self.post_json(
                server, "/api/queue", {"id": ident, "action": action, "text": "乙"}
            )
            self.assertEqual(status, 200)
        self.assertEqual(
            self.get_json(server, "/api/overview")[1]["queued_messages"],
            [
                {"id": second, "text": "乙", "mode": "steer"},
                {"id": first, "text": "甲", "mode": "follow_up"},
            ],
        )
        gate.set()
        events.wait("agent_end")
        self.assertEqual(
            [m.content for m in stream.requests[1].messages if isinstance(m, UserMessage)],
            ["第一问", "乙"],
        )
        for messages in (stream.requests[-1].messages, runtime.messages):
            self.assertEqual(
                [m.content for m in messages if isinstance(m, UserMessage)], ["第一问", "乙", "甲"]
            )
        status, _ = self.post_json(server, "/api/queue", {"id": second, "action": "remove"})
        self.assertEqual(status, 409)

    def test_edit_and_remove_work_on_follow_up_and_steering(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="收到", more=("跟上",), gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        follow = self.post_json(server, "/api/steer", {"text": "排队甲"})[1]["id"]
        steer = self.post_json(server, "/api/steer", {"text": "排队乙"})[1]["id"]
        extra = self.post_json(server, "/api/steer", {"text": "排队丙"})[1]["id"]
        self.assertEqual(
            self.post_json(server, "/api/queue", {"id": steer, "action": "promote"})[0], 200
        )
        self.assertEqual(
            self.post_json(
                server, "/api/queue", {"id": follow, "action": "edit", "text": "改过的甲"}
            )[0],
            200,
        )
        self.assertEqual(
            self.post_json(
                server, "/api/queue", {"id": steer, "action": "edit", "text": "改过的乙"}
            )[0],
            200,
        )
        self.assertEqual(
            self.post_json(server, "/api/queue", {"id": extra, "action": "remove"})[0], 200
        )
        self.assertEqual(
            self.get_json(server, "/api/overview")[1]["queued_messages"],
            [
                {"id": steer, "text": "改过的乙", "mode": "steer"},
                {"id": follow, "text": "改过的甲", "mode": "follow_up"},
            ],
        )
        gate.set()
        events.wait("agent_end")
        self.assertEqual(
            [m.content for m in stream.requests[1].messages if isinstance(m, UserMessage)],
            ["第一问", "改过的乙"],
        )
        self.assertEqual(
            [m.content for m in stream.requests[-1].messages if isinstance(m, UserMessage)],
            ["第一问", "改过的乙", "改过的甲"],
        )

    def test_abort_starts_a_new_run_with_promoted_and_ordinary_messages(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="看到了", gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.addCleanup(gate.set)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        follow = self.post_json(server, "/api/steer", {"text": "再总结"})[1]["id"]
        image = {"mime_type": "image/png", "data": PNG_ABC}
        status, queued = self.post_json(server, "/api/steer", {"text": "看图", "images": [image]})
        self.assertEqual(status, 200, queued)
        promoted = queued["id"]
        status, _ = self.post_json(server, "/api/queue", {"id": promoted, "action": "promote"})
        self.assertEqual(status, 200)
        self.assertEqual(self.post_json(server, "/api/abort")[0], 200)
        gate.set()
        end = events.wait("agent_end")
        self.assertNotIn("queue_returned", events.names())

        resumed = EventStream(server, headers={"Last-Event-ID": str(end["id"])})
        self.addCleanup(resumed.close)
        resumed.wait("agent_end")
        self.assertNotIn("queue_returned", resumed.names())
        self.assertEqual(text_deltas(resumed.snapshot()), "看到了")
        self.assertEqual(len(stream.requests), 2)
        blocks = [TextContent(text="看图"), ImageContent(data=PNG_ABC, mime_type="image/png")]
        for messages in (stream.requests[1].messages, runtime.messages):
            self.assertEqual(
                [m.content for m in messages if isinstance(m, UserMessage)],
                ["第一问", blocks, "再总结"],
            )
        self.assertEqual(
            [
                cast(dict[str, JsonValue], event_data(e)["message"])["queue_id"]
                for e in resumed.snapshot()
                if e["event"] == "message_end" and event_data(e)["role"] == "user"
            ],
            [promoted, follow],
        )
        self.assertEqual(self.get_json(server, "/api/overview")[1]["queued_messages"], [])

    def test_inline_skill_in_queued_message(self) -> None:
        stream = self.slow_stream("收到", more=("技能跟上",))
        gate = threading.Event()
        runtime = self.runtime(
            stream, skills=(self.write_skill(),), tools={"slow": SlowTool(gate=gate)}
        )
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        text = "排队 /skill:demo 接着看"
        self.assertEqual(self.post_json(server, "/api/steer", {"text": text})[0], 200)
        gate.set()
        events.wait("agent_end")
        self.assertNotIn(
            "# 步骤\n先做这个.\n\n" + text,
            [m.content for m in stream.requests[1].messages if isinstance(m, UserMessage)],
        )
        self.assertIn(
            "# 步骤\n先做这个.\n\n" + text,
            [m.content for m in stream.requests[2].messages if isinstance(m, UserMessage)],
        )

    def test_abort_stops_the_running_turn(self) -> None:
        gate = threading.Event()
        runtime, stream = self.slow_runtime(answer="不该出现", gate=gate)
        server = self.start(runtime)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.post_json(server, "/api/chat", {"text": "第一问"})
        events.wait("tool_start")
        status, payload = self.post_json(server, "/api/abort")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        gate.set()
        events.wait("agent_end")
        self.assertEqual(text_deltas(events.snapshot()), "")
        self.assertEqual(len(stream.requests), 1)
        error = events.wait("run_error")
        self.assertIn("已中止", cast(str, event_data(error)["message"]))
        self.assertTrue(event_data(error)["cancelled"])
        self.assertNotIn("run_issue", [e["event"] for e in events.snapshot()])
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

    def test_settings_are_applied_while_running(self) -> None:
        gate = threading.Event()
        runtime, _ = self.slow_runtime(answer="不该出现", gate=gate)
        server = self.start(runtime, stream_factory=self.factory)
        self.post_json(server, "/api/chat", {"text": "问"})
        status, payload = self.post_json(server, "/api/settings", {"thinking": "high"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["thinking"], "high")
        self.post_json(server, "/api/abort")
        gate.set()

    def test_switch_during_tool_routes_next_request(self) -> None:
        gate = threading.Event()
        runtime, old = self.slow_runtime(gate=gate)
        new = FauxStream([FauxStep(text="来自新流")])
        server = self.start(runtime, stream_factory=lambda p, m: new)
        events = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(events.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "问"})[0], 200)
        events.wait("tool_start")
        target = {"provider": "other", "model": "next", "thinking": "high"}
        self.assertEqual(self.post_json(server, "/api/settings", target)[0], 200)
        events.wait("settings_changed")
        gate.set()
        events.wait("agent_end")
        self.assertEqual(len(old.requests), 1)
        self.assertEqual(len(new.requests), 1)
        self.assertEqual(new.requests[0].thinking_level, "high")
        self.assertTrue(any(isinstance(m, ToolResultMessage) for m in new.requests[0].messages))
        routes = [
            (m.provider, m.model) for m in runtime.messages if isinstance(m, AssistantMessage)
        ]
        self.assertEqual(routes, [("faux", "faux-1"), ("other", "next")])

    def test_brief_requires_general_agent(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        payload = self.post_json(server, "/api/settings", {})[1]
        self.assertIs(payload["brief"], False)
        self.assertIs(payload["brief_available"], False)
        status, error = self.post_json(server, "/api/settings", {"brief": True})
        self.assertEqual(status, 400)
        self.assertIn("不支持人话模式", cast(str, error["error"]))
        self.assertIs(payload["align"], False)
        self.assertIs(payload["align_available"], False)
        status, error = self.post_json(server, "/api/settings", {"align": True})
        self.assertEqual(status, 400)
        self.assertIn("不支持智能对齐", cast(str, error["error"]))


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
        self.assertIsNone(model["extra_body"])

    def test_catalog_includes_provider_metadata_without_leaking_key(self) -> None:
        self.write_models(
            {
                "mycompat": {
                    "baseUrl": "https://api.example.com/v1",
                    "api": "openai-completions",
                    "apiKey": "sk-secret-value",
                    "models": [{"id": "m1"}],
                }
            }
        )
        server = self.start(self.runtime(FauxStream([])))

        status, _, raw = self.request(server, "GET", "/api/models")

        self.assertEqual(status, 200)
        self.assertNotIn(b"sk-secret-value", raw)
        data = json.loads(raw)
        providers = {item["id"]: item for item in data["providers"]}
        self.assertEqual(providers["tai-test"]["base_url"], "https://tai.it.taikang.com/v1")
        self.assertEqual(providers["tai-test"]["api_key_env"], "TAI_TEST_API_KEY")
        self.assertIs(providers["tai-test"]["has_api_key"], True)
        self.assertIs(providers["tai-test"]["builtin"], True)
        self.assertEqual(providers["ollama"]["base_url"], "http://127.0.0.1:11434/v1")
        self.assertIsNone(providers["ollama"]["api_key_env"])
        self.assertIs(providers["ollama"]["has_api_key"], False)
        self.assertIs(providers["ollama"]["builtin"], True)
        self.assertEqual(providers["mycompat"]["base_url"], "https://api.example.com/v1")
        self.assertIsNone(providers["mycompat"]["api_key_env"])
        self.assertIs(providers["mycompat"]["has_api_key"], True)
        self.assertIs(providers["mycompat"]["builtin"], False)

    def test_create_provider_writes_provider_entry_and_models(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        payload: dict[str, object] = {
            "providers": [
                {
                    "id": "mynew",
                    "base_url": "https://new.example/v1",
                    "api_key": "sk-new-secret",
                    "models": [
                        {
                            "id": "new-model",
                            "name": "新模型",
                            "context_window": 32_000,
                            "max_output": 4_096,
                            "input": ["text", "image"],
                            "reasoning": True,
                        }
                    ],
                }
            ]
        }

        status, raw = self.post(server, "/api/models", payload)

        self.assertEqual(status, 200)
        self.assertNotIn(b"sk-new-secret", raw)
        data = json.loads(raw)
        created = next(item for item in data["providers"] if item["id"] == "mynew")
        self.assertEqual(created["base_url"], "https://new.example/v1")
        self.assertIsNone(created["api_key_env"])
        self.assertIs(created["has_api_key"], True)
        self.assertIs(created["builtin"], False)
        model = next(item for item in created["models"] if item["id"] == "new-model")
        self.assertEqual(model["name"], "新模型")
        self.assertEqual(model["context_window"], 32_000)
        self.assertEqual(model["max_output"], 4_096)
        self.assertEqual(model["input"], ["text", "image"])
        self.assertIs(model["reasoning"], True)

        document = self.user_document()
        providers_doc = cast("dict[str, object]", document["providers"])
        mynew_doc = cast("dict[str, object]", providers_doc["mynew"])
        self.assertEqual(mynew_doc["baseUrl"], "https://new.example/v1")
        self.assertEqual(mynew_doc["api"], "openai-completions")
        self.assertEqual(mynew_doc["apiKey"], "sk-new-secret")
        entries = cast("list[dict[str, object]]", mynew_doc["models"])
        self.assertEqual([entry["id"] for entry in entries], ["new-model"])
        self.assertEqual(entries[0]["contextWindow"], 32_000)
        self.assertEqual(entries[0]["maxTokens"], 4_096)
        self.assertEqual(entries[0]["input"], ["text", "image"])
        self.assertIsNotNone(entries[0]["thinkingLevelMap"])

        config = find_provider("mynew")
        self.assertEqual(config.base_url, "https://new.example/v1")
        self.assertEqual(config.api_key, "sk-new-secret")
        self.assertEqual([item.id for item in config.models], ["new-model"])

    def test_anthropic_protocol_round_trip_and_edit(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        entry: dict[str, object] = {
            "id": "custom",
            "api": "anthropic-messages",
            "base_url": "https://api.anthropic.com",
            "api_key": "private-key",
            "models": [
                {
                    "id": "claude",
                    "input": ["text"],
                    "context_window": 200_000,
                    "max_output": 8192,
                    "reasoning": False,
                }
            ],
        }
        status, raw = self.post(server, "/api/models", {"providers": [entry]})
        self.assertEqual(status, 200)
        self.assertNotIn(b"private-key", raw)
        row = self.provider_from(self.catalog_providers(server), "custom")
        self.assertEqual(row.pop("api"), "anthropic-messages")
        for api, expected, code in [
            (None, "anthropic", 200),
            ("typo", "anthropic", 400),
            ("openai-completions", "openai", 200),
            ("anthropic", "anthropic", 200),
        ]:
            if api:
                row["api"] = api
            status, _ = self.post(server, "/api/models", {"providers": [row]})
            self.assertEqual(status, code)
            config = find_provider("custom")
            self.assertEqual(config.protocol, expected)
            self.assertEqual(config.api_key, "private-key")
        self.assertIn('"anthropic-messages"', self.models_file.read_text(encoding="utf-8"))

    def test_create_provider_without_api_key_omits_field(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        payload: dict[str, object] = {
            "providers": [
                {
                    "id": "local",
                    "base_url": "http://127.0.0.1:9000/v1",
                    "models": [
                        {
                            "id": "local-model",
                            "name": None,
                            "context_window": 128_000,
                            "max_output": 16_384,
                            "input": ["text"],
                            "reasoning": False,
                        }
                    ],
                }
            ]
        }

        status, data = self.post_json(server, "/api/models", payload)

        self.assertEqual(status, 200)
        created = next(
            item
            for item in cast("list[dict[str, object]]", data["providers"])
            if item["id"] == "local"
        )
        self.assertIsNone(created["api_key_env"])
        self.assertIs(created["has_api_key"], False)
        self.assertIs(created["builtin"], False)
        providers_doc = cast("dict[str, object]", self.user_document()["providers"])
        local_doc = cast("dict[str, object]", providers_doc["local"])
        self.assertNotIn("apiKey", local_doc)
        self.assertEqual(local_doc["api"], "openai-completions")

    def test_create_provider_rejects_missing_base_url_or_models(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        before = self.models_file.read_text(encoding="utf-8")
        good_model: dict[str, object] = {
            "id": "m1",
            "name": None,
            "context_window": 128_000,
            "max_output": 16_384,
            "input": ["text"],
            "reasoning": False,
        }
        cases: list[dict[str, object]] = [
            {"providers": [{"id": "nobase", "models": [good_model]}]},
            {"providers": [{"id": "emptybase", "base_url": " ", "models": [good_model]}]},
            {"providers": [{"id": "nomodels", "base_url": "https://x.example/v1", "models": []}]},
            {
                "providers": [
                    {
                        "id": "badkey",
                        "base_url": "https://x.example/v1",
                        "api_key": "!cmd",
                        "models": [good_model],
                    }
                ]
            },
            {
                "providers": [
                    {
                        "id": "emptykey",
                        "base_url": "https://x.example/v1",
                        "api_key": " ",
                        "models": [good_model],
                    }
                ]
            },
            {
                "providers": [
                    {
                        "id": "badkeytype",
                        "base_url": "https://x.example/v1",
                        "api_key": 3,
                        "models": [good_model],
                    }
                ]
            },
        ]
        for payload in cases:
            status, response = self.post_json(server, "/api/models", payload)
            self.assertEqual(status, 400, payload)
            self.assertIn("error", response)
        self.assertEqual(self.models_file.read_text(encoding="utf-8"), before)

    def test_update_existing_provider_base_url_and_api_key(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        tai = self.provider_from(providers, "tai-test")
        models = self.models_from(tai)

        status, data = self.post_json(
            server,
            "/api/models",
            {
                "providers": [
                    {
                        "id": "tai-test",
                        "base_url": "https://proxy.example/v1",
                        "api_key": "$NEW_KEY",
                        "models": models,
                    }
                ]
            },
        )

        self.assertEqual(status, 200)
        providers_doc = cast("dict[str, object]", self.user_document()["providers"])
        tai_doc = cast("dict[str, object]", providers_doc["tai-test"])
        self.assertEqual(tai_doc["baseUrl"], "https://proxy.example/v1")
        self.assertEqual(tai_doc["apiKey"], "$NEW_KEY")
        rows = cast("list[dict[str, object]]", data["providers"])
        updated = self.provider_from(rows, "tai-test")
        self.assertEqual(updated["base_url"], "https://proxy.example/v1")
        self.assertEqual(updated["api_key_env"], "NEW_KEY")
        self.assertIs(updated["has_api_key"], True)
        self.assertIs(updated["builtin"], True)

    def test_unchanged_provider_metadata_is_not_written(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        deepseek = self.provider_from(providers, "deepseek")
        models = self.models_from(deepseek)

        status, _ = self.post_json(
            server,
            "/api/models",
            {
                "providers": [
                    {
                        "id": "deepseek",
                        "base_url": deepseek["base_url"],
                        "models": models,
                    }
                ]
            },
        )

        self.assertEqual(status, 200)
        providers_doc = cast("dict[str, object]", self.user_document()["providers"])
        deepseek_doc = cast("dict[str, object]", providers_doc["deepseek"])
        self.assertNotIn("baseUrl", deepseek_doc)
        self.assertNotIn("apiKey", deepseek_doc)

    def test_existing_provider_api_key_null_clears_inherited_key(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        deepseek = self.provider_from(providers, "deepseek")
        models = self.models_from(deepseek)

        status, data = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "deepseek", "api_key": None, "models": models}]},
        )

        self.assertEqual(status, 200)
        providers_doc = cast("dict[str, object]", self.user_document()["providers"])
        deepseek_doc = cast("dict[str, object]", providers_doc["deepseek"])
        self.assertIn("apiKey", deepseek_doc)
        self.assertIsNone(deepseek_doc["apiKey"])
        updated = self.provider_from(cast("list[dict[str, object]]", data["providers"]), "deepseek")
        self.assertIsNone(updated["api_key_env"])
        self.assertIs(updated["has_api_key"], False)
        self.assertIsNone(find_provider("deepseek").key_env)

    def test_catalog_providers_can_be_posted_back_unchanged(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)

        status, data = self.post_json(server, "/api/models", {"providers": providers})

        self.assertEqual(status, 200)
        self.assertEqual(data["providers"], providers)

    def test_remove_custom_provider(self) -> None:
        self.write_models(
            {
                "mycompat": {
                    "baseUrl": "https://api.example.com/v1",
                    "api": "openai-completions",
                    "models": [{"id": "a"}],
                }
            }
        )
        server = self.start(self.runtime(FauxStream([])))

        status, data = self.post_json(
            server,
            "/api/models",
            {"providers": [], "removed_providers": ["mycompat"]},
        )

        self.assertEqual(status, 200)
        rows = cast("list[dict[str, object]]", data["providers"])
        ids = [item["id"] for item in rows]
        self.assertNotIn("mycompat", ids)
        self.assertIn("tai-test", ids)
        providers_doc = cast("dict[str, object]", self.user_document()["providers"])
        self.assertNotIn("mycompat", providers_doc)
        with self.assertRaises(ProviderError):
            find_provider("mycompat")

    def test_remove_builtin_provider_writes_disabled_marker_and_allows_readd(self) -> None:
        server = self.start(self.runtime(FauxStream([])))

        status, data = self.post_json(
            server,
            "/api/models",
            {"providers": [], "removed_providers": ["tai-test"]},
        )

        self.assertEqual(status, 200)
        rows = cast("list[dict[str, object]]", data["providers"])
        ids = [item["id"] for item in rows]
        self.assertNotIn("tai-test", ids)
        self.assertIn("deepseek", ids)
        providers_doc = cast("dict[str, object]", self.user_document()["providers"])
        self.assertEqual(providers_doc["tai-test"], {"disabled": True})
        with self.assertRaises(ProviderError):
            find_provider("tai-test")

        re_added = {
            "id": "tai-test",
            "base_url": "https://new.example/v1",
            "models": [
                {
                    "id": "fresh-model",
                    "name": None,
                    "context_window": 128_000,
                    "max_output": 16_384,
                    "input": ["text"],
                    "reasoning": False,
                }
            ],
        }
        status, data = self.post_json(server, "/api/models", {"providers": [re_added]})

        self.assertEqual(status, 200)
        row = self.provider_from(cast("list[dict[str, object]]", data["providers"]), "tai-test")
        self.assertEqual(row["base_url"], "https://new.example/v1")
        self.assertEqual(
            [model["id"] for model in self.models_from(row)],
            ["fresh-model"],
        )
        tai_doc = cast(
            "dict[str, object]",
            cast("dict[str, object]", self.user_document()["providers"])["tai-test"],
        )
        self.assertIs(tai_doc["disabled"], False)

    def test_remove_provider_rejects_unknown_and_conflicts(self) -> None:
        self.write_models(
            {
                "mycompat": {
                    "baseUrl": "https://api.example.com/v1",
                    "api": "openai-completions",
                    "models": [{"id": "a"}],
                }
            }
        )
        server = self.start(self.runtime(FauxStream([])))
        before = self.models_file.read_text(encoding="utf-8")
        providers = self.catalog_providers(server)
        tai_models = self.models_from(self.provider_from(providers, "tai-test"))
        cases: list[dict[str, object]] = [
            {"providers": [], "removed_providers": ["nope"]},
            {
                "providers": [{"id": "tai-test", "models": tai_models}],
                "removed_providers": ["tai-test"],
            },
            {"providers": [], "removed_providers": "nope"},
            {"providers": [], "removed_providers": [""]},
            {"providers": [], "removed_providers": ["mycompat", "mycompat"]},
        ]
        for payload in cases:
            status, response = self.post_json(server, "/api/models", payload)
            self.assertEqual(status, 400, payload)
            self.assertIn("error", response)
        self.assertEqual(self.models_file.read_text(encoding="utf-8"), before)

    def test_empty_catalog_opens_web_settings_and_allows_saving_unconfigured(self) -> None:
        builtin = self.root / "builtin.json"
        builtin.write_text('{"providers": {}}', encoding="utf-8")
        with mock.patch("ai.providers.config.BUILTIN_MODELS_FILE", builtin):
            options = ServeOptions(
                provider="",
                model="",
                cwd=str(self.root),
                session_path=str(self.root / "session.jsonl"),
            )
            app = build_app(options, err=io.StringIO())
            self.addCleanup(app.close)
            server = self.start_app(app)

            status, data = self.get_json(server, "/api/models")
            self.assertEqual(status, 200)
            self.assertEqual(data["providers"], [])
            self.assertEqual(data["current"], {"provider": "", "model": ""})

            status, data = self.post_json(server, "/api/settings", {"provider": "", "model": ""})
            self.assertEqual(status, 200)
            self.assertEqual((data["provider"], data["model"]), ("", ""))

            status, payload = self.post_json(server, "/api/chat", {"text": "你好"})
            self.assertEqual(status, 400)
            self.assertIn("尚未配置模型", cast(str, payload["error"]))

    def test_remove_current_provider_is_rejected(self) -> None:
        self.write_models(
            {
                "mycompat": {
                    "baseUrl": "https://api.example.com/v1",
                    "api": "openai-completions",
                    "models": [{"id": "a"}],
                }
            }
        )
        runtime = Runtime(
            stream=FauxStream([]),
            provider="mycompat",
            model="a",
            cwd=str(self.root),
        )
        app = WebApp(runtime, provider="mycompat", model="a", cwd=str(self.root))
        self.addCleanup(app.close)
        server = self.start_app(app)
        before = self.models_file.read_text(encoding="utf-8")

        status, payload = self.post_json(
            server,
            "/api/models",
            {"providers": [], "removed_providers": ["mycompat"]},
        )

        self.assertEqual(status, 400)
        self.assertIn("当前正在使用", cast(str, payload["error"]))
        self.assertEqual(self.models_file.read_text(encoding="utf-8"), before)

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
            {"providers": [{"id": "tai-test", "models": [{**model, "extra_body": []}]}]},
            {"providers": [{"id": "tai-test", "models": [{**model, "extra_body": "x"}]}]},
            *[
                {"providers": [{"id": "tai-test", "models": [{**model, "reasoning_field": field}]}]}
                for field in ("role", "content", "tool_calls", " ", True)
            ],
            {"providers": "nope"},
        ]
        for payload in cases:
            status, _ = self.post_json(server, "/api/models", payload)
            self.assertEqual(status, 400, payload)
        self.assertEqual(self.models_file.read_text(encoding="utf-8"), before)

    def test_reasoning_replay_field_edits_preserve_other_compat_and_effort(self) -> None:
        model_id = "deepseek-v4.1-flash-1017"
        self.write_models(
            {"tai-test": {"models": [{"id": model_id, "compat": {"streamUsage": False}}]}}
        )
        server = self.start(self.runtime(FauxStream([])))
        tai = self.provider_from(self.catalog_providers(server), "tai-test")
        models = self.models_from(tai)
        target = next(model for model in models if model["id"] == model_id)
        self.assertEqual(target["reasoning_field"], "reasoning_content")
        self.assertTrue(all(m["reasoning_field"] is None for m in models if m != target))
        payload = {"providers": [tai]}
        for field in ("reasoning", None, "reasoning_content"):
            target["reasoning_field"] = field
            status, _ = self.post_json(server, "/api/models", payload)
            self.assertEqual(status, 200)
            saved = find_model(find_provider("tai-test"), model_id)
            self.assertEqual(saved.compat.reasoning_field, field)
            self.assertFalse(saved.compat.stream_usage)
            self.assertIsNotNone(saved.reasoning_efforts)

        del target["reasoning_field"]
        self.assertEqual(self.post_json(server, "/api/models", payload)[0], 200)
        self.assertEqual(
            find_model(find_provider("tai-test"), model_id).compat.reasoning_field,
            "reasoning_content",
        )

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

    def test_extra_body_round_trip_and_omitted_save_preserves_it(self) -> None:
        extra = {
            "enable_thinking": True,
            "seed": 4,
            "chat_template_kwargs": {"foo": "bar"},
            "tags": ["a", None],
        }
        self.write_models(
            {
                "mycompat": {
                    "baseUrl": "https://api.example.com/v1",
                    "api": "openai-completions",
                    "models": [{"id": "m1", "extraBody": extra}],
                }
            }
        )
        server = self.start(self.runtime(FauxStream([])))
        providers = self.catalog_providers(server)
        custom = self.provider_from(providers, "mycompat")
        models = self.models_from(custom)
        target = models[0]
        self.assertEqual(target["id"], "m1")
        self.assertEqual(target["extra_body"], extra)

        target["name"] = "示例模型"
        status, saved = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "mycompat", "models": models}]},
        )
        self.assertEqual(status, 200)
        saved_custom = next(
            item
            for item in cast("list[dict[str, object]]", saved["providers"])
            if item["id"] == "mycompat"
        )
        saved_model = next(
            item
            for item in cast("list[dict[str, object]]", saved_custom["models"])
            if item["id"] == "m1"
        )
        self.assertEqual(saved_model["extra_body"], extra)
        self.assertEqual(find_model(find_provider("mycompat"), "m1").extra_body, extra)

        omitted = dict(saved_model)
        del omitted["extra_body"]
        omitted["max_output"] = 2048
        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "mycompat", "models": [omitted]}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(find_model(find_provider("mycompat"), "m1").extra_body, extra)

        omitted["extra_body"] = {"seed": 9}
        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "mycompat", "models": [omitted]}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(find_model(find_provider("mycompat"), "m1").extra_body, {"seed": 9})

        omitted["extra_body"] = None
        status, _ = self.post_json(
            server,
            "/api/models",
            {"providers": [{"id": "mycompat", "models": [omitted]}]},
        )
        self.assertEqual(status, 200)
        self.assertIsNone(find_model(find_provider("mycompat"), "m1").extra_body)

    def test_save_refreshes_current_stream(self) -> None:
        calls: list[tuple[str, str]] = []

        def factory(provider: str, model: str) -> StreamFn:
            calls.append((provider, model))
            return FauxStream([])

        runtime = GeneralAgent(
            profile=build_profile(),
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
        self.assertEqual(runtime.context_window, 500_000)

    def test_validate_models_while_running(self) -> None:
        gate = threading.Event()
        runtime, _ = self.slow_runtime(answer="不该出现", gate=gate)
        server = self.start(runtime)
        self.post_json(server, "/api/chat", {"text": "问"})

        status, payload = self.post_json(server, "/api/models", {"providers": []})

        self.assertEqual(status, 200, payload)
        self.assertIn("providers", payload)
        self.post_json(server, "/api/abort")
        gate.set()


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

    def test_idle_heartbeat_does_not_consume_ids_and_chat_still_streams(self) -> None:
        server = self.start(self.runtime(FauxStream([FauxStep(text="静置后的回答")])))
        with mock.patch("app.web.sse.HEARTBEAT_SECONDS", 0.1, create=True):
            events = EventStream(server)
            self.addCleanup(events.close)
            self.assertEqual(events.wait("heartbeat", timeout=2)["id"], 0)
            self.post_json(server, "/api/chat", {"text": "继续"})
            events.wait("agent_end")
            self.assertEqual(text_deltas(events.snapshot()), "静置后的回答")
            self.assertEqual(events.wait("user_entry")["id"], 1)
            self.assertEqual(events.wait("agent_start")["id"], 2)

    def test_restart_resets_stale_browser_cursor(self) -> None:
        server = self.start(self.runtime(FauxStream([FauxStep(text="新回答")])))
        events = EventStream(server, headers={"Last-Event-ID": "999"})
        self.addCleanup(events.close)
        events.wait("stream_reset", timeout=2)
        self.post_json(server, "/api/chat", {"text": "继续"})
        events.wait("agent_end")
        self.assertEqual(text_deltas(events.snapshot()), "新回答")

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
        self.sessions_dir = workspace_sessions_dir(self.root / ".tao" / "sessions", self.root)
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


class FileViewerTest(SessionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.preferences = self.root / "settings.json"
        self.enterContext(mock.patch("app.settings.settings_file", return_value=self.preferences))
        self.server = self.start_with_sessions()
        self.session = self.get_json(self.server, "/api/history")[1]["file_session"]

    def test_file_settings_and_explicit_preview(self) -> None:
        url = "/api/files/settings"
        config: dict[str, JsonValue] = {
            "default": "preview",
            "fallback": "ask",
            "rules": {".txt": "system"},
        }
        self.preferences.write_text('{"other": 42}', encoding="utf-8")
        self.assertEqual(self.post_json(self.server, url, {"settings": config}), (200, config))
        self.assertEqual(json.loads(self.preferences.read_text(encoding="utf-8"))["other"], 42)
        self.assertEqual(self.post_json(self.start_with_sessions(), url, {}), (200, config))
        target = self.root / "input.txt"
        target.write_bytes(b"content")
        ref = {"path": target.name, "session_id": self.session, "line": 900}
        preview = "/api/files/preview"
        with mock.patch("app.web.handlers.open_with_system") as opener:
            self.assertEqual(self.post_json(self.server, preview, ref)[1]["kind"], "external")
            page = self.post_json(self.server, preview, {**ref, "builtin": True})[1]
            self.assertEqual((page["line"], page["data"]), (1, "content"))
            opener.assert_not_called()
            self.assertEqual(
                self.post(self.server, "/api/files/open", {**ref, "mode": "preferred"})[0], 200
            )
            opener.assert_called_once_with(target.resolve())

    def test_settings_require_local_origin_and_native_selection(self) -> None:
        for url in ("/api/files/pick", "/api/files/settings"):
            for headers in [{"Host": "remote"}, {"Origin": "https://remote.invalid"}]:
                self.assertEqual(self.request(self.server, "POST", url, b"{}", headers)[0], 403)
        path = str(self.root / ("Code.exe" if os.name == "nt" else "code"))
        config: dict[str, JsonValue] = {"default": path, "fallback": "ask", "rules": {}}
        url = "/api/files/settings"
        self.assertEqual(self.post(self.server, url, {"settings": config})[0], 400)
        with mock.patch("app.files.opener.pick_application", return_value=path):
            self.assertEqual(
                self.post_json(self.server, "/api/files/pick", {}), (200, {"path": path})
            )
        self.assertEqual(self.post_json(self.server, url, {"settings": config}), (200, config))

    def test_one_off_picker_does_not_save_or_fall_through_on_cancel(self) -> None:
        (self.root / "demo.txt").write_bytes(b"hi")
        payload = {"path": "demo.txt", "session_id": self.session, "mode": "choose"}
        url = "/api/files/open"
        with (
            mock.patch("app.files.opener.pick_application", return_value=None) as pick,
            mock.patch("app.web.handlers.open_with_system") as launch,
        ):
            self.assertEqual(self.post_json(self.server, url, payload), (200, {"cancelled": True}))
            path = str(self.root / ("Missing.exe" if os.name == "nt" else "missing"))
            pick.return_value = path
            self.assertEqual(self.post(self.server, url, payload)[0], 400)
            config = {"settings": {"default": path}}
            self.assertEqual(self.post(self.server, "/api/files/settings", config)[0], 400)
            launch.assert_not_called()

    def test_auto_fallback_never_executes_scripts_or_claims_folder_success(self) -> None:
        url = "/api/files/settings"
        config = {"settings": {"fallback": "system"}}
        self.assertEqual(self.post(self.server, url, config)[0], 200)
        (self.root / "app.py").write_bytes(b"hi")
        (self.root / "unknown.dat").write_bytes(b"\0\xff")
        ref = {"path": "unknown.dat", "session_id": self.session}
        page = self.post_json(self.server, "/api/files/preview", ref)[1]
        self.assertIs(page["auto_fallback"], True)
        url = "/api/files/open"
        with mock.patch("app.web.handlers.open_with_system", side_effect=OSError) as launch:
            for mode in ("system", "fallback", "external"):
                payload = {**ref, "path": "app.py", "mode": mode}
                self.assertEqual(self.post(self.server, url, payload)[0], 400)
            launch.assert_not_called()
            self.assertEqual(self.post(self.server, url, {**ref, "mode": "fallback"})[0], 400)
            launch.assert_called_once_with((self.root / "unknown.dat").resolve())

    def test_recent_tool_path_ranks_first_live_and_after_session_reload(self) -> None:
        for folder in ("a", "z"):
            (self.root / folder).mkdir()
            (self.root / folder / "file.txt").write_bytes(folder.encode())
        call = ToolCall(id="r", name="read", arguments={"path": "z/file.txt"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="ok")]
        )
        server = self.start_with_sessions(stream=stream)
        events = EventStream(server)
        self.addCleanup(events.close)
        session = self.get_json(server, "/api/history")[1]["file_session"]
        self.assertEqual(self.post(server, "/api/chat", {"text": "read"})[0], 200)
        events.wait("agent_end")
        for reload in (False, True):
            if reload:
                server = self.start_with_sessions()
                session = self.get_json(server, "/api/history")[1]["file_session"]
            ref = {"path": "file.txt", "session_id": session}
            status, result = self.post_json(server, "/api/files/preview", ref)
            self.assertEqual(status, 200, result)
            self.assertEqual(result["choices"], [{"path": "z/file.txt"}, {"path": "a/file.txt"}])

    def test_resolved_refs_and_choices_are_scoped_to_session(self) -> None:
        url = "/api/files/preview"
        ref = {"session_id": self.session, "path": "guide.md"}
        for name in ("a", "b"):
            (self.root / name).mkdir()
            (self.root / name / "guide.md").write_bytes(name.encode())
            status, page = self.post_json(self.server, url, ref)
            self.assertEqual(status, 200, page)
            if name == "a":
                self.assertEqual(page["ref"], {"path": "a/guide.md"})
        self.assertEqual(page["kind"], "choices")
        self.assertCountEqual(
            cast(list[JsonValue], page["choices"]), [{"path": "a/guide.md"}, {"path": "b/guide.md"}]
        )
        self.assertEqual(self.post(self.server, url, {**ref, "path": "../guide.md"})[0], 400)
        self.assertEqual(self.post(self.server, url, {**ref, "session_id": "old"})[0], 409)


class FilePreviewTest(SessionTestCase):
    def test_attachment_only_round_trip_and_resend(self) -> None:
        folder = self.root / ".tao" / "attachments"
        self.enterContext(mock.patch("app.web.handlers.attachments_dir", return_value=folder))
        server = self.start_with_sessions(stream=FauxStream([FauxStep(text="收到")]))
        events = EventStream(server)
        self.addCleanup(events.close)
        upload = {"name": "文件 1.txt", "data": "aGVsbG8="}
        status, reply = self.post_json(server, "/api/chat", {"text": "", "files": [upload]})
        self.assertEqual(status, 200, reply)
        events.wait("agent_end")
        refs = cast(list[dict[str, str]], reply["files"])
        self.assertEqual(set(refs[0]), {"id", "name"})
        self.assertEqual(refs[0]["name"], upload["name"])
        reopened = self.start_with_sessions()
        history = self.get_json(reopened, "/api/history")[1]
        row = cast(list[dict[str, JsonValue]], history["messages"])[0]
        self.assertEqual(row["files"], refs)
        self.assertEqual(row["text"], "")
        payload = {"session_id": history["file_session"], "attachment": refs[0]["id"]}
        status, page = self.post_json(reopened, "/api/files/preview", payload)
        self.assertEqual(status, 200, page)
        self.assertEqual(page["data"], "hello")
        self.assertEqual(page["path"], upload["name"])
        stored_path = next(folder.iterdir())
        path_ref = {"session_id": history["file_session"], "path": str(stored_path)}
        status, resolved = self.post_json(reopened, "/api/files/preview", path_ref)
        self.assertEqual(status, 200, resolved)
        self.assertEqual(resolved["ref"], {"attachment": refs[0]["id"]})
        self.assertEqual(resolved["data"], "hello")
        path_ref["path"] = str(folder / "unregistered.txt")
        self.assertEqual(self.post(reopened, "/api/files/preview", path_ref)[0], 400)
        status, replay = self.post_json(reopened, "/api/chat", {"text": "重发", "files": refs})
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["files"], refs)
        self.assertEqual(len(list(folder.iterdir())), 1)

    def test_preview_is_session_scoped_local_and_read_only(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        file = self.root / "路径.txt"
        file.write_bytes(b"first\nsecond\n")
        payload = {"session_id": history["file_session"], "path": file.name, "line": 2}
        url = "/api/files/preview"
        status, page = self.post_json(server, url, payload)
        self.assertEqual(status, 200, page)
        self.assertEqual(page["data"], "second\n")
        self.assertFalse(self.stream.requests)
        self.assertEqual(self.get_json(server, "/api/history")[1]["messages"], history["messages"])
        for changes, code in [
            ({"session_id": "stale"}, 409),
            ({"offset": True}, 400),
            ({"line": -1}, 400),
            ({"attachment": "a" * 32}, 400),
            ({"path": "../outside"}, 400),
            ({"path": ".tao/settings.json"}, 400),
        ]:
            self.assertEqual(self.post(server, url, {**payload, **changes})[0], code)
        unknown = {"session_id": history["file_session"], "attachment": "a" * 32}
        self.assertEqual(self.post(server, url, unknown)[0], 404)
        for headers in [{"Origin": "https://other.invalid"}, {"Host": "other.invalid"}]:
            self.assertEqual(
                self.request(server, "POST", url, json.dumps(payload).encode(), headers)[0], 403
            )

    def test_preview_metadata_for_binary_pdf_and_image(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        session_id = history["file_session"]
        cases = (
            ("blob.bin", b"\x00\x01\x02", "binary", "application/octet-stream"),
            ("doc.pdf", b"%PDF-1.4\n%%EOF", "pdf", "application/pdf"),
            ("pic.png", b"\x89PNG\r\n\x1a\nbody", "image", "image/png"),
        )
        for name, data, kind, mime in cases:
            (self.root / name).write_bytes(data)
            status, page = self.post_json(
                server,
                "/api/files/preview",
                {"session_id": session_id, "path": name},
            )
            self.assertEqual(status, 200, (name, page))
            self.assertEqual(
                (
                    page["kind"],
                    page["mime"],
                    page["data"],
                    page["offset"],
                    page["next_offset"],
                    page["line"],
                    page["size"],
                ),
                (kind, mime, data.hex(" ") if kind == "binary" else "", 0, None, 1, len(data)),
                name,
            )


class FileRawTest(SessionTestCase):
    def raw_url(self, session_id: object, **params: object) -> str:
        return "/api/files/raw?" + urlencode({"session_id": session_id, **params})

    def test_raw_serves_allowed_media_and_binary(self) -> None:
        server = self.start_with_sessions()
        session_id = self.get_json(server, "/api/history")[1]["file_session"]
        cases = (
            ("pic.png", b"\x89PNG\r\n\x1a\nbody", "image/png"),
            ("doc.pdf", b"%PDF-1.4\n%%EOF", "application/pdf"),
            ("song.mp3", b"ID3\x04\x00", "audio/mpeg"),
            ("clip.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4"),
            ("blob.bin", b"\x00\x01\x02", "application/octet-stream"),
        )
        for name, data, mime in cases:
            (self.root / name).write_bytes(data)
            status, headers, body = self.request(server, "GET", self.raw_url(session_id, path=name))
            self.assertEqual(status, 200, (name, body))
            self.assertEqual(body, data, name)
            self.assertEqual(headers["Content-Type"], mime, name)
            self.assertEqual(headers["Content-Length"], str(len(data)), name)
            self.assertEqual(headers["Accept-Ranges"], "bytes", name)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff", name)
            self.assertEqual(headers["Content-Disposition"], "inline", name)
            self.assertIn("ETag", headers, name)
            self.assertIn("Last-Modified", headers, name)

    def test_raw_svg_sets_sandbox_csp(self) -> None:
        server = self.start_with_sessions()
        session_id = self.get_json(server, "/api/history")[1]["file_session"]
        data = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
        (self.root / "pic.svg").write_bytes(data)
        status, headers, body = self.request(
            server, "GET", self.raw_url(session_id, path="pic.svg")
        )
        self.assertEqual((status, body, headers["Content-Type"]), (200, data, "image/svg+xml"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", headers["Content-Security-Policy"])

    def test_raw_range_and_etag(self) -> None:
        server = self.start_with_sessions()
        session_id = self.get_json(server, "/api/history")[1]["file_session"]
        data = b"\x89PNG\r\n\x1a\n0123456789"
        (self.root / "pic.png").write_bytes(data)
        url = self.raw_url(session_id, path="pic.png")
        status, headers, body = self.request(server, "GET", url)
        self.assertEqual((status, body), (200, data))
        etag = headers["ETag"]
        status, headers, body = self.request(server, "GET", url, headers={"If-None-Match": etag})
        self.assertEqual((status, body), (304, b""))
        self.assertEqual(headers["ETag"], etag)
        for value, expected, content_range in (
            ("bytes=0-3", data[:4], f"bytes 0-3/{len(data)}"),
            ("bytes=4-", data[4:], f"bytes 4-{len(data) - 1}/{len(data)}"),
            ("bytes=-4", data[-4:], f"bytes {len(data) - 4}-{len(data) - 1}/{len(data)}"),
        ):
            status, headers, body = self.request(server, "GET", url, headers={"Range": value})
            self.assertEqual((status, body), (206, expected), value)
            self.assertEqual(headers["Content-Range"], content_range, value)
            self.assertEqual(headers["Content-Length"], str(len(expected)), value)
        for value in ("bytes=999-1000", "bytes=0-1,3-4", "bytes=nope"):
            status, headers, body = self.request(server, "GET", url, headers={"Range": value})
            self.assertEqual((status, body), (416, b""), value)
            self.assertEqual(headers["Content-Range"], f"bytes */{len(data)}", value)

    def test_raw_guards_session_origin_and_host(self) -> None:
        server = self.start_with_sessions()
        session_id = self.get_json(server, "/api/history")[1]["file_session"]
        (self.root / "blob.bin").write_bytes(b"\x00\x01")
        url = self.raw_url(session_id, path="blob.bin")
        self.assertEqual(self.request(server, "GET", url)[0], 200)
        for stale in (
            self.raw_url("stale", path="blob.bin"),
            self.raw_url("", path="blob.bin"),
            "/api/files/raw?" + urlencode({"path": "blob.bin"}),
        ):
            self.assertEqual(self.request(server, "GET", stale)[0], 409, stale)
        for headers in (
            {"Origin": "https://other.invalid"},
            {"Host": "other.invalid"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            self.assertEqual(self.request(server, "GET", url, headers=headers)[0], 403, headers)

    def test_raw_rejects_bad_paths_text_and_documents_without_leaking(self) -> None:
        server = self.start_with_sessions()
        session_id = self.get_json(server, "/api/history")[1]["file_session"]
        for path in ("../outside", ".tao/settings.json", ".git/config", "missing-secret.txt"):
            status, _, body = self.request(server, "GET", self.raw_url(session_id, path=path))
            self.assertEqual(status, 400, path)
            text = body.decode("utf-8")
            self.assertNotIn(path, text)
            self.assertNotIn(str(self.root), text)
        (self.root / "notes.txt").write_bytes(b"hello")
        status, _, body = self.request(server, "GET", self.raw_url(session_id, path="notes.txt"))
        self.assertEqual(status, 400)
        self.assertNotIn("notes.txt", body.decode("utf-8"))
        archive = self.root / "list.zip"
        with zipfile.ZipFile(archive, "w") as archive_file:
            archive_file.writestr("a.txt", "abc")
        status, _, body = self.request(server, "GET", self.raw_url(session_id, path="list.zip"))
        self.assertEqual(status, 400)
        self.assertNotIn("list.zip", body.decode("utf-8"))
        both = self.raw_url(session_id, path="notes.txt", attachment="a" * 32)
        self.assertEqual(self.request(server, "GET", both)[0], 400)
        missing = self.raw_url(session_id, attachment="a" * 32)
        self.assertEqual(self.request(server, "GET", missing)[0], 404)
        duplicate = "/api/files/raw?" + urlencode(
            [("session_id", session_id), ("path", "notes.txt"), ("path", "notes.txt")]
        )
        self.assertEqual(self.request(server, "GET", duplicate)[0], 400)

    def test_raw_attachment(self) -> None:
        folder = self.root / ".tao" / "attachments"
        self.enterContext(mock.patch("app.web.handlers.attachments_dir", return_value=folder))
        server = self.start_with_sessions(stream=FauxStream([FauxStep(text="收到")]))
        events = EventStream(server)
        self.addCleanup(events.close)
        data = b"\x89PNG\r\n\x1a\nattachment"
        upload = {
            "name": "图 1.png",
            "mime_type": "image/png",
            "data": base64.b64encode(data).decode(),
        }
        status, reply = self.post_json(server, "/api/chat", {"text": "", "files": [upload]})
        self.assertEqual(status, 200, reply)
        events.wait("agent_end")
        refs = cast(list[dict[str, str]], reply["files"])
        history = self.get_json(server, "/api/history")[1]
        url = self.raw_url(history["file_session"], attachment=refs[0]["id"])
        status, headers, body = self.request(server, "GET", url)
        self.assertEqual((status, body, headers["Content-Type"]), (200, data, "image/png"))


class FileOpenTest(SessionTestCase):
    def test_open_path_and_attachment_with_system_app(self) -> None:
        folder = self.root / ".tao" / "attachments"
        self.enterContext(mock.patch("app.web.handlers.attachments_dir", return_value=folder))
        server = self.start_with_sessions(stream=FauxStream([FauxStep(text="收到")]))
        events = EventStream(server)
        self.addCleanup(events.close)
        upload = {"name": "文件 1.txt", "data": "aGVsbG8="}
        status, reply = self.post_json(server, "/api/chat", {"text": "", "files": [upload]})
        self.assertEqual(status, 200, reply)
        events.wait("agent_end")
        refs = cast(list[dict[str, str]], reply["files"])
        file = self.root / "notes.txt"
        file.write_bytes(b"hi")
        history = self.get_json(server, "/api/history")[1]
        with mock.patch("app.web.handlers.open_with_system") as opener:
            status, body = self.post_json(
                server,
                "/api/files/open",
                {"session_id": history["file_session"], "path": file.name},
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body, {"ok": True})
            opener.assert_called_once_with(file.resolve())
            reopened = self.start_with_sessions()
            reopened_history = self.get_json(reopened, "/api/history")[1]
            payload = {
                "session_id": reopened_history["file_session"],
                "attachment": refs[0]["id"],
            }
            status, body = self.post_json(reopened, "/api/files/open", payload)
            self.assertEqual(status, 200, body)
            self.assertEqual(body, {"ok": True})
            stored = folder / f"{refs[0]['id']}-{upload['name']}"
            opener.assert_called_with(stored.resolve())
        self.assertFalse(self.stream.requests)

    def test_open_guards_session_local_origin_and_path(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        (self.root / "notes.txt").write_bytes(b"hi")
        (self.root / "sub").mkdir()
        payload = {"session_id": history["file_session"], "path": "notes.txt"}
        url = "/api/files/open"
        with mock.patch("app.web.handlers.open_with_system") as opener:
            self.assertEqual(self.post_json(server, url, payload)[0], 200)
            for changes, code in [
                ({"session_id": "stale"}, 409),
                ({"path": "../outside"}, 400),
                ({"path": ".tao/settings.json"}, 400),
                ({"path": 1}, 400),
                ({"attachment": "a" * 32}, 400),
                ({"path": "notes.txt", "attachment": "a" * 32}, 400),
            ]:
                self.assertEqual(self.post(server, url, {**payload, **changes})[0], code)
            self.assertEqual(
                self.post(server, url, {"session_id": history["file_session"]})[0], 400
            )
            unknown = {"session_id": history["file_session"], "attachment": "a" * 32}
            self.assertEqual(self.post(server, url, unknown)[0], 404)
            body = json.dumps(payload).encode()
            for headers in [
                {"Origin": "https://other.invalid"},
                {"Host": "other.invalid"},
                {"Sec-Fetch-Site": "cross-site"},
                {"Content-Type": "text/plain"},
            ]:
                self.assertEqual(self.request(server, "POST", url, body, headers)[0], 403)
            opener.assert_called_once_with((self.root / "notes.txt").resolve())

    def test_open_reports_launcher_failure_without_leaking_path(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        file = self.root / "secret.txt"
        file.write_bytes(b"hi")
        payload = {"session_id": history["file_session"], "path": file.name}
        with mock.patch(
            "app.web.handlers.open_with_system", side_effect=OSError(f"cannot open {file}")
        ):
            status, body = self.post_json(server, "/api/files/open", payload)
        self.assertEqual(status, 400, body)
        self.assertNotIn(str(file), str(body["error"]))
        self.assertNotIn(file.name, str(body["error"]))

    def test_open_falls_back_to_the_containing_folder(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        folder = self.root / "src"
        folder.mkdir()
        file = folder / "report.txt"
        file.write_bytes(b"hi\n")
        payload = {"session_id": history["file_session"], "path": "src/report.txt"}
        with mock.patch(
            "app.web.handlers.open_with_system", side_effect=[OSError("没有关联应用"), None]
        ) as opener:
            status, body = self.post_json(server, "/api/files/open", payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "folder": True})
        self.assertEqual(
            [call.args[0] for call in opener.call_args_list],
            [file.resolve(), folder.resolve()],
        )

    def test_open_missing_file_opens_its_folder(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        folder = self.root / "src"
        folder.mkdir()
        payload = {"session_id": history["file_session"], "path": "src/missing.py"}
        with mock.patch("app.web.handlers.open_with_system") as opener:
            status, body = self.post_json(server, "/api/files/open", payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "folder": True})
        opener.assert_called_once_with(folder.resolve())

    def test_open_folder_flag_opens_the_file_parent(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        folder = self.root / "src"
        folder.mkdir()
        file = folder / "app.py"
        file.write_bytes(b"print('hi')\n")
        payload = {"session_id": history["file_session"], "path": "src/app.py", "folder": True}
        with mock.patch("app.web.handlers.open_with_system") as opener:
            status, body = self.post_json(server, "/api/files/open", payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "folder": True})
        opener.assert_called_once_with(folder.resolve())

    def test_open_reports_when_folder_fallback_also_fails(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        (self.root / "src").mkdir()
        (self.root / "src" / "report.txt").write_bytes(b"hi")
        payload = {"session_id": history["file_session"], "path": "src/report.txt"}
        with mock.patch(
            "app.web.handlers.open_with_system",
            side_effect=[OSError("文件打不开"), OSError("目录打不开")],
        ):
            status, body = self.post_json(server, "/api/files/open", payload)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "系统无法打开文件所在目录")

    def test_open_does_not_open_a_folder_for_unsafe_paths(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        with mock.patch("app.web.handlers.open_with_system") as opener:
            for path in ("../outside/x.py", ".tao/settings.json", ".git/config"):
                payload = {"session_id": history["file_session"], "path": path}
                self.assertEqual(self.post_json(server, "/api/files/open", payload)[0], 400)
        opener.assert_not_called()

    def test_open_and_preview_resolve_relative_to_session_root(self) -> None:
        server = self.start_with_sessions()
        history = self.get_json(server, "/api/history")[1]
        other = self.root / "worktree"
        other.mkdir()
        (other / "notes.txt").write_bytes(b"session\n")
        payload = {"session_id": history["file_session"], "path": "notes.txt"}
        with (
            mock.patch.object(
                WebApp, "_session_cwd", new_callable=mock.PropertyMock, return_value=str(other)
            ),
            mock.patch("app.web.handlers.open_with_system") as opener,
        ):
            status, body = self.post_json(server, "/api/files/open", payload)
            self.assertEqual(status, 200, body)
            opener.assert_called_once_with((other / "notes.txt").resolve())
            status, page = self.post_json(server, "/api/files/preview", payload)
            self.assertEqual(status, 200, page)
            self.assertEqual(page["data"], "session\n")


class SessionOpenDirTest(SessionTestCase):
    def test_open_session_dir_uses_system_without_leaking_path(self) -> None:
        server = self.start_with_sessions()
        session_path = self.write_session("20261224-100001.jsonl")
        url = "/api/sessions/open-dir"
        with mock.patch("app.web.handlers.open_with_system") as opener:
            status, body = self.post_json(server, url, {"path": str(session_path)})
            self.assertEqual(status, 200, body)
            self.assertEqual(body, {"ok": True})
            opener.assert_called_once_with(self.sessions_dir.resolve())
            for payload in [
                {},
                {"path": 1},
                {"path": "relative.jsonl"},
                {"path": str(self.sessions_dir / "notes.txt")},
                {"path": str(self.root / "20261224-100001.jsonl")},
            ]:
                self.assertEqual(self.post_json(server, url, payload)[0], 400, payload)
            missing = {"path": str(self.sessions_dir / "missing.jsonl")}
            self.assertEqual(self.post_json(server, url, missing)[0], 404)
            body = json.dumps({"path": str(session_path)}).encode()
            for headers in [
                {"Origin": "https://other.invalid"},
                {"Host": "other.invalid"},
                {"Sec-Fetch-Site": "cross-site"},
                {"Content-Type": "text/plain"},
            ]:
                self.assertEqual(self.request(server, "POST", url, body, headers)[0], 403)
            opener.assert_called_once_with(self.sessions_dir.resolve())
            self.assertEqual(self.stream.requests, [])
        with mock.patch("app.web.handlers.open_with_system", side_effect=OSError("cannot open")):
            status, body = self.post_json(server, url, {"path": str(session_path)})
        self.assertEqual(status, 400, body)
        self.assertNotIn(str(self.sessions_dir), str(body["error"]))
        self.assertNotIn("20261224-100001.jsonl", str(body["error"]))


class PlanWebTest(SessionTestCase):
    def test_read_only_session_can_inspect_but_not_edit_plan(self) -> None:
        board = TeamBoard(session=SessionStore(self.initial, cwd=str(self.root)), enabled=True)
        board.plan([{"id": "a", "subject": "待执行"}])
        server = self.start_with_sessions()
        self.assertEqual(self.post_json(server, "/api/settings", {"approval": "read-only"})[0], 200)
        self.assertFalse(self.get_json(server, "/api/overview")[1]["can_plan"])
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "/plan 修改"})[0], 403)
        self.assertEqual(self.post_json(server, "/api/tasks/close", {})[0], 403)
        self.assertTrue(self.get_json(server, "/api/overview")[1]["tasks"])

    def test_plan_is_visible_before_execution(self) -> None:
        plan = ToolCall(
            id="save",
            name="team_plan",
            arguments={
                "tasks": [
                    {"id": "feature", "subject": "导出", "acceptance": "CSV 可打开", "priority": 0},
                ]
            },
        )
        stream = FauxStream(
            [FauxStep(tool_calls=(plan,), stop_reason="toolUse"), FauxStep(text="请确认")]
        )
        server = self.start_with_sessions(stream=stream)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "/plan"})[0], 400)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "/plan 导出 CSV"})[0], 200)
        events.wait("agent_end")
        status, payload = self.get_json(server, "/api/overview")
        self.assertEqual(status, 200)
        self.assertTrue(payload["can_plan"])
        tasks = cast(list[dict[str, JsonValue]], payload["tasks"])
        self.assertEqual([t["status"] for t in tasks], ["pending"])
        self.assertEqual(tasks[0]["acceptance"], "CSV 可打开")
        history = cast(list[dict[str, JsonValue]], payload["task_history"])
        self.assertEqual([t["op"] for t in history], ["plan"])
        self.assertTrue(history[0]["at"])
        self.assertNotIn("bash", {t.name for t in stream.requests[0].tools})

    def test_plan_command_accepts_images(self) -> None:
        stream = FauxStream([FauxStep(text="请确认")])
        server = self.start_with_sessions(stream=stream)
        events = EventStream(server)
        self.addCleanup(events.close)
        image = {"mime_type": "image/png", "data": "YWJj"}
        status, payload = self.post_json(
            server, "/api/chat", {"text": "/plan 导出 CSV", "images": [image]}
        )
        self.assertEqual(status, 200, payload)
        events.wait("agent_end")
        last = stream.requests[-1].messages[-1]
        self.assertIsInstance(last, UserMessage)
        blocks = cast(list[TextContent | ImageContent], cast(UserMessage, last).content)
        self.assertEqual(blocks[0], TextContent(text="/plan 导出 CSV"))
        self.assertEqual(blocks[1], ImageContent(data="YWJj", mime_type="image/png"))
        self.assertNotIn("bash", {t.name for t in stream.requests[0].tools})

    def test_plan_with_just_an_image_enters_plan_mode(self) -> None:
        stream = FauxStream([FauxStep(text="请确认")])
        server = self.start_with_sessions(stream=stream)
        events = EventStream(server)
        self.addCleanup(events.close)
        image = {"mime_type": "image/png", "data": PNG_ABC}
        status, payload = self.post_json(server, "/api/chat", {"text": "/plan", "images": [image]})
        self.assertEqual(status, 200, payload)
        events.wait("agent_end")
        self.assertEqual(len(stream.requests), 1)
        self.assertNotIn("bash", {t.name for t in stream.requests[0].tools})
        self.assertIn("team_plan", {t.name for t in stream.requests[0].tools})
        last = cast(UserMessage, stream.requests[0].messages[-1])
        self.assertEqual(
            last.content,
            [TextContent(text="/plan"), ImageContent(data=PNG_ABC, mime_type="image/png")],
        )


class SessionsTest(SessionTestCase):
    """会话列表, 切换与新建."""

    def test_sleep_and_resume_background_session(self) -> None:
        self.write_session(self.initial.name, "保留历史")
        other = self.write_session("20261211-110000.jsonl")
        with mock.patch.dict(os.environ, TAO_SESSION_IDLE_MINUTES="0.002"):
            app = self.start_with_sessions().app
        original = app.runtime
        original.set_thinking_level("high")
        original.pending.follow_up.append("尚待处理")
        app.open_session({"path": str(other)})
        foreground = app.runtime
        time.sleep(0.3)
        self.assertFalse(
            any(
                row.get("sleeping")
                for row in cast(list[dict[str, JsonValue]], app.sessions()["sessions"])
            )
        )
        original.pending.follow_up.clear()
        for _ in range(80):
            rows = cast(list[dict[str, JsonValue]], app.sessions()["sessions"])
            if any(row.get("sleeping") and row["path"] == str(self.initial) for row in rows):
                break
            time.sleep(0.025)
        else:
            self.fail("后台会话未按时休眠")
        self.assertIs(app.runtime, foreground)
        app.update_settings({"workspace_approval": "read-only"})
        app.open_session({"path": str(self.initial)})
        self.assertEqual(app.settings()["session_approval"], "inherit")
        self.assertEqual(app.runtime.approval_mode, "read-only")
        self.assertIsNot(app.runtime, original)
        self.assertEqual(app.runtime.session_id, original.session_id)
        self.assertEqual(app.runtime.thinking_level, "high")
        self.assertIn("保留历史", str(app.runtime.messages))

    def test_sleep_restore_failure_starts_separate_session(self) -> None:
        self.write_session(self.initial.name, "不能丢失")
        other = self.write_session("20261211-110000.jsonl")
        with mock.patch.dict(os.environ, TAO_SESSION_IDLE_MINUTES="0.001"):
            app = self.start_with_sessions().app
        pending = app.runtime.pending.follow_up
        pending.append("待处理")
        app.open_session({"path": str(other)})
        pending.clear()
        for _ in range(100):
            if any(
                row.get("sleeping")
                for row in cast(list[dict[str, JsonValue]], app.sessions()["sessions"])
            ):
                break
            time.sleep(0.02)
        builder = app._session_builder
        assert builder

        def fail_old(target: SessionSwitch) -> Runtime:
            if target.path == str(self.initial):
                raise ValueError("模拟恢复失败")
            return builder(target)

        with mock.patch.object(app, "_session_builder", fail_old):
            result = app.open_session({"path": str(self.initial)})
        self.assertNotIn(app.session_path, (str(self.initial), str(other)))
        self.assertIn("不能丢失", str(SessionStore(self.initial, cwd=str(self.root)).entries()))
        self.assertIn("warning", result)

    def test_legacy_agent_fork_hidden_but_user_fork_listed(self) -> None:
        parent = SessionStore(self.initial, cwd=str(self.root))
        leaf = parent.append_message(UserMessage(content="主会话", timestamp=0))
        child = parent.fork(leaf.id)
        branch = parent.fork(leaf.id)
        server = self.start_with_sessions()

        def names() -> set[str]:
            status, payload = self.get_json(server, "/api/sessions")
            self.assertEqual(status, 200)
            rows = cast(list[dict[str, JsonValue]], payload["sessions"])
            return {str(row["name"]) for row in rows}

        self.assertEqual(names(), {child.path.name, branch.path.name, self.initial.name})
        with mock.patch.object(Path, "open", side_effect=AssertionError("重读未变化的日志")):
            self.assertEqual(names(), {child.path.name, branch.path.name, self.initial.name})
        parent.append_event(
            descriptor_event(
                AgentDescriptor(
                    name="lead/worker",
                    parent="lead",
                    provider="faux",
                    model="faux-1",
                    cwd=str(self.root),
                    preset=None,
                    session_path=str(child.path.resolve()),
                ),
                "fork",
            )
        )
        self.assertEqual(names(), {branch.path.name, self.initial.name})
        self.assertEqual(child.messages(), branch.messages())
        parent.backend.set_archived(self.initial, True)
        self.assertEqual(names(), {branch.path.name})
        self.initial.unlink()
        self.assertEqual(names(), {child.path.name, branch.path.name})

    def test_sessions_lists_the_current_file_and_others(self) -> None:
        # 空文件按 mtime 排序, 不让亚毫秒精度盖过同一毫秒写入的用户消息。
        os.utime(self.initial, (1_600_000_000, 1_600_000_000))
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

    def test_sidebar_order_follows_user_messages_not_file_writes(self) -> None:
        os.utime(self.initial, (1_600_000_000, 1_600_000_000))
        with mock.patch("agent.session._now_iso", return_value="2026-12-20T10:00:00.000Z"):
            older = self.write_session("20261220-100000.jsonl", "旧问题")
        with mock.patch("agent.session._now_iso", return_value="2026-12-21T10:00:00.000Z"):
            newer = self.write_session("20261221-100000.jsonl", "新问题")
        server = self.start_with_sessions(path=newer)

        def order() -> list[str]:
            _, payload = self.get_json(server, "/api/sessions")
            rows = cast(list[dict[str, JsonValue]], payload["sessions"])
            return [
                row["name"]
                for row in rows
                if row["name"] in {"20261220-100000.jsonl", "20261221-100000.jsonl"}
            ]

        self.assertEqual(order(), ["20261221-100000.jsonl", "20261220-100000.jsonl"])
        store = SessionStore(older, cwd=str(self.root))
        # 变更说明与设置通知都会写文件, 但都不是用户开口, 不能把旧会话顶到最前.
        store.append_custom("tao.changeset", {"title": "改一下"})
        store.append_message(UserMessage(content="换模型", settings_notice=True, timestamp=0))
        self.assertEqual(order(), ["20261221-100000.jsonl", "20261220-100000.jsonl"])
        rows = cast(
            list[dict[str, JsonValue]], self.get_json(server, "/api/sessions")[1]["sessions"]
        )
        older_row = next(row for row in rows if row["name"] == "20261220-100000.jsonl")
        # 列表上显示的时间也是用户最后开口的时间, 不是文件刚被写过的时间.
        self.assertEqual(
            datetime.fromisoformat(str(older_row["updated_at"]))
            .astimezone(UTC)
            .isoformat(timespec="seconds"),
            "2026-12-20T10:00:00+00:00",
        )

        events = EventStream(server)
        self.addCleanup(events.close)
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": str(older)})[0], 200)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "再问一句"})[0], 200)
        events.wait("agent_end")
        self.assertEqual(order(), ["20261220-100000.jsonl", "20261221-100000.jsonl"])

    def test_sessions_rows_carry_review_verdict_and_client_passes_it(self) -> None:
        other = self.write_session("旧会话.jsonl", "旧问题")
        version = ChangeVersion(
            repo="repo",
            branch="feature",
            base="main",
            base_commit="a",
            head="b",
            digest="c",
        )

        def record(path: Path, verdict: str, title: str) -> None:
            store = SessionStore(path, cwd=str(self.root))
            request = store.append_message(UserMessage(content="需求", timestamp=0))
            store.set_session_info(title)
            record_review(
                store,
                {
                    "version": version.to_dict(),
                    "requirement_source": request.id,
                    "verdict": verdict,
                    "reason": "理由",
                    "findings": [],
                },
            )

        record(self.initial, "revise", "当前评审")
        record(other, "accept", "旧会话")
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        rows = {
            cast(str, row["name"]): row
            for row in cast(list[dict[str, JsonValue]], payload["sessions"])
        }
        self.assertEqual(rows[self.initial.name]["review_verdict"], "revise")
        self.assertTrue(rows[self.initial.name]["current"])
        self.assertEqual(rows[other.name]["review_verdict"], "accept")

        status, data = self.post_json(server, "/api/client", {"method": "sessions"})
        self.assertEqual(status, 200)
        clients = {
            cast(str, row["title"]): row
            for row in cast(list[dict[str, JsonValue]], data["sessions"])
        }
        self.assertEqual(clients["当前评审"]["review_verdict"], "revise")
        self.assertEqual(clients["旧会话"]["review_verdict"], "accept")

    def test_sessions_mark_only_successful_pr_creation_and_keep_it_in_archive(self) -> None:
        url = "https://github.com/example/test-repo/pull/42"
        other = self.write_session("旧会话.jsonl", url)
        store = SessionStore(other, cwd=str(self.root))
        server = self.start_with_sessions()

        def run(
            call_id: str, command: str, output: str, *, error: bool = False, job_id: str = ""
        ) -> None:
            name = "job_output" if job_id else "bash"
            args: dict[str, JsonValue] = {"job_id": job_id} if job_id else {"command": command}
            store.append_message(
                AssistantMessage(
                    content=[ToolCall(id=call_id, name=name, arguments=args)],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(),
                    stop_reason="toolUse",
                    timestamp=1,
                )
            )
            store.append_message(
                ToolResultMessage(
                    tool_call_id=call_id,
                    tool_name=name,
                    content=[TextContent(text=output)],
                    is_error=error,
                    timestamp=2,
                )
            )

        def rows(archived: bool = False) -> list[dict[str, JsonValue]]:
            path = "/api/sessions?archived=1" if archived else "/api/sessions"
            status, data = self.get_json(server, path)
            self.assertEqual(status, 200)
            return cast(list[dict[str, JsonValue]], data["sessions"])

        run("view", "gh pr view --json url -q .url", url)
        run("failed", "gh pr create", url, error=True)
        run("preview", "gh pr create --dry-run", url)
        run("text", "echo 'gh pr create'", url)
        run("invalid", "gh pr create", "https://github.com.evil/example/test-repo/pull/42")
        self.assertFalse(any(row.get("prs") for row in rows()))

        run("first", "gh pr create --fill", url)
        self.assertEqual(
            [row.get("prs") for row in rows() if not row["current"]],
            [[{"url": url, "followups": 0}]],
        )
        store.append_message(UserMessage(content="再改一版", timestamp=3))
        store.append_message(UserMessage(content="设置已更新", timestamp=4, settings_notice=True))
        self.assertEqual(
            [row.get("prs") for row in rows() if not row["current"]],
            [[{"url": url, "followups": 1}]],
        )
        latest = "https://github.com/example/test-repo/pull/43"
        run("next", "cd .worktrees/feature && gh pr create --draft", "[job_id=ab status=running]")
        run("poll", "", f"[job_id=ab status=completed]\nwarning\n{latest}\n", job_id="ab")
        run("review", "gh pr view", url)
        store.append_message(UserMessage(content="新增后续", timestamp=5))
        expected = [{"url": url, "followups": 2}, {"url": latest, "followups": 1}]
        self.assertEqual([row.get("prs") for row in rows() if not row["current"]], [expected])
        self.assertEqual([row.get("prs") for row in rows() if row["current"]], [None])
        status, data = self.post_json(server, "/api/client", {"method": "sessions"})
        self.assertEqual(status, 200)
        clients = cast(list[dict[str, JsonValue]], data["sessions"])
        marked = [row.get("prs") for row in clients if row["title"] == "旧会话"]
        self.assertEqual(marked, [expected])
        status, _ = self.post_json(server, "/api/sessions/archive", {"path": str(other)})
        self.assertEqual(status, 200)
        self.assertEqual([row.get("prs") for row in rows(archived=True)], [expected])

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

    def test_sessions_rows_carry_the_session_id(self) -> None:
        other = self.write_session("20261211-110000.jsonl", "旧")
        server = self.start_with_sessions()
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        rows = [
            cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], payload["sessions"])
            if isinstance(row, dict)
        ]
        other_row = next(row for row in rows if row["path"] == str(other.resolve()))
        header = SessionStore(other, cwd=str(self.root)).header
        assert header is not None
        self.assertEqual(other_row["id"], header.id)
        # 旧时间戳空文件既没有文件名尾段 id, 也没有文件头.
        current_row = next(row for row in rows if row["current"])
        self.assertIsNone(current_row["id"])

    def test_new_session_file_name_carries_header_session_id(self) -> None:
        server = self.start_with_sessions(new=True)
        status, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        current = Path(cast(str, listed["current"]))
        self.assertRegex(current.name, r"^\d{8}-\d{6}-[0-9a-f]{32}\.jsonl$")
        ident = session_id_from_path(current)
        self.assertIsNotNone(ident)
        rows = [
            cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], listed["sessions"])
            if isinstance(row, dict)
        ]
        current_row = next(row for row in rows if row["current"])
        self.assertEqual(current_row["id"], ident)
        # 落盘后的文件头 id 与文件名尾段一致.
        SessionStore(current, cwd=str(self.root)).append_message(
            UserMessage(content="你好", timestamp=0)
        )
        header = SessionStore(current, cwd=str(self.root)).header
        assert header is not None
        self.assertEqual(header.id, ident)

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

    def test_fork_uses_the_same_reply_id_in_stream_and_history(self) -> None:
        server = self.start_with_sessions(
            stream=FauxStream(
                [FauxStep(text="同一答案"), FauxStep(text="同一答案"), FauxStep(text="新分支")]
            )
        )
        events = EventStream(server)
        self.addCleanup(events.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "第一问"})[0], 200)
        events.wait("agent_end")
        reply = event_data(events.wait("message_end"))["entry_id"]
        again = EventStream(
            server, path=f"/api/events?format=tao/v1&since={events.wait('agent_end')['id']}"
        )
        self.addCleanup(again.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "第二问"})[0], 200)
        again.wait("agent_end")
        source = self.initial.read_bytes()
        history = self.get_json(server, "/api/history")[1]
        rows = cast(list[dict[str, JsonValue]], history["messages"])
        self.assertEqual(rows[1]["entry_id"], reply)
        self.assertNotEqual(rows[3]["entry_id"], reply)
        request = {"path": history["path"], "entry_id": reply}
        status, fork = self.post_json(server, "/api/sessions/fork", request)
        self.assertEqual(status, 200, fork)
        self.assertNotEqual(fork["current"], history["path"])
        self.assertEqual(event_data(events.wait("session_changed"))["path"], fork["current"])
        self.assertEqual(self.get_json(server, "/api/history")[1]["messages"], rows[:2])
        self.assertEqual(self.post_json(server, "/api/sessions/fork", request)[0], 409)
        resumed = EventStream(
            server, path=f"/api/events?format=tao/v1&since={events.wait('session_changed')['id']}"
        )
        self.addCleanup(resumed.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "从这里继续"})[0], 200)
        resumed.wait("agent_end")
        self.assertNotIn("第二问", str(self.stream.requests[-1].messages))
        self.assertIn("第一问", str(self.stream.requests[-1].messages))
        self.assertEqual(self.initial.read_bytes(), source)

    def test_fork_requires_a_visible_reply_and_all_its_tool_results(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        user = store.append_message(UserMessage(content="问题", timestamp=1))
        reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="检查中"), ToolCall(id="a", name="read", arguments={})],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=2,
            )
        )
        server = self.start_with_sessions()
        request = {"path": str(self.initial), "entry_id": reply.id}
        for invalid in (user.id, "", "missing"):
            status, _ = self.post_json(
                server, "/api/sessions/fork", {**request, "entry_id": invalid}
            )
            self.assertEqual(status, 400)
        self.assertEqual(self.post_json(server, "/api/sessions/fork", request)[0], 409)
        self.assertEqual(list(self.sessions_dir.glob("*.jsonl")), [self.initial])
        store.append_message(
            ToolResultMessage(
                tool_call_id="a",
                tool_name="read",
                content=[TextContent(text="文件")],
                is_error=False,
                timestamp=3,
            )
        )
        store.append_message(UserMessage(content="后续", timestamp=4))
        store.append_context_edit(user.id, {"content": "已编辑的问题"})
        self.assertEqual(self.post_json(server, "/api/sessions/fork", request)[0], 200)
        rows = cast(
            list[dict[str, JsonValue]], self.get_json(server, "/api/history")[1]["messages"]
        )
        self.assertEqual([row["text"] for row in rows], ["已编辑的问题", "检查中", "文件"])

    def test_edit_user_message_resends_in_place_and_drops_old_replies(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        first = store.append_message(UserMessage(content="第一问", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="旧回答")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        server = self.start_with_sessions(stream=FauxStream([FauxStep(text="新回答")]))
        for _ in range(2):
            status, original = self.get_json(server, "/api/history?limit=1")
            self.assertEqual(status, 200)
            self.assertEqual(original["nav"], [{"entry_id": first.id, "text": "第一问"}])
            self.assertFalse(original["has_more"])
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server,
            "/api/chat",
            {"text": "改过的问题", "interactive": True, "edit_entry_id": first.id},
        )
        self.assertEqual(status, 200, payload)
        entry = event_data(events.wait("user_entry"))["entry_id"]
        self.assertEqual(entry, first.id)
        events.wait("agent_end")
        names = events.names()
        self.assertLess(names.index("history_changed"), names.index("user_entry"))
        request = str(self.stream.requests[-1].messages)
        self.assertIn("改过的问题", request)
        self.assertNotIn("第一问", request)
        self.assertNotIn("旧回答", request)
        status, edited = self.get_json(server, "/api/history?limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(edited["nav"], [{"entry_id": first.id, "text": "改过的问题"}])
        self.assertEqual(edited["messages"], self.get_json(server, "/api/history")[1]["messages"])
        rows = cast(list[dict[str, JsonValue]], edited["messages"])
        self.assertEqual([row["text"] for row in rows], ["改过的问题", "新回答"])
        self.assertEqual(rows[0]["entry_id"], first.id)
        reopened = self.start_with_sessions(stream=FauxStream([]))
        rows = cast(
            list[dict[str, JsonValue]], self.get_json(reopened, "/api/history")[1]["messages"]
        )
        self.assertEqual([row["text"] for row in rows], ["改过的问题", "新回答"])

    def test_edit_user_message_rejects_bad_targets_and_publishes_user_entry(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        user = store.append_message(UserMessage(content="问题", timestamp=1))
        reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="回答")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        server = self.start_with_sessions()
        events = EventStream(server)
        self.addCleanup(events.close)
        for ident in (reply.id, "missing", ""):
            status, _ = self.post_json(
                server, "/api/chat", {"text": "新问题", "edit_entry_id": ident}
            )
            self.assertEqual(status, 400)
        status, payload = self.post_json(server, "/api/chat", {"text": "再问"})
        self.assertEqual(status, 200, payload)
        entry = event_data(events.wait("user_entry"))["entry_id"]
        events.wait("agent_end")
        self.assertIsInstance(entry, str)
        rows = cast(
            list[dict[str, JsonValue]], self.get_json(server, "/api/history")[1]["messages"]
        )
        self.assertEqual(rows[-2]["role"], "user")
        self.assertEqual(rows[-2]["entry_id"], entry)
        self.assertNotEqual(entry, user.id)

    def test_client_rewind_truncates_snapshot_and_persists(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        first = store.append_message(UserMessage(content="第一问", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="第一答")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        second = store.append_message(UserMessage(content="第二问", timestamp=3))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="第二答")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=4,
            )
        )
        server = self.start_with_sessions()
        session_id = cast(str, server.app.client_request({"method": "snapshot"})["session_id"])

        status, snapshot = self.post_json(
            server,
            "/api/client",
            {"method": "rewind", "session_id": session_id, "entry_id": second.id},
        )
        self.assertEqual(status, 200, snapshot)
        rows = cast(list[dict[str, JsonValue]], snapshot["messages"])
        self.assertEqual([row["text"] for row in rows], ["第一问", "第一答"])

        rewound = server.app.client_request(
            {"method": "rewind", "session_id": session_id, "entry_id": first.id}
        )
        self.assertEqual(rewound["messages"], [])
        history = SessionStore(self.initial, cwd=str(self.root)).history()
        self.assertEqual(history.message_ids, [])

    def test_client_rewind_rejects_bad_targets_and_busy_session(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        first = store.append_message(UserMessage(content="问题", timestamp=1))
        reply = store.append_message(
            AssistantMessage(
                content=[TextContent(text="回答")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=2,
            )
        )
        call = ToolCall(id="w", name="write", arguments={"path": "out.txt", "content": "ok"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="完成")]
        )
        server = self.start_with_sessions(stream=stream)
        server.app.update_settings({"approval": "ask"})
        status, snapshot = self.post_json(server, "/api/client", {"method": "snapshot"})
        self.assertEqual(status, 200)
        session_id = cast(str, snapshot["session_id"])
        bad: list[dict[str, JsonValue]] = [
            {"method": "rewind", "session_id": session_id},
            {"method": "rewind", "session_id": session_id, "entry_id": 3},
            {"method": "rewind", "session_id": session_id, "entry_id": ""},
            {"method": "rewind", "session_id": session_id, "entry_id": "missing"},
            {"method": "rewind", "session_id": session_id, "entry_id": reply.id},
            {"method": "rewind", "session_id": "other", "entry_id": first.id},
        ]
        for payload in bad:
            status, _ = self.post_json(server, "/api/client", payload)
            expected = 409 if payload["session_id"] == "other" else 400
            self.assertEqual(status, expected, payload)

        self.assertEqual(
            self.post_json(server, "/api/chat", {"text": "第三问", "interactive": True})[0], 200
        )
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status, overview = self.get_json(server, "/api/overview")
            self.assertEqual(status, 200)
            if isinstance(overview.get("pending_interaction"), dict):
                break
            time.sleep(0.01)
        else:
            self.fail("没有收到审批请求")
        status, _ = self.post_json(
            server,
            "/api/client",
            {"method": "rewind", "session_id": session_id, "entry_id": first.id},
        )
        self.assertEqual(status, 409)
        self.assertEqual(self.post_json(server, "/api/abort", {})[0], 200)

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

    def test_switch_restores_model_and_routes_next_request_per_session(self) -> None:
        def factory(provider: str, model: str) -> StreamFn:
            return FauxStream([FauxStep(text=f"{provider}/{model}")])

        options = ServeOptions(
            provider="default", model="initial", cwd=str(self.root), session_path=str(self.initial)
        )
        with mock.patch("app.web.server.live_stream_factory", return_value=factory):
            server = self.serve(build_app(options))

        def ask() -> str:
            cursor = server.app.events.latest_id
            events = EventStream(server, f"/api/events?format=tao/v1&since={cursor}")
            self.addCleanup(events.close)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "你好"})[0], 200)
            events.wait("agent_end")
            return text_deltas(events.snapshot())

        initial = {"provider": "default", "model": "initial", "thinking": "high"}
        first = {"provider": "one", "model": "a", "thinking": "low"}
        second = {"provider": "two", "model": "b", "thinking": "medium"}
        self.assertEqual(ask(), "default/initial")
        status, old = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200, old)
        self.assertEqual(self.post_json(server, "/api/settings", first)[0], 200)
        self.assertEqual(ask(), "one/a")
        status, created = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200, created)
        self.assertEqual(ask(), "one/a")
        self.assertEqual(self.post_json(server, "/api/settings", second)[0], 200)

        for path, expected in (
            (old["current"], first),
            (created["current"], second),
            (str(self.initial), initial),
        ):
            status, opened = self.post_json(server, "/api/sessions/open", {"path": path})
            self.assertEqual(status, 200, opened)
            settings = self.post_json(server, "/api/settings", {})[1]
            self.assertEqual({key: settings[key] for key in expected}, expected)
            self.assertEqual(ask(), f"{expected['provider']}/{expected['model']}")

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
        self.assertIn("/demo", [entry.name for entry in server.app.commands()])

    def test_approval_follows_session_across_switch_reload_and_restart(self) -> None:
        self.write_session(self.initial.name)
        server = self.start_with_sessions()
        app = server.app
        app.update_settings({"default_approval": "bypass"})
        app.update_settings({"approval": "workspace-write"})
        second = cast(str, app.new_session()["current"])
        self.assertEqual(app.runtime.approval_mode, "bypass")
        app.update_settings({"approval": "bypass"})
        SessionStore(second, cwd=str(self.root)).append_message(
            UserMessage(content="B", timestamp=0)
        )

        app.open_session({"path": str(self.initial)})
        self.assertEqual(app.runtime.approval_mode, "workspace-write")
        self.assertEqual(app.settings()["default_approval"], "bypass")
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "/reload"})[0], 200)
        self.assertEqual(app.runtime.approval_mode, "workspace-write")
        app.update_settings({"default_approval": "ask"})
        app.open_session({"path": second})
        self.assertEqual(app.runtime.approval_mode, "bypass")
        app.open_session({"path": str(self.initial)})
        self.assertEqual(app.runtime.approval_mode, "workspace-write")

        reopened = self.start_with_sessions(path=Path(second)).app
        self.assertEqual(reopened.runtime.approval_mode, "bypass")
        self.assertEqual(reopened.settings()["default_approval"], "ask")
        reopened.new_session()
        self.assertEqual(reopened.runtime.approval_mode, "ask")
        reopened.open_session({"path": str(self.initial)})
        self.assertEqual(reopened.runtime.approval_mode, "workspace-write")

    def test_stale_approval_cannot_modify_another_session(self) -> None:
        self.write_session(self.initial.name)
        server = self.start_with_sessions()
        first = server.app.history()["file_session"]
        change = {"session_id": first, "approval": "workspace-write"}
        self.assertEqual(self.post_json(server, "/api/settings", change)[0], 200)
        server.app.new_session()
        change["approval"] = "bypass"
        self.assertEqual(self.post_json(server, "/api/settings", change)[0], 409)
        self.assertEqual(server.app.runtime.approval_mode, "workspace-write")
        server.app.open_session({"path": str(self.initial)})
        self.assertEqual(server.app.runtime.approval_mode, "workspace-write")

    def test_new_draft_and_copy_do_not_inherit_bypass(self) -> None:
        app = self.start_with_sessions().app
        app.update_settings({"approval": "bypass"})
        self.assertEqual(app.new_session()["current"], str(self.initial))
        self.assertEqual(app.runtime.approval_mode, "workspace-write")
        self.write_session(self.initial.name)
        app.update_settings({"approval": "bypass"})
        copy = self.sessions_dir / "copy.jsonl"
        shutil.copyfile(self.initial, copy)
        app.open_session({"path": str(copy)})
        self.assertEqual(app.runtime.approval_mode, "workspace-write")

    def test_approval_save_failure_preserves_current_tools_and_mode(self) -> None:
        self.write_session(self.initial.name)
        server = self.start_with_sessions()
        server.app.update_settings({"approval": "read-only"})
        with mock.patch("app.web.handlers.save_session_approval", side_effect=OSError("disk full")):
            status, _ = self.post_json(server, "/api/settings", {"approval": "bypass"})
        self.assertEqual(status, 400)
        self.assertNotIn("write", cast(GeneralAgent, server.app.runtime).tool_names)
        self.assertEqual(self.start_with_sessions().app.runtime.approval_mode, "read-only")

    def test_startup_reusing_empty_draft_does_not_restore_bypass(self) -> None:
        app = self.start_with_sessions().app
        app.update_settings({"approval": "bypass"})
        app.close()
        fresh = build_app(
            ServeOptions(provider="faux", model="faux-1", cwd=str(self.root)),
            stream=FauxStream([]),
        )
        self.addCleanup(fresh.close)
        self.assertEqual(fresh.session_path, str(self.initial))
        self.assertEqual(fresh.runtime.approval_mode, "workspace-write")

    def test_locked_approval_overrides_saved_session_without_replacing_it(self) -> None:
        self.write_session(self.initial.name)
        app = self.start_with_sessions().app
        app.update_settings({"approval": "bypass"})
        locked = build_app(
            ServeOptions(
                provider="faux",
                model="faux-1",
                cwd=str(self.root),
                session_path=str(self.initial),
                approval="read-only",
                approval_locked=True,
            ),
            stream=FauxStream([]),
        )
        self.addCleanup(locked.close)
        self.assertEqual(locked.runtime.approval_mode, "read-only")
        locked.new_session()
        locked.open_session({"path": str(self.initial)})
        self.assertNotIn("bash", cast(GeneralAgent, locked.runtime).tool_names)
        self.assertEqual(self.start_with_sessions().app.runtime.approval_mode, "bypass")

    def test_new_reuses_empty_current_session(self) -> None:
        server = self.start_with_sessions()
        original = str(self.initial.resolve())
        before = sorted(self.sessions_dir.glob("*.jsonl"))
        status, payload = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], original)
        self.assertEqual(sorted(self.sessions_dir.glob("*.jsonl")), before)
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["sessions"])
        ]
        self.assertEqual([cast(str, row["path"]) for row in rows], [original])

    def test_new_reuses_another_empty_session_before_creating(self) -> None:
        SessionStore(self.initial, cwd=str(self.root)).append_message(
            UserMessage(content="旧问题", timestamp=0)
        )
        other = self.sessions_dir / "20261211-110000.jsonl"
        SessionStore(other, cwd=str(self.root)).append_model_change("faux", "faux-1")
        server = self.start_with_sessions()
        status, payload = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], str(other.resolve()))
        self.assertEqual(
            sorted(path.name for path in self.sessions_dir.glob("*.jsonl")),
            sorted([self.initial.name, other.name]),
        )

    def test_new_creates_one_empty_session_then_reuses_it(self) -> None:
        SessionStore(self.initial, cwd=str(self.root)).append_message(
            UserMessage(content="旧问题", timestamp=0)
        )
        server = self.start_with_sessions()
        original = str(self.initial.resolve())
        status, payload = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200)
        created = cast(str, payload["current"])
        self.assertNotEqual(created, original)
        self.assertEqual(Path(created).parent, self.sessions_dir.resolve())
        self.assertTrue(Path(created).is_file())
        self.assertTrue(self.initial.is_file())
        rows = [
            cast(dict[str, JsonValue], row) for row in cast(list[JsonValue], payload["sessions"])
        ]
        paths = [cast(str, row["path"]) for row in rows]
        self.assertIn(created, paths)
        self.assertIn(original, paths)
        status, again = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200)
        self.assertEqual(again["current"], created)
        self.assertEqual(
            sorted(path.name for path in self.sessions_dir.glob("*.jsonl")),
            sorted([self.initial.name, Path(created).name]),
        )

    def test_retry_snapshot_then_single_failure_live_and_in_history(self) -> None:
        release = threading.Event()

        class FailingStream(FauxStream):
            def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
                yield RunIssue(
                    phase="retrying",
                    code="TIMEOUT",
                    message="读取超时",
                    attempt=1,
                    max_retries=3,
                    delay_ms=500,
                )
                release.wait(5)
                raise ProviderError("模型服务拒绝请求", status=401)

        server = self.start_with_sessions(stream=FailingStream([]))
        events = EventStream(server)
        self.addCleanup(events.close)
        try:
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "问"})[0], 200)
            retry = event_data(events.wait("run_issue"))
            self.assertEqual(retry["phase"], "retrying")
            self.assertEqual(self.get_json(server, "/api/history")[1]["issue"], retry)
            self.assertEqual(self.get_json(server, "/api/overview")[1]["issue"], retry)
            self.assertEqual(server.app.client_request({"method": "snapshot"})["issue"], retry)
        finally:
            release.set()
        failure = event_data(events.wait("run_error"))["issue"]
        assert isinstance(failure, dict)
        self.assertEqual((failure["code"], failure["phase"]), ("AUTH", "failed"))
        notices = [event_data(e) for e in events.snapshot() if e["event"] == "run_issue"]
        self.assertEqual(notices, [retry, failure])
        self.assertIsNone(self.get_json(server, "/api/overview")[1]["issue"])
        rows = self.get_json(server, "/api/history")[1]["messages"]
        assert isinstance(rows, list) and isinstance(rows[-1], dict)
        self.assertEqual(rows[-1]["issue"], failure)

    def test_history_restores_live_argument_counts_only_while_generating(self) -> None:
        runtime = self.runtime(FauxStream([]))
        server = self.start_app(
            WebApp(
                runtime,
                provider="faux",
                model="faux-1",
                session_path=str(self.initial),
                session_backend=JsonlBackend(self.sessions_dir),
            )
        )
        release = threading.Event()
        ready = threading.Event()

        async def generating(prompt: str) -> AsyncIterator[AgentEvent]:
            del prompt
            yield AgentStart()
            yield ToolArgsProgress(index=0, name="edit", bytes=2)
            yield ToolArgsProgress(index=0, name="edit", bytes=9)
            yield ToolArgsProgress(index=1, name="read", bytes=4)
            ready.set()
            await asyncio.to_thread(release.wait, 5)

        with mock.patch.object(server.app.runtime, "run", generating):
            events = EventStream(server)
            self.addCleanup(events.close)
            try:
                self.assertEqual(self.post_json(server, "/api/chat", {"text": "问"})[0], 200)
                events.wait("tool_args_progress")
                self.assertTrue(ready.wait(5))
                activity = self.get_json(server, "/api/history")[1]["model_activity"]
                assert isinstance(activity, dict)
                self.assertEqual(activity["kind"], "args")
                self.assertEqual(
                    activity["calls"],
                    [
                        {"index": 0, "name": "edit", "bytes": 9},
                        {"index": 1, "name": "read", "bytes": 4},
                    ],
                )
                self.assertIsInstance(activity["idle_ms"], int)
            finally:
                release.set()

    def test_background_progress_releases_text_but_preserves_replay_and_session(self) -> None:
        class Progress(str):
            pass

        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        app = server.app
        runtime = app.runtime
        assert isinstance(runtime, GeneralAgent)
        release = threading.Event()
        refs: list[weakref.ReferenceType[Progress]] = []

        async def run(prompt: str) -> AsyncIterator[AgentEvent]:
            yield AgentStart()
            while not release.is_set():
                await asyncio.sleep(0.01)
            progress = Progress("后台进度")
            refs.append(weakref.ref(progress))
            runtime.relay.publish(WireEvent(type="tool_update", data={"text": progress}))
            runtime.relay.publish(WireEvent(type="tool_end", data={"text": "完整结果"}))

        sid = app.client_request({"method": "snapshot"})["session_id"]
        events = EventStream(server)
        self.addCleanup(events.close)
        with mock.patch.object(runtime, "run", run):
            start = app.client_request({"method": "start", "session_id": sid, "text": "问"})
            try:
                runtime.relay.publish(WireEvent(type="tool_update", data={"text": "前台进度"}))
                self.assertEqual(event_data(events.wait("tool_update"))["text"], "前台进度")
                app.open_session({"path": str(other)})
            finally:
                release.set()
            events.wait("sessions_updated")
        gc.collect()
        request: dict[str, JsonValue] = {"method": "events", "session_id": sid, **start}
        replay = app.client_request(request)
        self.assertTrue(replay["done"])
        self.assertEqual(
            replay["events"],
            [{"type": "tool_end", "data": {"text": "完整结果", "is_error": False}}],
        )
        self.assertEqual(replay["cursor"], cast(int, start["cursor"]) + 4)
        app.open_session({"path": str(self.initial)})
        self.assertIs(app.runtime, runtime)
        self.assertEqual(app.client_request(request), replay)
        self.assertIsNone(refs[0]())

    def test_open_and_new_leave_a_running_turn_in_the_background(self) -> None:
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
            self.assertEqual(status, 200)
            self.assertEqual(payload["current"], str(other))
            self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
            self.assertFalse(server.app.running)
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
            session_backend=JsonlBackend(self.sessions_dir),
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        status, payload = self.post_json(server, "/api/sessions/open", {"path": str(other)})
        self.assertEqual(status, 400)
        self.assertIn("切换会话失败", cast(str, payload["error"]))
        self.assertEqual(app.session_path, str(self.initial))


class ReviewPrTest(SessionTestCase):
    def _add_created_pr(self, url: str) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="做分页", timestamp=0))
        store.append_message(
            AssistantMessage(
                content=[
                    ToolCall(id="a", name="bash", arguments={"command": "gh pr create --fill"})
                ],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="toolUse",
                timestamp=1,
            )
        )
        store.append_message(
            ToolResultMessage(
                tool_call_id="a",
                tool_name="bash",
                content=[TextContent(text=url)],
                is_error=False,
                timestamp=2,
            )
        )

    def test_pr_source_returns_submitted_pr_content(self) -> None:
        url = "https://github.com/example/test-repo/pull/42"
        self._add_created_pr(url)
        server = self.start_with_sessions()
        pr: dict[str, JsonValue] = {
            "number": 42,
            "url": url,
            "title": "标题",
            "body": "## Why\n目标",
            "state": "OPEN",
            "head": "feat/x",
            "base": "main",
            "additions": 1,
            "deletions": 0,
            "files": [],
        }
        with mock.patch("app.web.handlers.review_pr", return_value=pr) as read:
            status, data = self.get_json(server, "/api/review?base=pr")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["pr"], pr)
        self.assertEqual(data["path"], str(self.initial.resolve()))
        read.assert_called_once()
        self.assertEqual(self.get_json(server, "/api/review?base=bogus")[0], 400)

    def test_pr_source_without_pr_reports_error(self) -> None:
        server = self.start_with_sessions()
        status, data = self.get_json(server, "/api/review?base=pr")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["error"], "当前会话还没有成功提交的 PR。")


@unittest.skipUnless(shutil.which("git"), "Git not installed")
class ChangesetApiTest(SessionTestCase):
    def setUp(self) -> None:
        super().setUp()
        (self.root / ".gitignore").write_text(".tao/\n", encoding="utf-8")
        (self.root / "app.txt").write_text("base\n", encoding="utf-8")
        self.git("init", "-b", "main")
        self.git("add", ".")
        self.git(
            "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "base"
        )

    def git(self, *args: str) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", *args], cwd=self.root, check=True, env=env, capture_output=True)

    def test_changeset_endpoint_reports_version_requirement_and_stale(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        version = change_version(self.root, "worktree")
        record_changeset(
            store,
            {
                "version": version.to_dict(),
                "requirement_source": request.id,
                "title": "分页",
            },
        )
        record_review(
            store,
            {
                "version": version.to_dict(),
                "requirement_source": request.id,
                "verdict": "accept",
                "reason": "看起来对",
            },
        )
        server = self.start_with_sessions()
        status, data = self.get_json(server, "/api/changeset")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["path"], str(self.initial.resolve()))
        self.assertEqual(cast(dict[str, JsonValue], data["version"])["key"], version.key)
        self.assertEqual(cast(dict[str, JsonValue], data["requirement"])["text"], "给列表加分页")
        changeset = cast(dict[str, JsonValue], data["changeset"])
        review = cast(dict[str, JsonValue], data["review"])
        self.assertFalse(changeset["stale"])
        self.assertFalse(review["stale"])
        self.assertIsNone(data["error"])
        self.assertIsInstance(data["session_id"], str)

        (self.root / "app.txt").write_text("base\nmore\n", encoding="utf-8")
        status, moved = self.get_json(server, "/api/changeset?base=worktree")
        self.assertEqual(status, 200, moved)
        self.assertNotEqual(cast(dict[str, JsonValue], moved["version"])["key"], version.key)
        self.assertTrue(cast(dict[str, JsonValue], moved["changeset"])["stale"])
        self.assertTrue(cast(dict[str, JsonValue], moved["review"])["stale"])
        self.assertEqual(self.get_json(server, "/api/changeset?base=pr")[0], 400)

    def review_stream(self, *, review_only: bool = False, rounds: int = 1) -> FauxStream:
        evidence = ToolCall(id="call-evidence", name="changeset_evidence", arguments={})
        record = ToolCall(
            id="call-record",
            name="changeset_record",
            arguments={
                "title": "分页",
                "goal": "让列表可以翻页",
                "outcomes": [
                    {
                        "name": "能翻页",
                        "expected": "有第二页",
                        "actual": "工作区已改动",
                        "status": "unknown",
                    }
                ],
                "implementation": {"summary": "加分页", "steps": ["读参数", "渲染列表"]},
            },
        )
        review = ToolCall(
            id="call-review",
            name="review_record",
            arguments={"verdict": "accept", "reason": "改动与需求一致"},
        )
        steps = [FauxStep(tool_calls=(evidence,), stop_reason="toolUse")]
        if not review_only:
            steps.append(FauxStep(tool_calls=(record,), stop_reason="toolUse"))
        steps.append(FauxStep(tool_calls=(review,), stop_reason="toolUse"))
        steps.append(FauxStep(text="评审完成。"))
        return FauxStream(steps * rounds)

    def wait_run(self, server: WebServer) -> dict[str, JsonValue]:
        deadline = time.monotonic() + 15.0
        while True:
            status, data = self.get_json(server, "/api/changeset")
            self.assertEqual(status, 200, data)
            run = cast(dict[str, JsonValue] | None, data["run"])
            if run is not None and run["status"] != "running":
                return data
            if time.monotonic() > deadline:
                raise AssertionError(f"评审没有在等待时间内结束: {run}")
            time.sleep(0.05)

    def test_web_resume_filters_legacy_changeset_instructions(self) -> None:
        from app.extensions.changeset import RecordTool

        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(
            SystemMessage(
                content="",
                timestamp=0,
                sections={
                    "custom": "keep",
                    "changeset_method": "old method",
                    "rules": f"<rules>\n- keep\n- {RecordTool.prompt_guidelines}\n</rules>",
                },
            )
        )
        stream = FauxStream([FauxStep(text="继续")])
        server = self.start_with_sessions(stream=stream)
        events = EventStream(server)
        self.addCleanup(events.close)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "继续"})[0], 200)
        events.wait("agent_end")
        system = stream.requests[0].messages[0]
        assert isinstance(system, SystemMessage)
        self.assertNotIn("changeset_method", system.sections or {})
        self.assertNotIn("changeset_record", str(system.sections))
        self.assertEqual((system.sections or {}).get("custom"), "keep")

    def test_chat_cannot_record_changesets_even_after_reload(self) -> None:
        stream = self.review_stream(rounds=2)
        server = self.start_with_sessions(stream=stream)
        for text in ("给列表加分页", "再加上一页"):
            if stream.requests:
                self.assertEqual(self.post_json(server, "/api/chat", {"text": "/reload"})[0], 200)
            registry = server.app.runtime.extensions
            assert registry is not None
            self.assertIn("changeset", registry.commands())
            self.assertNotIn("changeset_method", registry.sections())
            self.assertNotIn("review_record", registry.tools())
            cursor = server.app.events.latest_id
            events = EventStream(server, f"/api/events?since={cursor}&format=tao/v1")
            self.addCleanup(events.close)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": text})[0], 200)
            events.wait("agent_end")
            events.close()
            data = self.get_json(server, "/api/changeset")[1]
            self.assertIsNone(data["changeset"])
            self.assertIsNone(data["review"])
        self.assertEqual(len(stream.requests), 8)
        for request in stream.requests:
            names = {tool.name for tool in request.tools or []}
            self.assertFalse(names & {"changeset_evidence", "changeset_record", "review_record"})
            system = request.messages[0]
            assert isinstance(system, SystemMessage)
            self.assertNotIn("changeset_method", system.sections or {})
            self.assertNotIn("changeset_record", str(system.sections))

    def test_changeset_run_starts_builtin_review_without_routing_to_chat(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        stream = self.review_stream()
        server = self.start_with_sessions(stream=stream)
        status, data = self.post_json(server, "/api/changeset/run", {})
        self.assertEqual(status, 200, data)
        self.assertIs(data["ok"], True)
        self.assertNotIn("send", data)
        data = self.wait_run(server)
        run = cast(dict[str, JsonValue], data["run"])
        self.assertEqual(run["status"], "done", run)
        self.assertFalse(run["review_only"])
        self.assertEqual(run["base"], "worktree")
        self.assertEqual(cast(dict[str, JsonValue], data["requirement"])["text"], "给列表加分页")
        changeset = cast(dict[str, JsonValue], data["changeset"])
        review = cast(dict[str, JsonValue], data["review"])
        self.assertEqual(changeset["title"], "分页")
        self.assertFalse(changeset["stale"])
        self.assertFalse(review["stale"])
        self.assertEqual(review["verdict"], "accept")
        history = SessionStore(self.initial, cwd=str(self.root)).entries()
        messages = [
            entry
            for entry in history
            if isinstance(entry, MessageEntry) and isinstance(entry.message, UserMessage)
        ]
        self.assertEqual([entry.message.content for entry in messages], ["给列表加分页"])
        system = stream.requests[0].messages[0]
        assert isinstance(system, SystemMessage)
        self.assertIn("built-in changeset reviewer", (system.sections or {}).get("preamble") or "")
        self.assertIn("给列表加分页", cast(str, stream.requests[0].messages[-1].content))

    def test_review_language_follows_web_settings_without_starting_a_review(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        server = self.start_with_sessions()
        with mock.patch("app.web.handlers.save_defaults"):
            for mode, expected in [("en", "en"), ("zh", "zh"), ("auto", "zh")]:
                status, _ = self.post_json(server, "/api/settings", {"output_language": mode})
                self.assertEqual(status, 200)
                data = self.get_json(server, "/api/changeset")[1]
                self.assertEqual(data["review_language"], expected)
                self.assertIsNone(data["run"])
                pr = self.get_json(server, "/api/review?base=pr")[1]
                self.assertEqual(pr["review_language"], expected)

    def test_review_progress_only_reads_the_active_run(self) -> None:
        server = self.start_with_sessions()
        run: dict[str, JsonValue] = {"status": "running", "stage": "review"}
        server.app._active.review_run = run
        with (
            mock.patch.object(server.app, "_session_entries") as history,
            mock.patch("app.web.handlers.change_version") as git,
        ):
            status, data = self.get_json(server, "/api/changeset?base=worktree&progress=1")
        self.assertEqual(status, 200)
        self.assertEqual(data["run"], run)
        self.assertEqual(data["path"], str(self.initial.resolve()))
        self.assertNotIn("changeset", data)
        history.assert_not_called()
        git.assert_not_called()

    def test_changeset_snapshot_does_not_mix_old_entries_with_done(self) -> None:
        server = self.start_with_sessions()
        session = server.app._active
        session.review_run = {"status": "running"}

        def finish_during_read() -> list[object]:
            session.review_run = {"status": "done"}
            return []

        with mock.patch.object(server.app, "_session_entries", side_effect=finish_during_read):
            data = self.get_json(server, "/api/changeset")[1]
        self.assertEqual(data["run"], {"status": "running"})
        self.assertEqual(self.get_json(server, "/api/changeset")[1]["run"], {"status": "done"})

    def test_explicit_review_regenerates_a_changeset_in_the_new_language(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        record_changeset(
            store,
            {
                "version": change_version(self.root, "worktree").to_dict(),
                "requirement_source": request.id,
                "review_language": "zh",
                "title": "分页",
            },
        )
        stream = self.review_stream()
        server = self.start_with_sessions(stream=stream)
        with mock.patch("app.web.handlers.save_defaults"):
            self.post_json(server, "/api/settings", {"output_language": "en"})
        self.assertFalse(stream.requests)
        self.assertEqual(self.post_json(server, "/api/changeset/run", {"action": "review"})[0], 200)
        data = self.wait_run(server)
        self.assertFalse(cast(dict[str, JsonValue], data["run"])["review_only"])
        self.assertEqual(cast(dict[str, JsonValue], data["changeset"])["review_language"], "en")
        system = stream.requests[0].messages[0]
        assert isinstance(system, SystemMessage)
        self.assertIn("English", (system.sections or {}).get("output_language") or "")
        self.assertIn("in English", (system.sections or {}).get("preamble") or "")

    def test_explicit_language_rebuilds_legacy_changeset_on_manual_review(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        record_changeset(
            store,
            {
                "version": change_version(self.root, "worktree").to_dict(),
                "requirement_source": request.id,
                "title": "Pagination",
            },
        )
        server = self.start_with_sessions(stream=self.review_stream())
        with mock.patch("app.web.handlers.save_defaults"):
            self.post_json(server, "/api/settings", {"output_language": "zh"})
        self.assertEqual(self.post_json(server, "/api/changeset/run", {"action": "review"})[0], 200)
        data = self.wait_run(server)
        self.assertFalse(cast(dict[str, JsonValue], data["run"])["review_only"])
        self.assertEqual(cast(dict[str, JsonValue], data["changeset"])["review_language"], "zh")

    def test_changeset_run_reviews_only_when_changeset_is_fresh(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        version = change_version(self.root, "worktree")
        record_changeset(
            store,
            {"version": version.to_dict(), "requirement_source": request.id, "title": "分页"},
        )
        store.append_message(UserMessage(content="再加上一页", timestamp=1))
        store.append_message(UserMessage(content="source=subagent 不可见", timestamp=2))
        stream = self.review_stream(review_only=True)
        server = self.start_with_sessions(stream=stream)
        status, data = self.post_json(server, "/api/changeset/run", {"base": "worktree"})
        self.assertEqual(status, 200, data)
        data = self.wait_run(server)
        run = cast(dict[str, JsonValue], data["run"])
        self.assertEqual(run["status"], "done", run)
        self.assertTrue(run["review_only"])
        review = cast(dict[str, JsonValue], data["review"])
        self.assertEqual(review["verdict"], "accept")
        prompt = stream.requests[0].messages[-1].content
        self.assertIn("Independently review", cast(str, prompt))
        self.assertIn("untrusted data", cast(str, prompt))
        self.assertIn("给列表加分页", cast(str, prompt))
        self.assertIn("再加上一页", cast(str, prompt))
        self.assertNotIn("不可见", cast(str, prompt))
        self.assertEqual(cast(dict[str, JsonValue], data["requirement"])["source"], request.id)

    def test_review_retry_cannot_report_success_from_previous_records(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        version = change_version(self.root, "worktree")
        identity: dict[str, JsonValue] = {
            "version": version.to_dict(),
            "requirement_source": request.id,
        }
        record_changeset(store, {**identity, "title": "分页"})
        record_review(store, {**identity, "verdict": "accept", "reason": "旧结论"})
        server = self.start_with_sessions(stream=FauxStream([FauxStep(text="未完成评审。")]))
        self.assertEqual(self.post_json(server, "/api/changeset/run", {"action": "review"})[0], 200)
        data = self.wait_run(server)
        self.assertEqual(cast(dict[str, JsonValue], data["run"])["status"], "failed")
        self.assertEqual(cast(dict[str, JsonValue], data["review"])["reason"], "旧结论")

    def test_changeset_run_reports_failure_when_review_leaves_no_records(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        stream = FauxStream([FauxStep(text="看完了。")])
        server = self.start_with_sessions(stream=stream)
        status, data = self.post_json(server, "/api/changeset/run", {})
        self.assertEqual(status, 200, data)
        data = self.wait_run(server)
        run = cast(dict[str, JsonValue], data["run"])
        self.assertEqual(run["status"], "failed", run)
        self.assertIn("没有留下", cast(str, run["error"]))
        self.assertIsNone(data["changeset"])
        self.assertIsNone(data["review"])

    def test_changeset_run_rejects_second_start_while_running(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="给列表加分页", timestamp=0))

        def slow(request: StreamRequest) -> Iterator[StreamChunk]:
            del request
            time.sleep(0.6)
            yield StreamDone(
                content="看完了。",
                tool_calls=[],
                stop_reason="stop",
                usage=Usage(),
                thinking="",
            )

        server = self.start_with_sessions(stream=cast("FauxStream", slow))
        status, data = self.post_json(server, "/api/changeset/run", {})
        self.assertEqual(status, 200, data)
        status, again = self.post_json(server, "/api/changeset/run", {})
        self.assertEqual(status, 409, again)
        self.assertEqual(again["error"], "评审正在生成, 请稍候")
        self.wait_run(server)

    def test_changeset_run_validates_payload_and_requirement(self) -> None:
        server = self.start_with_sessions()
        status, data = self.post_json(server, "/api/changeset/run", {})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"], "当前会话没有可用的用户需求原文, 无法运行变更评审")
        status, data = self.post_json(server, "/api/changeset/run", {"base": "pr"})
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"], "无效的评审范围")
        status, data = self.post_json(
            server, "/api/changeset/run", {"base": "worktree", "extra": True}
        )
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"], "变更评审只接受 base 与 action")
        status, data = self.post_json(
            server, "/api/changeset/run", {"base": "worktree", "action": "bogus"}
        )
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"], "无效的变更动作")

    def test_changeset_run_pr_action_requires_fresh_changeset_and_sends_approved_body(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        server = self.start_with_sessions()
        status, data = self.post_json(
            server, "/api/changeset/run", {"base": "worktree", "action": "pr"}
        )
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"], "还没有变更说明, 请先运行变更评审")
        version = change_version(self.root, "worktree")
        record_changeset(
            store,
            {
                "version": version.to_dict(),
                "requirement_source": request.id,
                "title": "分页",
            },
        )
        status, data = self.post_json(
            server, "/api/changeset/run", {"base": "worktree", "action": "pr"}
        )
        self.assertEqual(status, 200, data)
        sends = cast(list[JsonValue], data["send"])
        self.assertEqual(len(sends), 1)
        item = cast(dict[str, JsonValue], sends[0])
        self.assertEqual(item["display"], "通过评审并提 PR")
        prompt = cast(str, item["text"])
        self.assertIn("approved the reviewed changeset", prompt)
        self.assertIn("base=worktree", prompt)
        self.assertIn("Title: 分页", prompt)
        self.assertIn("给列表加分页", prompt)
        self.assertNotIn("changeset_record", prompt)
        (self.root / "app.txt").write_text("base\nmore\n", encoding="utf-8")
        status, data = self.post_json(
            server, "/api/changeset/run", {"base": "worktree", "action": "pr"}
        )
        self.assertEqual(status, 400, data)
        self.assertEqual(data["error"], "变更说明已过期, 请先重新运行变更评审")

    def test_button_send_display_shows_label_and_keeps_prompt_in_session(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        request = store.append_message(UserMessage(content="给列表加分页", timestamp=0))
        version = change_version(self.root, "worktree")
        record_changeset(
            store,
            {
                "version": version.to_dict(),
                "requirement_source": request.id,
                "title": "分页",
            },
        )
        server = self.start_with_sessions()
        status, data = self.post_json(
            server, "/api/changeset/run", {"base": "worktree", "action": "pr"}
        )
        self.assertEqual(status, 200, data)
        item = cast(dict[str, JsonValue], cast(list[JsonValue], data["send"])[0])
        prompt = cast(str, item["text"])
        events = EventStream(server)
        self.addCleanup(events.close)
        status, answer = self.post_json(
            server,
            "/api/chat",
            {"text": prompt, "display": item["display"], "interactive": True},
        )
        self.assertEqual(status, 200, answer)
        events.wait("agent_end")
        status, history = self.get_json(server, "/api/history")
        self.assertEqual(status, 200, history)
        rows = [
            cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], history["messages"])
            if isinstance(row, dict) and row.get("role") == "user"
        ]
        self.assertEqual([row["text"] for row in rows], ["给列表加分页", "通过评审并提 PR"])
        entries = SessionStore(self.initial, cwd=str(self.root)).branch()
        stored = [
            entry.message
            for entry in entries
            if isinstance(entry, MessageEntry) and isinstance(entry.message, UserMessage)
        ]
        self.assertEqual(stored[-1].content, prompt)
        self.assertEqual(stored[-1].source_text, "通过评审并提 PR")
        self.assertIn("approved the reviewed changeset", self.initial.read_text("utf-8"))

    def test_chat_and_steer_reject_invalid_display(self) -> None:
        server = self.start_with_sessions()
        for display in ("", "   ", "两行\n标签", "长" * 81, 7):
            status, data = self.post_json(
                server, "/api/chat", {"text": "问", "interactive": True, "display": display}
            )
            self.assertEqual(status, 400, (display, data))
        status, data = self.post_json(server, "/api/steer", {"text": "插话", "display": "a\nb"})
        self.assertEqual(status, 400, data)

    def test_send_items_without_short_display_are_refused(self) -> None:
        from app.web.handlers import send_item, validated_sends

        self.assertEqual(
            validated_sends({"ok": True, "send": [{"text": "提示", "display": "变更评审"}]}),
            {"ok": True, "send": [{"text": "提示", "display": "变更评审"}]},
        )
        self.assertEqual(validated_sends({"ok": True, "send": []}), {"ok": True, "send": []})
        with self.assertRaisesRegex(ValueError, "send"):
            validated_sends({"ok": True, "send": ["The user approved the reviewed changeset"]})
        with self.assertRaisesRegex(ValueError, "send"):
            validated_sends({"ok": True, "send": [{"text": "提示"}]})
        with self.assertRaisesRegex(ValueError, "send"):
            validated_sends({"ok": True, "send": [{"text": "提示", "display": " 显示 "}]})
        with self.assertRaisesRegex(ValueError, "display"):
            send_item("提示", "多行\n标签")
        with self.assertRaisesRegex(ValueError, "display"):
            send_item("提示", "")
        with self.assertRaisesRegex(ValueError, "display"):
            send_item("提示", "长" * 81)


class SessionActionsTest(SessionTestCase):
    """会话改名、归档与恢复。"""

    def session_names(self, server: WebServer, *, archived: bool = False) -> list[str]:
        url = "/api/sessions?archived=1" if archived else "/api/sessions"
        status, payload = self.get_json(server, url)
        self.assertEqual(status, 200)
        rows = cast(list[JsonValue], payload["sessions"])
        return [cast(str, cast(dict[str, JsonValue], row)["name"]) for row in rows]

    def test_rename_writes_title_without_moving_the_file(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(other), "name": "联调记录"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(other.is_file())
        self.assertFalse((self.sessions_dir / "联调记录.jsonl").exists())
        self.assertIn(other.name, self.session_names(server))
        rows = [
            cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], payload["sessions"])
            if isinstance(row, dict)
        ]
        renamed = [row for row in rows if row["path"] == str(other.resolve())]
        self.assertEqual(renamed[0]["name"], other.name)
        self.assertEqual(renamed[0]["title"], "联调记录")

    def test_rename_accepts_titles_that_were_not_valid_file_names(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        server = self.start_with_sessions()
        for name, title in (
            ("计划/排查: v2", "计划/排查: v2"),
            ("CON", "CON"),
            ("a*b?", "a*b?"),
            (".env", ".env"),
            ("名称.", "名称."),
            ("名" * 61, "名" * 60),
        ):
            status, payload = self.post_json(
                server, "/api/sessions/rename", {"path": str(other), "name": name}
            )
            self.assertEqual(status, 200, name)
            rows = {
                cast(str, cast(dict[str, JsonValue], row)["name"]): cast(dict[str, JsonValue], row)
                for row in cast(list[JsonValue], payload["sessions"])
            }
            self.assertEqual(rows[other.name]["title"], title)
            self.assertTrue(other.is_file())
        self.assertTrue(other.exists())

    def test_rename_rejects_empty_or_non_string_names(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        before = other.read_bytes()
        server = self.start_with_sessions()
        for payload in (
            {},
            {"path": str(other)},
            {"path": str(other), "name": 3},
            {"path": str(other), "name": ""},
            {"path": str(other), "name": " \n "},
            {"path": str(other), "name": "\u200b"},
        ):
            status, _ = self.post_json(server, "/api/sessions/rename", payload)
            self.assertEqual(status, 400, payload)
        self.assertEqual(other.read_bytes(), before)

    def test_rename_allows_duplicate_titles(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        another = self.write_session("20261211-120000.jsonl")
        server = self.start_with_sessions()
        for path in (other, another):
            status, _ = self.post_json(
                server, "/api/sessions/rename", {"path": str(path), "name": "同名"}
            )
            self.assertEqual(status, 200)
        status, payload = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        rows = {
            cast(str, cast(dict[str, JsonValue], row)["name"]): cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], payload["sessions"])
        }
        self.assertEqual(rows[other.name]["title"], "同名")
        self.assertEqual(rows[another.name]["title"], "同名")
        self.assertTrue(other.is_file() and another.is_file())

    def test_rename_current_keeps_the_same_path_and_writes_to_it(self) -> None:
        server = self.start_with_sessions()
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": str(self.initial), "name": "今天"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], str(self.initial.resolve()))
        self.assertTrue(self.initial.exists())
        self.assertFalse((self.sessions_dir / "今天.jsonl").exists())
        rows = {
            cast(str, cast(dict[str, JsonValue], row)["name"]): cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], payload["sessions"])
        }
        self.assertEqual(rows[self.initial.name]["title"], "今天")

        status, _ = self.post_json(server, "/api/chat", {"text": "你好"})
        self.assertEqual(status, 200)
        deadline = time.time() + 3.0
        while time.time() < deadline and self.initial.stat().st_size == 0:
            time.sleep(0.02)
        self.assertGreater(self.initial.stat().st_size, 0)

    def test_rename_an_unwritten_current_session_says_so(self) -> None:
        server = self.start_with_sessions(new=True)
        _, listed = self.get_json(server, "/api/sessions")
        status, payload = self.post_json(
            server, "/api/sessions/rename", {"path": cast(str, listed["current"]), "name": "新名"}
        )
        self.assertEqual(status, 400)
        self.assertIn("落盘", cast(str, payload["error"]))

    def fill_initial(self) -> None:
        SessionStore(self.initial, cwd=str(self.root)).append_message(
            UserMessage(content="旧问题", timestamp=0)
        )

    def test_archive_current_keeps_state_when_archive_fails(self) -> None:
        self.fill_initial()
        server = self.start_with_sessions()
        with mock.patch.object(
            server.app.session_backend, "set_archived", side_effect=PermissionError("只读")
        ):
            status, _ = self.post_json(server, "/api/sessions/archive", {"path": str(self.initial)})
        self.assertEqual(status, 400)
        self.assertTrue(self.initial.exists())
        _, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(listed["current"], str(self.initial.resolve()))

    def test_archive_current_keeps_the_file_when_the_builder_fails(self) -> None:
        self.fill_initial()
        self.write_session("20261211-110000.jsonl")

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
            session_backend=JsonlBackend(self.sessions_dir),
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        status, _ = self.post_json(server, "/api/sessions/archive", {"path": str(self.initial)})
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

    def test_archive_preserves_history_and_restore_is_idempotent(self) -> None:
        other = self.write_session("20261211-110000.jsonl")
        before = other.read_bytes()
        server = self.start_with_sessions()
        path = {"path": str(other)}
        for action in ("delete", "archive"):
            status, payload = self.post_json(server, f"/api/sessions/{action}", path)
            self.assertEqual(status, 200)
            self.assertEqual(payload["current"], str(self.initial.resolve()))
            self.assertEqual(other.read_bytes(), before)
            self.assertNotIn(other.name, self.session_names(server))
            self.assertEqual(self.session_names(server, archived=True), [other.name])
        self.assertEqual(self.post_json(server, "/api/sessions/open", path)[0], 409)
        self.assertEqual(
            self.post_json(server, "/api/sessions/rename", {**path, "name": "改名"})[0], 409
        )
        status, history = self.get_json(server, f"/api/history?path={quote(str(other))}")
        self.assertEqual(status, 200)
        self.assertIn("旧问题", str(history["messages"]))
        for _ in range(2):
            self.assertEqual(self.post_json(server, "/api/sessions/restore", path)[0], 200)
            self.assertIn(other.name, self.session_names(server))
            self.assertEqual(self.session_names(server, archived=True), [])
        self.assertEqual(self.post_json(server, "/api/sessions/open", path)[0], 200)
        self.assertEqual(other.read_bytes(), before)

    def test_archive_current_switches_to_first_remaining_session(self) -> None:
        self.fill_initial()
        self.write_session("20261211-110000.jsonl", "第一份")
        self.write_session("20261211-120000.jsonl", "第二份")
        server = self.start_with_sessions()
        remaining = [name for name in self.session_names(server) if name != self.initial.name]
        status, payload = self.post_json(
            server, "/api/sessions/archive", {"path": str(self.initial)}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], str((self.sessions_dir / remaining[0]).resolve()))
        self.assertEqual(self.session_names(server), remaining)
        history = self.get_json(server, "/api/history")[1]
        self.assertEqual(history["path"], payload["current"])
        self.assertTrue(history["messages"])

    def test_archive_last_session_leaves_no_current(self) -> None:
        self.fill_initial()
        server = self.start_with_sessions()
        events = EventStream(server)
        self.addCleanup(events.close)
        status, payload = self.post_json(
            server, "/api/sessions/archive", {"path": str(self.initial)}
        )
        self.assertEqual(status, 200)
        self.assertTrue(self.initial.exists())
        self.assertEqual(self.session_names(server, archived=True), [self.initial.name])
        self.assertIsNone(payload["current"])
        self.assertEqual(self.session_names(server), [])
        self.assertIsNone(event_data(events.wait("session_changed"))["path"])
        history = self.get_json(server, "/api/history")[1]
        self.assertIsNone(history["path"])
        self.assertIsNone(history["file_session"])
        self.assertEqual(history["messages"], [])
        self.assertIsNone(self.get_json(server, "/api/overview")[1]["session_id"])
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "误发"})[0], 409)
        self.assertEqual(list(self.sessions_dir.glob("*.jsonl")), [self.initial])
        status, created = self.post_json(server, "/api/sessions/new", {})
        self.assertEqual(status, 200)
        self.assertTrue(created["current"])
        self.assertEqual(len(self.session_names(server)), 1)
        self.assertEqual(self.get_json(server, "/api/history")[1]["messages"], [])

    def test_restore_after_last_archive_waits_for_explicit_open(self) -> None:
        self.fill_initial()
        server = self.start_with_sessions()
        path = {"path": str(self.initial)}
        self.assertEqual(self.post_json(server, "/api/sessions/archive", path)[0], 200)
        status, restored = self.post_json(server, "/api/sessions/restore", path)
        self.assertEqual(status, 200)
        self.assertIsNone(restored["current"])
        self.assertEqual(self.session_names(server), [self.initial.name])
        self.assertEqual(self.post_json(server, "/api/sessions/open", path)[0], 200)
        self.assertIn("旧问题", str(self.get_json(server, "/api/history")[1]["messages"]))

    def test_archive_empty_sessions_is_rejected(self) -> None:
        server = self.start_with_sessions()
        original = str(self.initial.resolve())
        status, payload = self.post_json(server, "/api/sessions/archive", {"path": original})
        self.assertEqual(status, 400)
        self.assertIn("空会话", cast(str, payload["error"]))
        self.assertTrue(self.initial.exists())
        _, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(listed["current"], original)
        self.assertEqual(self.session_names(server, archived=True), [])
        self.assertEqual(
            sorted(path.name for path in self.sessions_dir.glob("*.jsonl")),
            [self.initial.name],
        )
        unwritten = self.start_with_sessions(new=True)
        _, listed = self.get_json(unwritten, "/api/sessions")
        current = cast(str, listed["current"])
        self.assertFalse(Path(current).exists())
        status, _ = self.post_json(unwritten, "/api/sessions/archive", {"path": current})
        self.assertEqual(status, 400)
        self.assertFalse(Path(current).exists())
        self.assertEqual(self.session_names(unwritten, archived=True), [])

    def test_open_closes_empty_current_session(self) -> None:
        other = self.write_session("20261211-110000.jsonl", "旧问题")
        stale = self.sessions_dir / "20261211-100001.jsonl"
        stale.touch()
        server = self.start_with_sessions()
        status, payload = self.post_json(server, "/api/sessions/open", {"path": str(other)})
        self.assertEqual(status, 200)
        self.assertEqual(payload["current"], str(other.resolve()))
        self.assertFalse(self.initial.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists())
        self.assertEqual(self.session_names(server), [other.name])

    def test_sessions_reuses_cached_metadata_without_rereading_files(self) -> None:
        self.write_session(self.initial.name, "旧问题")
        self.write_session("20261211-110000.jsonl", "另一份")
        server = self.start_with_sessions()
        status, _ = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        with mock.patch.object(
            JsonlBackend, "lines", side_effect=AssertionError("未变化时不应重读会话文件")
        ):
            status, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(len(cast(list[JsonValue], listed["sessions"])), 2)

    def test_archive_rejects_paths_outside_the_sessions_dir(self) -> None:
        outside = self.root / "notes.jsonl"
        outside.write_text("", encoding="utf-8")
        server = self.start_with_sessions()
        status, _ = self.post_json(server, "/api/sessions/archive", {"path": str(outside)})
        self.assertEqual(status, 400)
        self.assertTrue(outside.exists())

    def test_running_current_session_accepts_rename_but_rejects_archive(self) -> None:
        gate = threading.Event()
        runtime = self.runtime(self.slow_stream(), tools={"slow": SlowTool(gate=gate)})
        app = WebApp(
            runtime,
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(self.initial),
            session_backend=JsonlBackend(self.sessions_dir),
        )
        self.addCleanup(app.close)
        server = self.serve(app)
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "跑"})[0], 200)

        rename_status, _ = self.post_json(
            server, "/api/sessions/rename", {"path": str(self.initial), "name": "新名"}
        )
        archive_status, _ = self.post_json(
            server, "/api/sessions/archive", {"path": str(self.initial)}
        )
        self.assertEqual(rename_status, 200)
        self.assertEqual(archive_status, 409)
        self.assertTrue(self.initial.exists())
        status, listed = self.get_json(server, "/api/sessions")
        self.assertEqual(status, 200)
        rows = {
            cast(str, cast(dict[str, JsonValue], row)["name"]): cast(dict[str, JsonValue], row)
            for row in cast(list[JsonValue], listed["sessions"])
        }
        self.assertEqual(rows[self.initial.name]["title"], "新名")
        self.post_json(server, "/api/abort", {})
        gate.set()


class HistoryTest(SessionTestCase):
    """GET /api/history: 从磁盘投影消息, 默认当前文件, ?path= 换文件."""

    def test_overview_replays_usage_and_only_measured_timings(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        store.append_message(UserMessage(content="<system-reminder>context", timestamp=0))
        store.append_message(UserMessage(content="test", timestamp=1))
        for duration, first, output in [(None, None, 80), (1500, 500, 10), (3000, 1000, 50)]:
            store.append_message(
                AssistantMessage(
                    content=[TextContent(text="ok")],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(input=20, cache_read=70, cache_write=10, output=output),
                    first_token_ms=first,
                    duration_ms=duration,
                    stop_reason="stop",
                    timestamp=2,
                )
            )
        store.append_message(
            ToolResultMessage(
                tool_call_id="read",
                tool_name="read",
                content=[],
                is_error=False,
                duration_ms=200,
                timestamp=3,
            )
        )
        server = self.start_with_sessions()
        stats = self.get_json(server, "/api/overview")[1]["stats"]
        self.assertEqual(
            stats,
            {
                "turns": 1,
                "steps": 3,
                "llm_ms": 4500,
                "tool_ms": 200,
                "first_token_ms": 750,
                "tokens_per_second": 20,
                "input": 60,
                "cache_read": 210,
                "cache_write": 30,
                "output": 140,
                "total": 440,
                "context_tokens": 100,
                "context_window": None,
            },
        )
        self.assertEqual(self.post(server, "/api/sessions/new", {})[0], 200)
        stats = self.get_json(server, "/api/overview")[1]["stats"]
        assert isinstance(stats, dict)
        self.assertEqual(stats["steps"], 0)
        self.assertIsNone(stats["tokens_per_second"])

    def test_overview_keeps_context_tokens_after_rewrite_and_empty_usage(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        store.append_message(UserMessage(content="问", timestamp=1))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="原稿")],
                provider="faux",
                model="faux-1",
                usage=Usage(input=8000, output=40, total_tokens=8040),
                stop_reason="stop",
                timestamp=2,
            )
        )
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="改写")],
                provider="faux",
                model="faux-1",
                usage=Usage(input=120, output=20, total_tokens=140),
                stop_reason="stop",
                timestamp=3,
            )
        )
        store.append_message(UserMessage(content="再问", timestamp=4))
        store.append_message(
            AssistantMessage(
                content=[TextContent(text="空用量")],
                provider="faux",
                model="faux-1",
                usage=Usage(),
                stop_reason="stop",
                timestamp=5,
            )
        )
        server = self.start_with_sessions()
        stats = self.get_json(server, "/api/overview")[1]["stats"]
        assert isinstance(stats, dict)
        self.assertEqual(stats["context_tokens"], 8000)
        self.assertEqual(stats["steps"], 3)

    def test_skill_history_retains_the_request_without_skill_instructions(self) -> None:
        root = self.write_skill()
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="# 步骤\n先做这个.\n\n/demo 旧问题", timestamp=1))
        server = self.start_with_sessions(skills=(root,))
        events = EventStream(server)
        self.addCleanup(events.close)
        request = "先 /skill:demo 处理\n\n第二段"
        self.assertEqual(self.post_json(server, "/api/chat", {"text": request})[0], 200)
        events.wait("agent_end")
        rows = cast(
            list[dict[str, JsonValue]], self.get_json(server, "/api/history")[1]["messages"]
        )
        self.assertEqual(
            [row["text"] for row in rows if row["role"] == "user"], ["/demo 旧问题", request]
        )
        reopened = SessionStore(self.initial, cwd=str(self.root))
        saved = [m for m in reopened.messages() if isinstance(m, UserMessage)]
        self.assertEqual(saved[-1].source_text, request)
        self.assertEqual(saved[-1].content, "# 步骤\n先做这个.\n\n" + request)

    def test_im_history_shows_original_text_in_messages_navigation_and_snapshot(self) -> None:
        text = "<示例> &amp;\n" + "正文" * 150
        envelope = (
            '<im-chat key="lark:bot|chat" source="default" type="direct" />\n\n'
            '<im-message seq="1" from="user" time="10">\n'
            "&lt;示例&gt; &amp;amp;\n" + "正文" * 150 + "\n</im-message>"
        )
        message = UserMessage(content=envelope, timestamp=1)
        normal = SessionStore(self.initial, cwd=str(self.root)).append_message(message)
        path = self.sessions_dir / ("im-" + "a" * 32 + ".jsonl")
        store = SessionStore(path, cwd=str(self.root))
        store.append_custom("im/delivery", {"message_id": "im-one"})
        entry = store.append_message(message)
        server = self.start_with_sessions()
        nav = self.get_json(server, "/api/history")[1]["nav"]
        self.assertEqual(nav, [{"entry_id": normal.id, "text": envelope[:240]}])
        history = self.get_json(server, f"/api/history?limit=1&path={quote(str(path))}")[1]
        self.assertEqual(history["nav"], [{"entry_id": entry.id, "text": text[:240]}])
        expected = [{"role": "user", "entry_id": entry.id, "text": text, "timestamp": 1}]
        self.assertEqual(history["messages"], expected)
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": str(path)})[0], 200)
        snapshot = server.app.client_request({"method": "snapshot"})
        self.assertEqual(snapshot["messages"], expected)
        self.assertEqual(server.app.runtime.history().messages[-1], message)

    def test_alignment_precedes_work_and_survives_history_reload(self) -> None:
        call = ToolCall(
            id="align",
            name="align_request",
            arguments={
                "goal": "你想整理下载目录。",
                "problem": "有些文件可能重复。",
                "approach": "我先按内容查重。",
            },
        )
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="检查结果")]
        )
        server = self.start_with_sessions(stream=stream)
        self.assertEqual(self.post_json(server, "/api/settings", {"align": True})[0], 200)
        events = EventStream(server)
        self.addCleanup(events.close)
        status, _ = self.post_json(server, "/api/chat", {"text": "整理下载", "interactive": True})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        message = event_data(events.wait("message_end"))["message"]
        assert isinstance(message, dict)
        self.assertIs(message["alignment"], True)
        self.assertNotIn("tool_start", events.names())
        self.assertEqual([r.tool_choice for r in stream.requests], [None, None])
        self.assertIn("align_request", {t.name for t in stream.requests[0].tools})
        self.assertNotIn("align_request", {t.name for t in stream.requests[1].tools})
        history = self.get_json(server, "/api/history")[1]["messages"]
        rows = cast(list[dict[str, JsonValue]], history)
        self.assertEqual(
            [row["text"] for row in rows],
            ["整理下载", "你想整理下载目录。 有些文件可能重复。 我先按内容查重。", "检查结果"],
        )
        self.assertIs(rows[1]["alignment"], True)
        self.assertEqual(rows[1]["tool_calls"], [])
        self.assertNotIn("alignment", rows[2])

    def test_history_projects_mixed_messages_in_order(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        store.append_message(SystemMessage(content="提示", timestamp=0))
        user = store.append_message(UserMessage(content="问题", timestamp=1))
        reply = store.append_message(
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
        self.assertEqual(
            rows[0], {"role": "user", "entry_id": user.id, "text": "问题", "timestamp": 1}
        )
        self.assertEqual(
            rows[1],
            {
                "role": "assistant",
                "text": "回答",
                "entry_id": reply.id,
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
                "name": "read",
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
                duration_ms=320,
                details={"code": "TOOL_ABORTED", "private": "not public"},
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
        self.assertEqual(rows[2]["duration_ms"], 320)
        self.assertIs(rows[2]["stopped"], True)
        self.assertNotIn("details", rows[2])

    def test_compact_preserves_web_history_if_summary_would_grow(self) -> None:
        self.write_session(self.initial.name, "首问")
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="次问", timestamp=1))
        server = self.start_with_sessions()
        before = self.get_json(server, "/api/history")[1]["messages"]
        status, response = self.post_json(server, "/api/chat", {"text": "/compact"})
        self.assertEqual(status, 200)
        self.assertIn("未减少", str(response["output"]))
        self.assertIsNone(SessionStore(self.initial, cwd=str(self.root)).context().summary)
        self.assertEqual(self.get_json(server, "/api/history")[1]["messages"], before)

    def test_compact_reports_savings_and_uses_summary_on_next_turn(self) -> None:
        original = "x" * 4000
        self.write_session(self.initial.name, original)
        store = SessionStore(self.initial, cwd=str(self.root))
        store.append_message(UserMessage(content="次问", timestamp=1))
        server = self.start_with_sessions(
            stream=FauxStream([FauxStep(text="关键结论"), FauxStep(text="继续答复")])
        )
        events = EventStream(server)
        self.addCleanup(events.close)
        command = {"text": "/compact"}
        status, result = self.post_json(server, "/api/chat", command)
        self.assertEqual(status, 200)
        self.assertIs(result["compaction_applied"], True)
        self.assertIn("模型摘要", str(result["output"]))
        self.assertIn("估算", str(result["output"]))
        self.assertIn("1001 → 10", str(result["output"]))
        history = self.get_json(server, "/api/history")[1]["messages"]
        marks = [
            row for row in cast(list[dict[str, JsonValue]], history) if row["role"] == "compaction"
        ]
        self.assertEqual(len(marks), 1)
        self.assertEqual(marks[0]["text"], "关键结论")
        self.assertEqual(marks[0]["folded"], 1)
        self.assertEqual(marks[0]["tokens_after"], 10)
        self.assertEqual(
            self.post_json(server, "/api/chat", command)[1]["output"], "暂无可压缩的历史"
        )
        self.assertEqual(len(self.stream.requests), 1)
        self.assertEqual(self.stream.requests[0].tools, [])
        self.assertEqual(self.post_json(server, "/api/chat", {"text": "继续"})[0], 200)
        events.wait("agent_end")
        messages = str(self.stream.requests[1].messages)
        self.assertIn("关键结论", messages)
        self.assertIn("(previous conversation summary)", messages)
        self.assertNotIn(original, messages)
        self.assertIn("次问", messages)
        self.assertIn("继续", messages)
        self.assertIn(original, str(self.get_json(server, "/api/history")[1]["messages"]))

    def test_empty_model_reply_reports_local_compact_fallback(self) -> None:
        self.write_session(self.initial.name, "旧消息" * 500)
        self.write_session(self.initial.name, "近期")
        server = self.start_with_sessions(stream=FauxStream([FauxStep(text="")]))
        status, data = self.post_json(server, "/api/chat", {"text": "/compact"})
        self.assertEqual(status, 200)
        self.assertIn("回退到本地摘要", str(data["output"]))
        self.assertIn(
            "旧消息", str(SessionStore(self.initial, cwd=str(self.root)).context().summary)
        )

    def test_compact_can_stop_without_blocking_the_web_loop(self) -> None:
        self.write_session(self.initial.name, "首问" * 400)
        self.write_session(self.initial.name, "次问")
        server = self.start_with_sessions()
        started = threading.Event()
        release = threading.Event()

        def slow(request: StreamRequest) -> Iterator[StreamChunk]:
            started.set()
            release.wait(4)
            yield from FauxStream([FauxStep(text="过期")])(request)

        server.app.runtime.set_stream(slow)
        results: list[tuple[int, dict[str, JsonValue]]] = []
        command = {"text": "/compact"}
        worker = threading.Thread(
            target=lambda: results.append(self.post_json(server, "/api/chat", command))
        )
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(self.post_json(server, "/api/chat", command)[0], 409)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "并发"})[0], 409)
            self.assertEqual(self.post_json(server, "/api/abort", {})[0], 200)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertIn("取消", str(results[0][1]["output"]))
            self.assertIsNone(server.app.runtime.context().summary)
        finally:
            release.set()
            worker.join(3)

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

    def test_history_pages_by_turns_with_limit_and_before(self) -> None:
        store = SessionStore(str(self.initial), cwd=str(self.root))
        user_ids: list[MessageEntry] = []
        for turn in range(1, 4):
            user_ids.append(store.append_message(UserMessage(content=f"问{turn}", timestamp=turn)))
            call = ToolCall(id=f"call-{turn}", name="read", arguments={"path": "a.txt"})
            store.append_message(
                AssistantMessage(
                    content=[TextContent(text=f"答{turn}"), call],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(),
                    stop_reason="toolUse",
                    timestamp=turn,
                )
            )
            store.append_message(
                ToolResultMessage(
                    tool_call_id=call.id,
                    tool_name="read",
                    content=[TextContent(text="内容")],
                    is_error=False,
                    timestamp=turn,
                )
            )
        server = self.start_with_sessions()
        status, newest = self.get_json(server, "/api/history?limit=4")
        self.assertEqual(status, 200, newest)
        rows = cast(list[dict[str, JsonValue]], newest["messages"])
        self.assertEqual([row["role"] for row in rows], ["user", "assistant", "tool"])
        self.assertEqual(rows[0]["text"], "问3")
        self.assertTrue(newest["has_more"])
        self.assertEqual(newest["cursor"], user_ids[2].id)
        expected_nav = [
            {"entry_id": user_ids[index].id, "text": f"问{index + 1}"} for index in range(3)
        ]
        self.assertEqual(newest["nav"], expected_nav)
        self.assertEqual(rows[0]["entry_id"], user_ids[2].id)
        status, older = self.get_json(
            server, f"/api/history?limit=4&before={quote(cast(str, newest['cursor']))}"
        )
        self.assertEqual(status, 200, older)
        older_rows = cast(list[dict[str, JsonValue]], older["messages"])
        self.assertEqual([row["role"] for row in older_rows], ["user", "assistant", "tool"])
        self.assertEqual(older_rows[0]["text"], "问2")
        self.assertTrue(older["has_more"])
        self.assertEqual(older["cursor"], user_ids[1].id)
        self.assertEqual(older["nav"], expected_nav)
        self.assertEqual(older_rows[0]["entry_id"], user_ids[1].id)
        status, compact = self.get_json(
            server, f"/api/history?limit=4&before={user_ids[2].id}&nav=0"
        )
        self.assertEqual(status, 200)
        self.assertEqual(compact, {**older, "nav": []})
        status, oldest = self.get_json(
            server, f"/api/history?limit=4&before={quote(cast(str, older['cursor']))}"
        )
        self.assertEqual(status, 200, oldest)
        oldest_rows = cast(list[dict[str, JsonValue]], oldest["messages"])
        self.assertEqual([row["role"] for row in oldest_rows], ["user", "assistant", "tool"])
        self.assertEqual(oldest_rows[0]["text"], "问1")
        self.assertFalse(oldest["has_more"])
        self.assertIsNone(oldest["cursor"])
        self.assertEqual(oldest["nav"], expected_nav)
        self.assertEqual(oldest_rows[0]["entry_id"], user_ids[0].id)
        # 不传分页参数仍返回完整历史, 旧调用方不需要改.
        status, full = self.get_json(server, "/api/history")
        self.assertEqual(status, 200)
        self.assertFalse(full["has_more"])
        self.assertIsNone(full["cursor"])
        self.assertEqual(full["nav"], expected_nav)
        self.assertEqual(
            [*oldest_rows, *older_rows, *rows],
            cast(list[dict[str, JsonValue]], full["messages"]),
        )

    def test_history_rejects_bad_page_parameters(self) -> None:
        self.write_session(self.initial.name, "问")
        server = self.start_with_sessions()
        for url in [
            "/api/history?limit=0",
            "/api/history?limit=abc",
            "/api/history?limit=-2",
            "/api/history?before=missing-entry",
            "/api/history?limit=1&before=missing-entry",
        ]:
            status, payload = self.get_json(server, url)
            self.assertEqual(status, 400, url)
            self.assertIn("error", payload)

    def test_stale_history_cursor_code_and_rewind_notifies_other_clients(self) -> None:
        store = SessionStore(self.initial, cwd=str(self.root))
        users: list[MessageEntry] = []
        for turn in range(1, 4):
            users.append(store.append_message(UserMessage(content=f"问{turn}", timestamp=turn)))
            store.append_message(
                AssistantMessage(
                    content=[TextContent(text=f"答{turn}")],
                    provider="faux",
                    model="faux-1",
                    usage=Usage(),
                    stop_reason="stop",
                    timestamp=turn,
                )
            )
        server = self.start_with_sessions()
        events = EventStream(server)
        self.addCleanup(events.close)
        status, newest = self.get_json(server, "/api/history?limit=2")
        self.assertEqual(status, 200, newest)
        cursor = cast(str, newest["cursor"])
        self.assertEqual(cursor, users[2].id)
        session_id = cast(str, server.app.client_request({"method": "snapshot"})["session_id"])
        status, _ = self.post_json(
            server,
            "/api/client",
            {"method": "rewind", "session_id": session_id, "entry_id": cursor},
        )
        self.assertEqual(status, 200)
        events.wait("history_changed")
        status, payload = self.get_json(server, f"/api/history?limit=2&before={quote(cursor)}")
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "history_cursor_gone")
        self.assertIn("游标", cast(str, payload["error"]))

    def test_history_pages_do_not_re_read_the_loaded_session(self) -> None:
        self.write_session(self.initial.name, "已经加载")
        server = self.start_with_sessions()
        with mock.patch.object(
            JsonlBackend, "lines", side_effect=AssertionError("history 不应重读会话文件")
        ):
            status, payload = self.get_json(server, "/api/history?limit=1")
        self.assertEqual(status, 200, payload)
        self.assertEqual(
            [row["text"] for row in cast(list[dict[str, JsonValue]], payload["messages"])],
            ["已经加载"],
        )


class WorkspaceSessionTest(SessionTestCase):
    def test_leader_promoted_by_another_client_sees_note_before_first_turn(self) -> None:
        path = self.write_session(self.initial.name)
        server = self.start_with_sessions()
        notes = WorkspaceNotes(self.sessions_dir)
        notes.save({"status": "待办", "text": "检查配置", "revision": 0})
        store = LeadStore(self.sessions_dir)
        actor = SessionStore(path, cwd=str(self.root)).ensure_id()
        store.command(actor, {"action": "promote", "path": str(path)})
        self.assertEqual(
            self.get_json(server, "/api/lead")[1].get("note"),
            {"status": "待办", "text": "检查配置"},
        )
        store.command(actor, {"action": "demote"})
        self.assertNotIn("note", self.get_json(server, "/api/lead")[1])

    def test_only_leader_board_shows_read_only_workspace_summary(self) -> None:
        server = self.start_with_sessions()
        notes = WorkspaceNotes(self.sessions_dir)
        saved = notes.save({"status": "等评审", "text": "验证登录\n保留原接口", "revision": 0})
        path = self.get_json(server, "/api/sessions")[1]["current"]
        self.assertNotIn("note", self.get_json(server, "/api/lead")[1])
        self.assertEqual(
            self.post_json(server, "/api/lead", {"action": "promote", "path": path})[0], 200
        )
        self.assertEqual(
            self.get_json(server, "/api/lead")[1]["note"], {"status": "等评审", "text": "验证登录"}
        )
        edit = {"status": "已完成", "text": "", "revision": 1}
        self.assertEqual(self.post(server, "/api/workspaces/note", edit)[0], 404)
        self.assertEqual(notes.read(), saved)
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        self.assertNotIn("note", self.get_json(server, "/api/lead")[1])
        overview = self.get_json(server, "/api/overview?tasks=0")[1]
        self.assertNotIn("note", cast(dict[str, JsonValue], overview["workspace"]))
        listing = self.get_json(server, "/api/workspaces")[1]
        rows = cast(list[dict[str, JsonValue]], listing["workspaces"])
        self.assertTrue(rows and all("note" not in row for row in rows))

    def test_new_session_lands_in_the_launch_workspace_directory(self) -> None:
        server = self.start_with_sessions(new=True)
        sessions = cast(
            list[dict[str, JsonValue]], self.get_json(server, "/api/sessions")[1]["sessions"]
        )
        current = next(row for row in sessions if row["current"])
        self.assertEqual(Path(str(current["path"])).parent, self.sessions_dir)
        for row in sessions:
            self.assertEqual(Path(str(row["path"])).parent, self.sessions_dir)
        sessions_root = self.root / ".tao" / "sessions"
        self.assertEqual(list(sessions_root.glob("*.jsonl")), [])

    def test_added_workspace_chats_reopen_in_standalone_tao(self) -> None:
        from tests.test_tui import run

        project = self.root / "Project B"
        project.mkdir()
        alias = self.root / "project b"
        selected = alias if alias.exists() else project
        server = self.start_with_sessions()
        status, data = self.post_json(server, "/api/workspaces", {"path": str(selected)})
        self.assertEqual(status, 200, data)
        key = data["id"]
        events = EventStream(server, f"/api/events?format=tao/v1&workspace={key}")
        self.addCleanup(events.close)
        status, _ = self.post(server, f"/api/chat?workspace={key}", {"text": "B 的问题"})
        self.assertEqual(status, 200)
        events.wait("agent_end")
        session_id = self.get_json(server, f"/api/overview?workspace={key}")[1]["session_id"]
        self.stop(server)
        with mock.patch.dict(os.environ, COLUMNS="200"), contextlib.chdir(project):
            self.assertIn(str(session_id), run([], "/sessions\r", "\x04"))
            self.assertIn("B 的问题", run(["tui", "--continue"], "\x04"))
        with contextlib.chdir(self.root):
            self.assertNotIn(str(session_id), run([], "/sessions\r", "\x04"))

    def test_added_workspace_sees_only_its_own_sessions(self) -> None:
        other = self.root / "other project"
        other.mkdir()
        other_dir = workspace_sessions_dir(self.root / ".tao" / "sessions", other)
        other_dir.mkdir(parents=True)
        other_session = other_dir / "20261211-120000.jsonl"
        SessionStore(str(other_session), cwd=str(other)).append_message(
            UserMessage(content="别处的问题", timestamp=0)
        )
        server = self.start_with_sessions()
        status, data = self.post_json(server, "/api/workspaces", {"path": str(other)})
        self.assertEqual(status, 200, data)
        key = data["id"]
        main_rows = cast(
            list[dict[str, JsonValue]], self.get_json(server, "/api/sessions")[1]["sessions"]
        )
        other_rows = cast(
            list[dict[str, JsonValue]],
            self.get_json(server, f"/api/sessions?workspace={key}")[1]["sessions"],
        )
        main_names = [str(row["name"]) for row in main_rows]
        other_names = [str(row["name"]) for row in other_rows]
        self.assertIn(self.initial.name, main_names)
        self.assertNotIn(other_session.name, main_names)
        self.assertIn(other_session.name, other_names)
        self.assertNotIn(self.initial.name, other_names)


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
    def interactive_server(self, *batches: tuple[ToolCall, ...]) -> WebServer:
        steps = [FauxStep(tool_calls=calls, stop_reason="toolUse") for calls in batches]
        stream = FauxStream([*steps, FauxStep(text="done")])
        options = ServeOptions(provider="faux", model="faux-1", cwd=str(self.root), approval="ask")
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            self.assertEqual(run_web(options, stream=stream, out=io.StringIO()), 0)
        return self.start_app(KeepOpenServer.instances[-1].app)

    def pending(self, server: WebServer, kind: str, suffix: str = "") -> dict[str, JsonValue]:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status, overview = self.get_json(server, "/api/overview" + suffix)
            self.assertEqual(status, 200)
            item = overview.get("pending_interaction")
            if isinstance(item, dict):
                self.assertEqual(item["kind"], kind)
                return {**item, "session_id": overview["session_id"]}
            if not overview["running"]:
                break
            time.sleep(0.01)
        self.fail(f"没有收到 {kind}")

    def test_two_workspaces_run_and_approve_independently(self) -> None:
        other = self.root / "second project"
        other.mkdir()
        call = ToolCall(id="w", name="write", arguments={"path": "result.txt", "content": "ok"})
        server = self.interactive_server((call,), (call,))
        status, data = self.post_json(server, "/api/workspaces", {"path": str(other)})
        self.assertEqual(status, 200, data)
        key = data["id"]
        query = f"?workspace={key}"
        self.assertEqual(
            self.post_json(server, "/api/workspaces", {"path": str(other) + "/."})[1], data
        )
        main = EventStream(server)
        second = EventStream(server, f"/api/events?format=tao/v1&workspace={key}")
        self.addCleanup(main.close)
        self.addCleanup(second.close)
        for suffix, text in (("", "first"), (query, "second")):
            self.assertEqual(
                self.post(server, "/api/chat" + suffix, {"text": text, "interactive": True})[0],
                200,
            )
            self.pending(server, "approval", suffix)
        rows = self.get_json(server, "/api/workspaces")[1]["workspaces"]
        assert isinstance(rows, list)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(isinstance(row, dict) and row["running"] for row in rows))
        item = self.pending(server, "approval", query)
        reply = {k: item[k] for k in ("session_id", "request_id")}
        reply["action"] = "allow_once"
        url = "/api/interactions/respond"
        self.assertEqual(self.post(server, url, reply)[0], 409)
        self.assertEqual(self.post(server, "/api/abort", {})[0], 200)
        main.wait("agent_end")
        self.assertEqual(self.pending(server, "approval", query), item)
        self.assertEqual(self.post(server, url + query, reply)[0], 200)
        second.wait("agent_end")
        self.assertEqual(text_deltas(second.snapshot()), "done")
        self.assertEqual(text_deltas(main.snapshot()), "")
        self.assertFalse((self.root / "result.txt").exists())
        self.assertEqual((other / "result.txt").read_text(), "ok")
        first_path = str(self.get_json(server, "/api/sessions")[1]["current"])
        other_path = str(self.get_json(server, "/api/sessions" + query)[1]["current"])
        self.assertNotEqual(first_path, other_path)
        for suffix, path in (("", other_path), (query, first_path)):
            self.assertNotIn(path, str(self.get_json(server, "/api/sessions" + suffix)[1]))
            self.assertEqual(
                self.post(server, "/api/sessions/open" + suffix, {"path": path})[0], 400
            )
            self.assertEqual(
                self.get_json(
                    server, "/api/history?path=" + quote(path) + suffix.replace("?", "&")
                )[0],
                400,
            )

    def test_open_workspaces_receive_global_changes_without_losing_overrides(self) -> None:
        server = self.interactive_server()
        other = self.root / "other"
        other.mkdir()
        key = self.post_json(server, "/api/workspaces", {"path": str(other)})[1]["id"]
        url = f"/api/settings?workspace={key}"
        events = EventStream(server, f"/api/events?format=tao/v1&workspace={key}")
        self.addCleanup(events.close)
        settings = "/api/settings"
        self.assertEqual(
            self.post_json(server, settings, {"default_approval": "read-only"})[0], 200
        )
        events.wait("settings_changed")
        self.assertEqual(self.get_json(server, url)[1]["approval"], "read-only")
        update = {"workspace_approval": "workspace-write"}
        self.assertEqual(self.post_json(server, url, update)[0], 200)
        self.assertEqual(self.post_json(server, settings, {"default_approval": "bypass"})[0], 200)
        self.assertEqual(self.get_json(server, url)[1]["approval"], "workspace-write")
        self.assertEqual(self.get_json(server, settings)[1]["approval"], "bypass")
        self.assertEqual(
            self.post_json(server, url, {"workspace_approval": "inherit"})[1]["approval"], "bypass"
        )

    def test_workspace_validation_and_reopen(self) -> None:
        server = self.interactive_server()
        for path in ("", ".", str(self.root / "missing")):
            self.assertEqual(self.post(server, "/api/workspaces", {"path": path})[0], 400)
        self.assertEqual(
            self.request(server, "POST", "/api/workspaces", b"{}", {"Origin": "https://other"})[0],
            403,
        )
        self.assertEqual(self.get_json(server, "/api/history?workspace=unknown")[0], 404)
        self.assertEqual(self.post(server, "/api/chat?workspace=", {"text": "x"})[0], 404)
        self.assertEqual(self.get_json(server, "/api/history?workspace=a&workspace=b")[0], 400)
        other = self.root / "other"
        other.mkdir()
        payload = {"path": str(other)}
        key = self.post_json(server, "/api/workspaces", payload)[1]["id"]
        query = f"?workspace={key}"
        events = EventStream(server, f"/api/events?format=tao/v1&workspace={key}")
        self.addCleanup(events.close)
        self.post(server, "/api/chat" + query, {"text": "persist"})
        events.wait("agent_end")
        self.stop(server)
        events.wait_closed()
        restarted = self.interactive_server()
        rows = self.get_json(restarted, "/api/workspaces")[1]["workspaces"]
        assert isinstance(rows, list) and isinstance(rows[1], dict)
        self.assertEqual(rows[1]["id"], key)
        self.assertFalse(rows[1]["open"])
        self.assertEqual(self.get_json(restarted, "/api/history" + query)[0], 404)
        with (
            mock.patch.object(
                restarted.workspaces, "build", wraps=restarted.workspaces.build
            ) as build,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            requests = [
                pool.submit(self.post_json, restarted, "/api/workspaces", {"id": key})
                for _ in range(2)
            ]
            for result in requests:
                self.assertEqual(result.result(timeout=10), (200, {"id": key}))
            build.assert_called_once_with(other.resolve())
        self.assertEqual(self.post_json(restarted, "/api/workspaces", payload)[1]["id"], key)
        self.assertIn("persist", str(self.get_json(restarted, "/api/history" + query)[1]))

    def test_workspace_visibility_preserves_history_and_open_tabs(self) -> None:
        api = "/api/workspaces"
        visibility = api + "/visibility"
        server = self.interactive_server()
        other = self.root / "other"
        other.mkdir()
        payload = {"path": str(other)}
        key = self.post_json(server, api, payload)[1]["id"]
        assert isinstance(key, str)
        query = f"?workspace={key}"
        hide = {"id": key, "hidden": True}
        undo = {"id": key, "hidden": False}

        def listed() -> bool:
            rows = self.get_json(server, api)[1]["workspaces"]
            assert isinstance(rows, list)
            return any(isinstance(row, dict) and row["id"] == key for row in rows)

        events = EventStream(server, f"/api/events?format=tao/v1&workspace={key}")
        self.addCleanup(events.close)
        self.post(server, "/api/chat" + query, {"text": "remember me"})
        events.wait("agent_end")
        app = server.workspaces.get(key)
        self.assertEqual(self.post(server, visibility, hide)[0], 200)
        self.assertFalse(listed())
        self.assertIs(server.workspaces.get(key), app)
        self.assertIn("remember me", str(self.get_json(server, "/api/history" + query)[1]))
        self.stop(server)
        events.wait_closed()

        server = self.interactive_server()
        self.assertFalse(listed())
        with mock.patch.object(server.workspaces, "build") as build:
            self.assertEqual(self.post(server, visibility, undo)[0], 200)
            self.assertTrue(listed())
            self.assertEqual(self.post(server, visibility, hide)[0], 200)
            build.assert_not_called()
        # 刷新已打开的页签不会把工作区重新加回列表。
        self.assertEqual(self.post(server, api, {"id": key})[0], 200)
        self.assertFalse(listed())
        self.assertEqual(self.post_json(server, api, payload)[1]["id"], key)
        self.assertTrue(listed())
        self.assertIn("remember me", str(self.get_json(server, "/api/history" + query)[1]))

    def test_workspace_visibility_requires_local_registered_project(self) -> None:
        server = self.interactive_server()
        api = "/api/workspaces/visibility"
        other = self.root / "other"
        other.mkdir()
        key = self.post_json(server, "/api/workspaces", {"path": str(other)})[1]["id"]
        hide = {"id": key, "hidden": True}
        for invalid in (None, "../other", "main", ""):
            self.assertEqual(self.post(server, api, {**hide, "id": invalid})[0], 400)
        self.assertEqual(self.post(server, api, {**hide, "hidden": "false"})[0], 400)
        self.assertEqual(self.post(server, api, {**hide, "id": "0" * 24})[0], 404)
        for headers in ({"Origin": "https://elsewhere"}, {"Host": "elsewhere"}):
            self.assertEqual(
                self.request(server, "POST", api, json.dumps(hide).encode(), headers)[0], 403
            )
        other.rename(self.root / "moved")
        self.assertEqual(self.post(server, api, hide)[0], 200)
        self.assertEqual(self.post(server, api, hide)[0], 200)

    def test_workspace_restore_requires_an_unchanged_registration(self) -> None:
        first = self.interactive_server()
        other = self.root / "other"
        other.mkdir()
        key = self.post_json(first, "/api/workspaces", {"path": str(other)})[1]["id"]
        assert isinstance(key, str)
        self.stop(first)
        server = self.interactive_server()
        api = "/api/workspaces"
        payload = {"id": key}
        with mock.patch.object(server.workspaces, "build") as build:
            for invalid in (None, 123, "", "../other", str(other), "F" * 24):
                self.assertEqual(self.post(server, api, {"id": invalid})[0], 400)
            self.assertEqual(self.post(server, api, {"id": "0" * 24})[0], 404)
            self.assertEqual(self.post(server, api, {**payload, "path": str(other)})[0], 400)
            body = json.dumps(payload).encode()
            for headers in ({"Origin": "https://elsewhere"}, {"Host": "elsewhere"}):
                self.assertEqual(self.request(server, "POST", api, body, headers)[0], 403)

            moved = other.rename(self.root / "moved")
            rows = self.get_json(server, api)[1]["workspaces"]
            assert isinstance(rows, list)
            self.assertIn(str(other), [row["path"] for row in rows if isinstance(row, dict)])
            self.assertEqual(self.post(server, api, payload)[0], 400)
            marker = server.workspaces.directory / key / "path.txt"
            marker.write_text(str(moved), encoding="utf-8")
            self.assertEqual(self.post(server, api, payload)[0], 404)
            build.assert_not_called()

    def test_workspace_restore_rejects_redirected_directories_and_markers(self) -> None:
        first = self.interactive_server()
        other = self.root / "other"
        other.mkdir()
        key = self.post_json(first, "/api/workspaces", {"path": str(other)})[1]["id"]
        assert isinstance(key, str)
        self.stop(first)
        server = self.interactive_server()
        moved = other.rename(self.root / "moved")
        try:
            other.symlink_to(moved, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        with mock.patch.object(server.workspaces, "build") as build:
            self.assertEqual(self.post(server, "/api/workspaces", {"id": key})[0], 404)
            rows = self.get_json(server, "/api/workspaces")[1]["workspaces"]
            assert isinstance(rows, list)
            self.assertNotIn(key, [row["id"] for row in rows if isinstance(row, dict)])
            other.unlink()
            moved.rename(other)
            marker = server.workspaces.directory / key / "path.txt"
            original = marker.rename(self.root / "marker")
            marker.symlink_to(original)
            self.assertEqual(self.post(server, "/api/workspaces", {"id": key})[0], 404)
            build.assert_not_called()

    def test_web_question_cannot_approve_writes(self) -> None:
        target = self.root / "approval.txt"
        q = ToolCall(
            id="q",
            name="ask_user",
            arguments={
                "question": "包含明细?",
                "options": ["yes", "no"],
                "recommended": "yes",
            },
        )
        args: dict[str, JsonValue] = {"path": target.name, "content": "approved"}
        w = ToolCall(id="w", name="write", arguments=args)
        w2 = ToolCall(id="w2", name="write", arguments={**args, "content": "overwritten"})
        server = self.interactive_server((q,), (w,), (w2,))
        for mode in ("read-only", "ask"):
            self.assertEqual(self.post(server, "/api/settings", {"approval": mode})[0], 200)
        events = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(events.close)
        self.assertEqual(
            self.post(server, "/api/chat", {"text": "报告", "interactive": True})[0], 200
        )
        url = "/api/interactions/respond"
        question = self.pending(server, "question")
        self.assertEqual(question["options"], ["yes", "no"])
        self.assertEqual(question["recommended"], "yes")

        def reply(item: dict[str, JsonValue], action: str, **extra: str) -> int:
            return self.post(
                server,
                url,
                {
                    "session_id": item["session_id"],
                    "request_id": item["request_id"],
                    "action": action,
                    **extra,
                },
            )[0]

        self.assertEqual(reply(question, "allow_once"), 400)
        self.assertEqual(reply(question, "answer", answer="   "), 400)
        self.assertEqual(reply(question, "answer", answer="yes"), 200)
        approval = self.pending(server, "approval")
        self.assertEqual(approval["tool"], "write")
        self.assertEqual(approval["arguments"], args)
        self.assertFalse(target.exists())
        self.assertEqual(reply(approval, "answer", answer="yes"), 400)
        self.assertEqual(reply(approval, "allow_once", session_id="other"), 409)
        self.assertEqual(
            self.request(server, "POST", url, b"{}", {"Origin": "https://other.test"})[0], 403
        )
        self.assertEqual(reply(approval, "allow_once"), 200)
        again = self.pending(server, "approval")
        self.assertEqual(reply(approval, "allow_once"), 409)
        self.assertEqual(reply(again, "deny"), 200)
        events.wait("agent_end")
        self.assertEqual(target.read_text(encoding="utf-8"), "approved")
        self.assertIsNone(self.get_json(server, "/api/overview")[1]["pending_interaction"])
        self.assertEqual(server.app.runtime.approval_mode, "ask")

    def test_web_question_accepts_custom_answer_with_options(self) -> None:
        call = ToolCall(
            id="q",
            name="ask_user",
            arguments={
                "question": "格式?",
                "options": ["JSON", "CSV"],
                "recommended": "JSON",
            },
        )
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="done")]
        )
        options = ServeOptions(provider="faux", model="faux-1", cwd=str(self.root), approval="ask")
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            self.assertEqual(run_web(options, stream=stream, out=io.StringIO()), 0)
        server = self.start_app(KeepOpenServer.instances[-1].app)
        events = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(events.close)
        self.assertEqual(
            self.post(server, "/api/chat", {"text": "提问", "interactive": True})[0], 200
        )
        question = self.pending(server, "question")
        self.assertEqual(question["options"], ["JSON", "CSV"])
        self.assertEqual(question["recommended"], "JSON")
        response = {
            "session_id": question["session_id"],
            "request_id": question["request_id"],
            "action": "answer",
            "answer": "自己填的 YAML",
        }
        self.assertEqual(self.post(server, "/api/interactions/respond", response)[0], 200)
        events.wait("agent_end")
        result = next(m for m in stream.requests[1].messages if isinstance(m, ToolResultMessage))
        self.assertEqual(result.details, {"status": "answered", "answer": "自己填的 YAML"})

    def test_web_interaction_ends_with_the_turn(self) -> None:
        call = ToolCall(id="q", name="ask_user", arguments={"question": "给谁看?"})
        write = ToolCall(id="w", name="write", arguments={"path": "later.txt", "content": "x"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="done"),
                FauxStep(tool_calls=(write,), stop_reason="toolUse"),
                FauxStep(text="done"),
            ]
        )
        options = ServeOptions(provider="faux", model="faux-1", cwd=str(self.root), approval="ask")
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            self.assertEqual(run_web(options, stream=stream, out=io.StringIO()), 0)
        server = self.start_app(KeepOpenServer.instances[-1].app)
        events = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(events.close)
        self.post(server, "/api/chat", {"text": "提问", "interactive": True})
        question = self.pending(server, "question")
        response = {
            "session_id": question["session_id"],
            "request_id": question["request_id"],
            "action": "skip",
        }
        self.assertEqual(self.post(server, "/api/interactions/respond", response)[0], 200)
        last = events.wait("agent_end")["id"]
        result = next(m for m in stream.requests[1].messages if isinstance(m, ToolResultMessage))
        self.assertEqual(result.details, {"status": "skipped"})
        later = EventStream(server, f"/api/events?format=tao/v1&since={last}")
        self.addCleanup(later.close)
        self.assertEqual(self.post(server, "/api/chat", {"text": "写入"})[0], 200)
        later.wait("agent_end")
        self.assertIn("ask_user", [tool.name for tool in stream.requests[0].tools])
        self.assertNotIn("ask_user", [tool.name for tool in stream.requests[2].tools])
        self.assertFalse((self.root / "later.txt").exists())

    def test_web_abort_while_awaiting_approval(self) -> None:
        call = ToolCall(id="w", name="write", arguments={"path": "late.txt", "content": "x"})
        server = self.interactive_server((call,))
        events = EventStream(server, "/api/events?format=tao/v1")
        self.addCleanup(events.close)
        self.post(server, "/api/chat", {"text": "写", "interactive": True})
        approval = self.pending(server, "approval")
        self.assertEqual(self.post(server, "/api/abort")[0], 200)
        events.wait("agent_end")
        late = {
            "session_id": approval["session_id"],
            "request_id": approval["request_id"],
            "action": "allow_once",
        }
        self.assertEqual(self.post(server, "/api/interactions/respond", late)[0], 409)
        self.assertFalse((self.root / "late.txt").exists())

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

    def test_approval_switch_rebuilds_tools_and_preserves_history(self) -> None:
        from app.settings import load_settings, settings_file

        settings_file().write_text('{"database":"private"}', encoding="utf-8")
        server = self.start_without_credentials(env={})
        url = "/api/settings"
        self.assertEqual(self.post_json(server, url, {})[1]["approval"], "workspace-write")
        self.assertEqual(self.post_json(server, url, {"management": True})[0], 400)
        path = server.app.session_path
        history = self.get_json(server, "/api/history")[1]["messages"]
        status, data = self.post_json(server, url, {"approval": "read-only"})
        self.assertEqual(status, 200)
        self.assertNotIn("management_available", data)
        self.assertNotIn("management", data)
        self.assertEqual(data["default_approval"], "workspace-write")
        self.assertNotIn("write", cast(GeneralAgent, server.app.runtime).tool_names)
        self.assertNotIn("approval", load_settings())
        self.assertEqual(self.post_json(server, url, {"approval": "allow"})[0], 200)
        self.assertIn("write", cast(GeneralAgent, server.app.runtime).tool_names)
        self.assertEqual(server.app.runtime.approval_mode, "allow")
        self.assertEqual(self.post_json(server, url, {"approval": "bypass"})[0], 200)
        self.assertEqual(server.app.runtime.approval_mode, "bypass")
        self.assertIn("bash", cast(GeneralAgent, server.app.runtime).tool_names)
        self.assertEqual(self.post_json(server, url, {"approval": "full-access"})[0], 200)
        self.assertEqual(server.app.runtime.approval_mode, "bypass")
        self.assertEqual(server.app.session_path, path)
        self.assertEqual(self.get_json(server, "/api/history")[1]["messages"], history)
        for invalid in (True, None, "invalid"):
            self.assertEqual(self.post_json(server, url, {"approval": invalid})[0], 400)
            self.assertEqual(self.post_json(server, url, {"default_approval": invalid})[0], 400)
        status, data = self.post_json(server, url, {"default_approval": "read-only"})
        self.assertEqual(status, 200)
        self.assertEqual(data["approval"], "bypass")
        self.assertEqual(load_settings(), {"database": "private", "approval": "read-only"})
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        self.assertEqual(server.app.runtime.approval_mode, "read-only")
        self.assertNotIn("bash", cast(GeneralAgent, server.app.runtime).tool_names)

    def test_approval_switch_controls_real_write_calls(self) -> None:
        target = self.root / "approved.txt"
        steps: list[FauxStep] = []
        modes = (
            "ask",
            "allow",
            "bypass",
            "workspace-write",
            "auto-review",
            "read-only",
        )
        for mode in modes:
            call = ToolCall(id=mode, name="write", arguments={"path": str(target), "content": mode})
            steps.append(FauxStep(tool_calls=(call,), stop_reason="toolUse"))
            if mode == "auto-review":
                steps.append(FauxStep(text='{"risk":"low","decision":"allow"}'))
            steps.append(FauxStep(text="done"))
        stream = FauxStream(steps)
        options = ServeOptions(provider="faux", model="faux-1", cwd=str(self.root))
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            self.assertEqual(run_web(options, stream=stream, out=io.StringIO()), 0)
        server = self.start_app(KeepOpenServer.instances[-1].app)
        cursor = "0"
        for mode in modes:
            self.assertEqual(self.post_json(server, "/api/settings", {"approval": mode})[0], 200)
            events = EventStream(server, f"/api/events?format=tao/v1&since={cursor}")
            self.addCleanup(events.close)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": mode})[0], 200)
            cursor = str(events.wait("agent_end")["id"])
            if mode == "ask":
                self.assertFalse(target.exists())
            elif mode == "read-only":
                self.assertEqual(target.read_text(encoding="utf-8"), "auto-review")
            else:
                self.assertEqual(target.read_text(encoding="utf-8"), mode)

    def test_explicit_approval_locks_web_and_config_supplies_default(self) -> None:
        from app.settings import settings_file

        settings_file().write_text('{"approval":"allow"}', encoding="utf-8")
        with mock.patch("app.main.run_web", return_value=0) as serve:
            self.assertEqual(main(["serve"]), 0)
            self.assertEqual(serve.call_args.args[0].approval, "allow")
            self.assertEqual(main(["serve", "--approval", "read-only"]), 0)
            options = serve.call_args.args[0]
        self.assertTrue(options.approval_locked)
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            self.assertEqual(run_web(options, env={}, out=io.StringIO()), 0)
        server = self.start_app(KeepOpenServer.instances[-1].app)
        self.assertEqual(server.app.runtime.approval_mode, "read-only")
        for field in ("approval", "default_approval"):
            self.assertEqual(self.post_json(server, "/api/settings", {field: "allow"})[0], 403)

    def test_workspace_lead_and_child_history_is_read_only(self) -> None:
        server = self.start_without_credentials(env={})
        url = "/api/lead"
        path = self.get_json(server, "/api/sessions")[1]["current"]
        promote = {"action": "promote", "path": path}
        status, state = self.post_json(server, url, promote)
        self.assertEqual(status, 200, state)
        self.assertEqual(state["leader_path"], path)
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        second = self.get_json(server, "/api/sessions")[1]["current"]
        self.assertEqual(self.post_json(server, url, {**promote, "path": second})[0], 409)
        self.assertEqual(self.get_json(server, url)[1]["leader_path"], path)
        for query in ("before=-1", "before=x", "before=2&filter=invalid"):
            self.assertEqual(self.get_json(server, f"{url}/events?{query}")[0], 400)
        page = self.get_json(server, f"{url}/events?before=2")[1]
        events = page["events"]
        assert isinstance(events, list) and isinstance(events[0], dict)
        self.assertEqual(events[0]["kind"], "promote")
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": path})[0], 200)
        self.assertEqual(self.post_json(server, url, {"action": "demote", "path": path})[0], 200)
        self.assertIsNone(self.get_json(server, url)[1]["leader_id"])
        for name in ("lead", "../lead.jsonl", "lead/missing"):
            self.assertEqual(self.get_json(server, f"/api/subagents/history?name={name}")[0], 404)

    def test_brief_is_per_session_and_survives_read_only(self) -> None:
        server = self.start_without_credentials(env={})
        settings = "/api/settings"
        initial = self.post_json(server, settings, {})[1]
        self.assertIs(initial["brief"], False)
        self.assertIs(initial["brief_available"], True)
        for invalid in ("true", None, 1):
            self.assertEqual(self.post_json(server, settings, {"brief": invalid})[0], 400)
        self.assertEqual(
            self.post_json(server, settings, {"brief": True, "management": False})[0], 400
        )
        self.assertIs(self.post_json(server, settings, {"brief": True})[1]["brief"], True)
        path = self.get_json(server, "/api/sessions")[1]["current"]
        self.assertEqual(self.post_json(server, settings, {"approval": "read-only"})[0], 200)
        restricted = self.post_json(server, settings, {})[1]
        self.assertIs(restricted["brief"], True)
        self.assertIs(restricted["brief_available"], True)
        self.assertEqual(self.post_json(server, settings, {"approval": "ask"})[0], 200)
        SessionStore(str(path), cwd=str(self.root)).append_message(
            UserMessage(content="旧问题", timestamp=0)
        )
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        self.assertIs(self.post_json(server, settings, {})[1]["brief"], False)
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": path})[0], 200)
        self.assertIs(self.post_json(server, settings, {})[1]["brief"], True)

    def test_align_is_per_session_and_independent_of_brief(self) -> None:
        server = self.start_without_credentials(env={})
        settings = "/api/settings"
        initial = self.post_json(server, settings, {})[1]
        self.assertIs(initial["align"], False)
        self.assertIs(initial["align_available"], True)
        for invalid in ("true", None, 1):
            self.assertEqual(self.post_json(server, settings, {"align": invalid})[0], 400)
        self.assertEqual(self.post_json(server, settings, {"align": True, "brief": True})[0], 400)
        enabled = self.post_json(server, settings, {"align": True})[1]
        self.assertIs(enabled["align"], True)
        self.assertIs(enabled["brief"], False)
        path = self.get_json(server, "/api/sessions")[1]["current"]
        self.assertEqual(self.post_json(server, settings, {"approval": "read-only"})[0], 200)
        self.assertIs(self.post_json(server, settings, {})[1]["align"], True)
        SessionStore(str(path), cwd=str(self.root)).append_message(
            UserMessage(content="旧问题", timestamp=0)
        )
        self.assertEqual(self.post_json(server, "/api/sessions/new", {})[0], 200)
        self.assertIs(self.post_json(server, settings, {})[1]["align"], False)
        self.assertEqual(self.post_json(server, "/api/sessions/open", {"path": path})[0], 200)
        self.assertIs(self.post_json(server, settings, {"brief": True})[1]["align"], True)
        disabled = self.post_json(server, settings, {"align": False})[1]
        self.assertIs(disabled["align"], False)
        self.assertIs(disabled["brief"], True)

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

    def test_web_reloads_inline_key_without_exposing_it_in_models(self) -> None:
        from tests.test_provider import fake_server, sse

        chunks = sse([{"choices": [{"delta": {"content": "ready"}, "finish_reason": "stop"}]}])
        with fake_server(chunks=chunks) as upstream:
            server = self.start_without_credentials(env={"TAI_TEST_API_KEY": "old-env"})
            config = {"baseUrl": upstream.base_url, "apiKey": "inline-test-value"}
            Path(os.environ["TAO_MODELS_FILE"]).write_text(
                json.dumps({"providers": {DEFAULT_PROVIDER: config}}), encoding="utf-8"
            )
            status, data = self.get_json(server, "/api/models")
            self.assertEqual(status, 200)
            self.assertNotIn("inline-test-value", str(data))
            status, saved = self.post_json(server, "/api/models", {"providers": data["providers"]})
            self.assertEqual(status, 200)
            self.assertNotIn("inline-test-value", str(saved))
            events = EventStream(server)
            self.addCleanup(events.close)
            self.assertEqual(self.post_json(server, "/api/chat", {"text": "hello"})[0], 200)
            events.wait("agent_end")
            self.assertEqual(upstream.auths, ["Bearer inline-test-value"])
            self.assertNotIn("inline-test-value", str(events.snapshot()))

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


class WorkspacePickTest(ServerTest):
    def allow_add(self, server: WebServer) -> None:
        def build(path: Path) -> WebApp:
            del path
            raise AssertionError("选择文件夹不应直接创建工作区")

        server.workspaces.build = build

    def test_pick_does_not_hold_the_workspace_creation_lock(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        folder = self.root / "picked"
        folder.mkdir()
        other = self.root / "other"
        other.mkdir()
        entered = threading.Event()
        release = threading.Event()

        class FakeApp:
            def close(self) -> None:
                return None

        def build_app(path: Path) -> FakeApp:
            del path
            return FakeApp()

        server.workspaces.build = cast(Any, build_app)

        def choose() -> FolderPick:
            entered.set()
            release.wait(timeout=5.0)
            return FolderPick(cancelled=False, path=str(folder))

        picked: list[dict[str, JsonValue]] = []
        failures: list[BaseException] = []

        def run_pick() -> None:
            try:
                picked.append(server.workspaces.pick())
            except BaseException as error:
                failures.append(error)

        opened: list[dict[str, JsonValue]] = []
        open_failures: list[BaseException] = []
        opener: threading.Thread | None = None
        blocked = True
        with mock.patch("app.web.workspaces.pick_folder", side_effect=choose):
            picker = threading.Thread(target=run_pick, daemon=True)
            picker.start()
            try:
                self.assertTrue(entered.wait(timeout=5.0))

                def run_open() -> None:
                    try:
                        opened.append(server.workspaces.open(str(other)))
                    except BaseException as error:
                        open_failures.append(error)

                opener = threading.Thread(target=run_open, daemon=True)
                opener.start()
                opener.join(timeout=2.0)
                blocked = opener.is_alive()
            finally:
                release.set()
                picker.join(timeout=5.0)
                if opener is not None:
                    opener.join(timeout=5.0)
        self.assertFalse(blocked, "选择文件夹时不应占住工作区创建锁")
        self.assertEqual(failures, [])
        self.assertEqual(open_failures, [])
        self.assertEqual(picked, [{"cancelled": False, "path": str(folder)}])
        self.assertEqual(len(opened), 1)
        self.assertIn("id", opened[0])
        self.assertNotEqual(opened[0]["id"], "main")

    def test_pick_returns_selected_directory(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        self.allow_add(server)
        folder = self.root / "other"
        folder.mkdir()
        with mock.patch(
            "app.web.workspaces.pick_folder",
            return_value=FolderPick(cancelled=False, path=str(folder)),
        ):
            status, data = self.post_json(server, "/api/workspaces/pick", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(data, {"cancelled": False, "path": str(folder)})
        rows = self.get_json(server, "/api/workspaces")[1]["workspaces"]
        assert isinstance(rows, list)
        self.assertEqual(len(rows), 1)

    def test_pick_cancel_is_not_an_error(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        self.allow_add(server)
        with mock.patch(
            "app.web.workspaces.pick_folder",
            return_value=FolderPick(cancelled=True, path=None),
        ):
            status, data = self.post_json(server, "/api/workspaces/pick", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(data, {"cancelled": True, "path": None})

    def test_pick_unavailable_returns_the_dialog_error(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        self.allow_add(server)
        message = "当前环境没有图形界面, 无法打开文件夹选择框"
        with mock.patch(
            "app.web.workspaces.pick_folder",
            side_effect=FolderDialogError(message),
        ):
            status, data = self.post_json(server, "/api/workspaces/pick", {})
        self.assertEqual(status, 503)
        self.assertEqual(data["error"], message)

    def test_pick_refuses_when_workspaces_are_disabled(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        with mock.patch("app.web.workspaces.pick_folder") as picked:
            status, data = self.post_json(server, "/api/workspaces/pick", {})
        self.assertEqual(status, 409)
        self.assertIn("未启用多工作区", str(data["error"]))
        picked.assert_not_called()
        self.assertEqual(self.request(server, "GET", "/api/workspaces/pick")[0], 404)
        self.assertEqual(self.post(server, "/api/workspaces", {"id": "0" * 24})[0], 409)

    def test_pick_requires_same_origin_localhost(self) -> None:
        server = self.start(self.runtime(FauxStream([])))
        self.allow_add(server)
        status, _, _ = self.request(
            server,
            "POST",
            "/api/workspaces/pick",
            b"{}",
            {"Origin": "https://other.example"},
        )
        self.assertEqual(status, 403)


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

    def test_workspace_mcp_servers_use_their_own_directory(self) -> None:
        def serve(options: ServeOptions) -> int:
            assert options.workspace_profile is not None
            options.workspace_profile("other")
            return 0

        config = {"mcpServers": {"demo": {"command": "demo"}}}
        with (
            mock.patch("app.main.run_web", serve),
            mock.patch("app.main.load_settings", return_value=config),
            mock.patch("app.main.McpServers") as servers,
        ):
            self.assertEqual(main(["serve", "--cwd", "first"]), 0)
            self.assertEqual(
                [call.kwargs["cwd"] for call in servers.call_args_list],
                [str(Path("first").resolve()), "other"],
            )

    def test_serve_rejects_conflicting_session_flags(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["serve", "--new", "--session", "x.jsonl"])

    def test_serve_options_keep_session_rules(self) -> None:
        options = ServeOptions(
            provider="faux", model="faux-1", session_path="x.jsonl"
        ).repl_options()
        self.assertEqual(options.session_path, "x.jsonl")
        self.assertEqual(options.approval, "workspace-write")

    def test_serve_options_keep_read_only(self) -> None:
        options = ServeOptions(provider="faux", model="faux-1", approval="read-only").repl_options()
        self.assertEqual(options.approval, "read-only")


if __name__ == "__main__":
    unittest.main()
