"""Web 与 TUI 设置必须跟 UI_SETTINGS 清单同步, 避免只改一边."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import unittest
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, cast
from unittest import mock

from ai.message import JsonValue
from ai.providers.faux import FauxStep, FauxStream
from app.main import DEFAULT_MODEL, DEFAULT_PROVIDER
from app.repl import ReplOptions, run_repl
from app.settings import UI_SETTINGS, load_settings, save_defaults
from app.tui import _Screen
from app.web import ServeOptions, WebApp, WebServer, run_web
from tests.test_tui import IDLE, Interactive

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "app" / "static"
SETTINGS_PARAGRAPH_CLASSES = frozenset(
    {"settings__eyebrow", "settings__section-title", "settings__error"}
)
MAX_SETTINGS_TEXT_LENGTH = 20


class _SettingsDialogScan(HTMLParser):
    """收集设置弹窗里的段落 class 与文本节点, 防止设置页再堆说明文字."""

    def __init__(self) -> None:
        super().__init__()
        self.inside = False
        self.in_side = False
        self.collecting_eyebrow = False
        self.eyebrow = ""
        self.paragraphs: list[str] = []
        self.eyebrows: list[tuple[bool, str]] = []
        self.texts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        mapping = dict(attrs)
        if tag == "dialog" and mapping.get("id") == "settings-panel":
            self.inside = True
            return
        if not self.inside:
            return
        classes = (mapping.get("class") or "").split()
        if tag == "aside":
            self.in_side = "settings__side" in classes
        if tag == "p":
            self.paragraphs.append(mapping.get("class") or "")
            if "settings__eyebrow" in classes:
                self.collecting_eyebrow = True
                self.eyebrow = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "dialog" and self.inside:
            self.inside = False
        if tag == "aside":
            self.in_side = False
        if tag == "p" and self.collecting_eyebrow:
            self.eyebrows.append((self.in_side, self.eyebrow.strip()))
            self.collecting_eyebrow = False

    def handle_data(self, data: str) -> None:
        if self.inside and data.strip():
            self.texts.append(data.strip())
            if self.collecting_eyebrow:
                self.eyebrow += data.strip()


def _web_keys(payload: dict[str, object], key: str) -> bool:
    return key in payload or f"default_{key}" in payload


class KeepOpenServer:
    instances: ClassVar[list[KeepOpenServer]] = []

    def __init__(self, app: object, *, host: str, port: int) -> None:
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


class SettingsRegistryTest(unittest.TestCase):
    def test_registry_lists_approval_and_sandbox_for_web_and_tui(self) -> None:
        keys = {item.key: item for item in UI_SETTINGS}
        self.assertEqual(keys["file_viewer"].surfaces, ("web",))
        self.assertIn("approval", keys)
        self.assertIn("auto_review", keys)
        self.assertIn("sandbox", keys)
        self.assertIn("worktree", keys)
        self.assertIn("changeset_auto", keys)
        self.assertEqual(keys["sandbox"].kind, "toggle")
        self.assertEqual(keys["sandbox"].default, False)
        self.assertEqual(keys["auto_review"].kind, "toggle")
        self.assertEqual(keys["auto_review"].default, False)
        self.assertEqual(keys["worktree"].kind, "select")
        self.assertEqual(keys["worktree"].default, "workspace")
        self.assertEqual(keys["changeset_auto"].kind, "toggle")
        self.assertEqual(keys["changeset_auto"].default, False)
        self.assertEqual(keys["approval"].surfaces, ("web", "tui"))
        self.assertEqual(keys["auto_review"].surfaces, ("web", "tui"))
        self.assertEqual(keys["sandbox"].surfaces, ("web", "tui"))
        self.assertEqual(keys["worktree"].surfaces, ("web", "tui"))
        self.assertEqual(keys["changeset_auto"].surfaces, ("web", "tui"))

    def test_web_settings_dialog_has_no_explanatory_copy(self) -> None:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        scan = _SettingsDialogScan()
        scan.feed(html)
        self.assertTrue(scan.paragraphs, "未在 index.html 找到 settings-panel")
        self.assertEqual(set(scan.paragraphs), SETTINGS_PARAGRAPH_CLASSES)
        self.assertEqual(scan.eyebrows, [(True, "设置")], "设置标签只在左侧栏顶部出现一次")
        self.assertTrue(scan.texts, "设置弹窗没有可读文本")
        too_long = [text for text in scan.texts if len(text) > MAX_SETTINGS_TEXT_LENGTH]
        self.assertEqual(too_long, [], "设置页出现大段说明文字")

    def test_save_defaults_persists_sandbox(self) -> None:
        with TemporaryDirectory() as raw:
            path = Path(raw) / "settings.json"
            with mock.patch("app.settings.settings_file", return_value=path):
                save_defaults(sandbox=True)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["sandbox"], True)
                save_defaults(sandbox=False)
                self.assertEqual(load_settings()["sandbox"], False)


class SettingsParityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.enterContext(
            mock.patch("agent.session.sessions_dir", return_value=self.root / ".tao" / "sessions")
        )

    def start_server(self) -> WebServer:
        KeepOpenServer.instances.clear()
        err = io.StringIO()
        options = ServeOptions(provider=DEFAULT_PROVIDER, model=DEFAULT_MODEL, cwd=str(self.root))
        with mock.patch("app.web.server.WebServer", KeepOpenServer):
            code = run_web(options, env={}, out=io.StringIO(), err=err)
        self.assertEqual(code, 0, err.getvalue())
        app = KeepOpenServer.instances[0].app
        server = WebServer(cast(WebApp, app), port=0)
        threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="test-settings-parity",
            daemon=True,
        ).start()
        self.addCleanup(self.stop_server, server)
        return server

    def stop_server(self, server: WebServer) -> None:
        server.shutdown()
        server.server_close()

    def request(
        self, server: WebServer, method: str, path: str, payload: object = None
    ) -> tuple[int, dict[str, JsonValue] | bytes]:
        import http.client

        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5.0)
        try:
            body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            if path.startswith("/api/"):
                return response.status, cast(dict[str, JsonValue], json.loads(raw))
            return response.status, raw
        finally:
            connection.close()

    def api(
        self, server: WebServer, method: str, path: str, payload: object = None
    ) -> tuple[int, dict[str, JsonValue]]:
        status, body = self.request(server, method, path, payload)
        self.assertIsInstance(body, dict)
        return status, cast(dict[str, JsonValue], body)

    def test_web_settings_cover_registry(self) -> None:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        server = self.start_server()
        status, payload = self.api(server, "POST", "/api/settings", {})
        self.assertEqual(status, 200)
        get_status, get_payload = self.api(server, "GET", "/api/settings")
        self.assertEqual(get_status, 200)
        for spec in UI_SETTINGS:
            if "web" not in spec.surfaces:
                continue
            if spec.key == "file_viewer":
                self.assertIn('postJson("/api/files/settings",', script)
            else:
                self.assertTrue(_web_keys(cast(dict[str, object], payload), spec.key), spec.key)
                self.assertTrue(_web_keys(cast(dict[str, object], get_payload), spec.key), spec.key)
            marker = f'data-setting="{spec.key}"'
            self.assertIn(marker, html, f"设置页缺少 {marker}")
            self.assertIn(spec.key, script, f"app.js 未读写设置 {spec.key}")

    def test_auto_title_settings_update_runtime_and_file(self) -> None:
        server = self.start_server()
        status, data = self.api(
            server, "POST", "/api/settings", {"auto_title": True, "auto_title_rounds": 4}
        )
        self.assertEqual(status, 200)
        self.assertIs(data["auto_title"], True)
        self.assertEqual(data["auto_title_rounds"], 4)
        self.assertEqual(server.app.runtime.auto_title_rounds, 4)
        self.assertEqual(load_settings()["auto_title"], True)
        self.assertEqual(load_settings()["auto_title_rounds"], 4)
        status, data = self.api(server, "POST", "/api/settings", {"auto_title": False})
        self.assertEqual(status, 200)
        self.assertIs(data["auto_title"], False)
        self.assertIsNone(server.app.runtime.auto_title_rounds)
        bad_rounds = self.api(server, "POST", "/api/settings", {"auto_title_rounds": 0})
        self.assertEqual(bad_rounds[0], 400)
        bad_flag = self.api(server, "POST", "/api/settings", {"auto_title": "yes"})
        self.assertEqual(bad_flag[0], 400)

    def test_sandbox_updates_web_state_and_settings_file(self) -> None:
        server = self.start_server()
        self.assertIs(self.api(server, "POST", "/api/settings", {})[1]["sandbox"], False)
        status, data = self.api(server, "POST", "/api/settings", {"sandbox": True})
        self.assertEqual(status, 200)
        self.assertIs(data["sandbox"], True)
        self.assertIs(data["default_sandbox"], True)
        self.assertIs(server.app._sandbox, True)
        self.assertEqual(load_settings()["sandbox"], True)
        output = self.api(server, "POST", "/api/chat", {"text": "/settings"})[1]["output"]
        self.assertIn("sandbox: 开", cast(str, output))
        status, data = self.api(server, "POST", "/api/settings", {"sandbox": False})
        self.assertEqual(status, 200)
        self.assertIs(data["sandbox"], False)
        self.assertEqual(load_settings()["sandbox"], False)
        self.assertEqual(self.api(server, "POST", "/api/settings", {"sandbox": "yes"})[0], 400)

    def test_tui_settings_cover_registry(self) -> None:
        server = self.start_server()
        shown = cast(str, self.api(server, "POST", "/api/chat", {"text": "/settings"})[1]["output"])
        service = Interactive(IDLE)
        screen = _Screen(service.current)
        self.assertEqual(screen._submit(service, "/settings"), "完成")
        self.assertEqual(service.requests[-1], ("existing", "/settings"))
        current = self.api(server, "POST", "/api/settings", {})[1]
        commands = {
            "approval": "/settings approval allow",
            "auto_review": "/settings auto_review on",
            "sandbox": "/settings sandbox on",
            "auto_title": "/settings auto_title on",
            "auto_title_rounds": "/settings auto_title_rounds 2",
            "worktree": "/settings worktree home",
            "output_language": "/settings output_language en",
            "changeset_auto": "/settings changeset_auto on",
            "thinking": "/settings thinking high",
            "provider": f"/settings model {current['provider']}/{current['model']}",
            "model": f"/settings model {current['provider']}/{current['model']}",
            "format": "",
        }
        for spec in UI_SETTINGS:
            if "tui" not in spec.surfaces:
                continue
            self.assertIn(f"{spec.key}:", shown, f"TUI /settings 未显示 {spec.key}")
            command = commands[spec.key]
            self.assertTrue(command, f"缺少 {spec.key} 的 TUI 命令")
            screen._submit(service, command)
            self.assertEqual(service.requests[-1], ("existing", command))
            status, payload = self.api(server, "POST", "/api/chat", {"text": command})
            self.assertEqual(status, 200, payload)
        settings = self.api(server, "POST", "/api/settings", {})[1]
        self.assertEqual(settings["approval"], "allow")
        self.assertIs(settings["auto_review"], True)
        self.assertIs(settings["sandbox"], True)
        self.assertIs(settings["auto_title"], True)
        self.assertEqual(settings["auto_title_rounds"], 2)
        self.assertEqual(settings["worktree"], "home")
        self.assertEqual(settings["output_language"], "en")
        self.assertIs(settings["changeset_auto"], True)
        self.assertEqual(settings["thinking"], "high")
        self.assertEqual(settings["provider"], current["provider"])
        self.assertEqual(settings["model"], current["model"])
        self.assertEqual(load_settings()["sandbox"], True)
        self.assertEqual(load_settings()["worktree"], "home")
        self.assertIs(load_settings()["changeset_auto"], True)
        self.assertIs(load_settings()["auto_review"], True)

    def test_worktree_setting_updates_state_and_file(self) -> None:
        server = self.start_server()
        initial = self.api(server, "POST", "/api/settings", {})[1]
        self.assertEqual(initial["worktree"], "workspace")
        status, data = self.api(server, "POST", "/api/settings", {"worktree": "home"})
        self.assertEqual(status, 200)
        self.assertEqual(data["worktree"], "home")
        self.assertEqual(load_settings()["worktree"], "home")
        self.assertEqual(
            self.api(server, "POST", "/api/settings", {"worktree": "elsewhere"})[0], 400
        )
        status, data = self.api(server, "POST", "/api/settings", {"worktree": "workspace"})
        self.assertEqual(status, 200)
        self.assertEqual(data["worktree"], "workspace")
        self.assertEqual(load_settings()["worktree"], "workspace")

    def test_repl_settings_toggle_sandbox(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        lines = iter(["/settings", "/settings sandbox on", "/settings", "/quit"])

        def read(_prompt: str) -> str:
            try:
                return next(lines)
            except StopIteration as error:
                raise EOFError from error

        options = ReplOptions(
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            approval="allow",
        )
        code = asyncio.run(
            run_repl(
                options,
                stream=FauxStream([FauxStep(text="ok")]),
                input_fn=read,
                out=out,
                err=err,
            )
        )
        self.assertEqual(code, 0, err.getvalue())
        text = out.getvalue()
        self.assertIn("sandbox: 关\n", text)
        self.assertIn("sandbox: 开\n", text)
        self.assertIs(load_settings()["sandbox"], True)

    def test_repl_settings_auto_title(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        lines = iter(
            ["/settings auto_title on", "/settings auto_title_rounds 5", "/settings", "/quit"]
        )

        def read(_prompt: str) -> str:
            try:
                return next(lines)
            except StopIteration as error:
                raise EOFError from error

        options = ReplOptions(
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            approval="allow",
        )
        code = asyncio.run(
            run_repl(
                options,
                stream=FauxStream([FauxStep(text="ok")]),
                input_fn=read,
                out=out,
                err=err,
            )
        )
        self.assertEqual(code, 0, err.getvalue())
        text = out.getvalue()
        self.assertIn("auto_title: 开\n", text)
        self.assertIn("auto_title_rounds: 5\n", text)
        self.assertEqual(load_settings()["auto_title"], True)
        self.assertEqual(load_settings()["auto_title_rounds"], 5)
