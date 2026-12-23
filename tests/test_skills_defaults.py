"""技能默认发现的三个外壳自检.

临时 cwd 里放 .agents/skills/demo/SKILL.md, 全局技能根重定向到空的临时目录.
覆盖六类: 默认发现进 Runtime 与提示; .tao/skills 不是默认根; 显式根覆盖
默认; 显式空序列不发现; serve 的 /api/commands; print 与 run 的 skill 工具
真的能取正文.
跑法: uv run pytest tests/test_skills_defaults.py -q --no-cov
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import unittest
from collections.abc import Sequence
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, cast
from unittest import mock

from agent.runtime import Runtime
from agent.skills import SkillCatalog, load_skills
from ai.message import (
    JsonValue,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers.faux import FauxStep, FauxStream
from app.client import Client, ClientError
from app.main import main
from app.print_mode import PrintOptions, run_print
from app.repl import ReplOptions, run_repl
from app.skills import resolve_skills
from app.web import ServeOptions, WebApp, WebServer, run_web

SKILL_BODY = "第一步: 先备份, 再发布."
EXPLICIT_BODY = "显式根正文."

type SkillsOption = SkillCatalog | Sequence[str | Path] | None


class CapturedWebServer:
    """替身服务: 截住 run_web 装配的 WebApp, 不进 serve_forever."""

    instances: ClassVar[list[CapturedWebServer]] = []

    def __init__(self, app: WebApp, *, host: str, port: int) -> None:
        self.app = app
        self.host = host
        self.port = port
        self.served = False
        CapturedWebServer.instances.append(self)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def __enter__(self) -> CapturedWebServer:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.app.close()

    def serve_forever(self) -> None:
        self.served = True


class SkillsDefaultsCase(unittest.TestCase):
    """临时 cwd 加空的全局技能根, 默认发现只可能来自测试写的项目技能."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.cwd = root / "cwd"
        self.cwd.mkdir()
        self.global_skills = root / "global-skills"
        self.global_skills.mkdir()
        patcher = mock.patch("agent.skills.catalog.GLOBAL_SKILLS_DIR", self.global_skills)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- 夹具 ----

    def write_skill(
        self,
        root: Path,
        *,
        name: str = "demo",
        description: str = "演示技能",
        body: str = SKILL_BODY,
    ) -> Path:
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
            encoding="utf-8",
        )
        return root

    def project_skills(self) -> Path:
        """cwd/.agents/skills 放默认技能 demo."""
        return self.write_skill(self.cwd / ".agents" / "skills")

    def data_dir_skills(self) -> Path:
        """数据目录 cwd/.tao/skills 不是默认技能根."""
        return self.write_skill(self.cwd / ".tao" / "skills")

    def explicit_skills(self) -> Path:
        """默认根之外的显式技能根."""
        return self.write_skill(
            self.cwd.parent / "explicit-skills",
            name="explicit",
            description="显式技能",
            body=EXPLICIT_BODY,
        )

    def print_options(self, *, skills: SkillsOption = None) -> PrintOptions:
        return PrintOptions(
            provider="faux",
            model="faux-1",
            prompt="你好",
            cwd=str(self.cwd),
            skills=skills,
        )

    def repl_options(self, *, skills: SkillsOption = None) -> ReplOptions:
        return ReplOptions(provider="faux", model="faux-1", cwd=str(self.cwd), skills=skills)

    def execute_print(self, options: PrintOptions, stream: FauxStream) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(run_print(options, stream=stream, env={}, out=out, err=err))
        return code, out.getvalue(), err.getvalue()

    def execute_repl(self, options: ReplOptions, stream: FauxStream) -> tuple[int, str, str]:
        pending = ["你好", "/quit"]

        def read(prompt: str) -> str:
            del prompt
            if not pending:
                raise EOFError
            return pending.pop(0)

        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(run_repl(options, stream=stream, input_fn=read, out=out, err=err))
        return code, out.getvalue(), err.getvalue()

    def serve_app(self, *, skills: SkillsOption = None) -> WebApp:
        """按 run_web 的装配路径建 WebApp, 替身服务只截住它不真监听."""
        CapturedWebServer.instances.clear()
        options = ServeOptions(
            provider="faux",
            model="faux-1",
            cwd=str(self.cwd),
            skills=skills,
        )
        with mock.patch("app.web.server.WebServer", CapturedWebServer):
            code = run_web(
                options,
                stream=FauxStream([]),
                out=io.StringIO(),
                err=io.StringIO(),
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(CapturedWebServer.instances), 1)
        self.assertTrue(CapturedWebServer.instances[0].served)
        return CapturedWebServer.instances[0].app

    # ---- 断言面 ----

    def surface(self, stream: FauxStream) -> tuple[set[str], dict[str, str | None]]:
        """一次请求里模型看到的工具名与系统提示段."""
        self.assertTrue(stream.requests)
        request = stream.requests[0]
        declarations = {declaration.name for declaration in request.tools}
        system = request.messages[0]
        if not isinstance(system, SystemMessage):
            self.fail("请求首条消息应为 SystemMessage")
        return declarations, dict(system.sections or {})

    def skills_text(self, sections: dict[str, str | None]) -> str:
        return sections.get("skills") or ""

    def start_http(self, runtime: Runtime) -> WebServer:
        app = WebApp(runtime, provider="faux", model="faux-1")
        server = WebServer(app, port=0)
        threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="test-skills-http",
            daemon=True,
        ).start()
        self.addCleanup(self.stop_http, server)
        return server

    def stop_http(self, server: WebServer) -> None:
        server.shutdown()
        server.server_close()

    def command_entries(self, server: WebServer) -> list[dict[str, JsonValue]]:
        connection = HTTPConnection("127.0.0.1", server.port, timeout=5.0)
        try:
            connection.request("GET", "/api/commands")
            response = connection.getresponse()
            status = response.status
            raw = response.read()
        finally:
            connection.close()
        self.assertEqual(status, 200)
        payload = cast(dict[str, JsonValue], json.loads(raw))
        return [
            cast(dict[str, JsonValue], entry)
            for entry in cast(list[JsonValue], payload["commands"])
        ]

    def skill_results(self, messages: Sequence[object]) -> list[ToolResultMessage]:
        return [message for message in messages if isinstance(message, ToolResultMessage)]


class DefaultDiscoveryTest(SkillsDefaultsCase):
    """不给 skills 时按默认根发现, 项目技能进 Runtime, 提示与命令表."""

    def test_print_discovers_project_skills(self) -> None:
        self.project_skills()
        stream = FauxStream([FauxStep(text="好")])
        code, out, err = self.execute_print(self.print_options(), stream)
        self.assertEqual(code, 0)
        self.assertEqual((out, err), ("好\n", ""))
        names, sections = self.surface(stream)
        self.assertIn("skill", names)
        self.assertIn("- demo: 演示技能", self.skills_text(sections))

    def test_run_discovers_project_skills(self) -> None:
        self.project_skills()
        stream = FauxStream([FauxStep(text="好")])
        code, _, _ = self.execute_repl(self.repl_options(), stream)
        self.assertEqual(code, 0)
        names, sections = self.surface(stream)
        self.assertIn("skill", names)
        self.assertIn("- demo: 演示技能", self.skills_text(sections))

    def test_serve_discovers_project_skills(self) -> None:
        self.project_skills()
        app = self.serve_app()
        catalog = app.runtime.skills
        if catalog is None:
            self.fail("serve 的 Runtime 应加载默认技能目录")
        self.assertIn("demo", catalog.by_name)
        self.assertIn("/demo", [entry.name for entry in app.commands()])

    def test_data_dir_skills_are_not_a_default_root(self) -> None:
        self.data_dir_skills()
        stream = FauxStream([FauxStep(text="好")])
        code, _, _ = self.execute_print(self.print_options(), stream)
        self.assertEqual(code, 0)
        self.assertNotIn("demo", self.skills_text(self.surface(stream)[1]))

    def test_serve_does_not_discover_data_dir_skills(self) -> None:
        self.data_dir_skills()
        app = self.serve_app()
        catalog = app.runtime.skills
        if catalog is None:
            self.fail("serve 的 Runtime 应加载默认技能目录")
        self.assertNotIn("demo", catalog.by_name)
        self.assertNotIn("/demo", [entry.name for entry in app.commands()])


class ExplicitRootsTest(SkillsDefaultsCase):
    """显式根覆盖默认发现; 已加载目录原样交付; CLI 只在给了 --skills 时传序列."""

    def test_explicit_roots_override_default_discovery(self) -> None:
        self.project_skills()
        explicit = self.explicit_skills()
        stream = FauxStream([FauxStep(text="好")])
        code, _, _ = self.execute_print(self.print_options(skills=(str(explicit),)), stream)
        self.assertEqual(code, 0)
        names, sections = self.surface(stream)
        self.assertIn("skill", names)
        text = self.skills_text(sections)
        self.assertIn("- explicit: 显式技能", text)
        self.assertNotIn("demo", text)

    def test_loaded_catalog_is_used_as_is(self) -> None:
        self.project_skills()
        catalog = load_skills([self.explicit_skills()])
        self.assertIs(resolve_skills(catalog, cwd=str(self.cwd)), catalog)
        stream = FauxStream([FauxStep(text="好")])
        code, _, _ = self.execute_print(self.print_options(skills=catalog), stream)
        self.assertEqual(code, 0)
        text = self.skills_text(self.surface(stream)[1])
        self.assertIn("- explicit: 显式技能", text)
        self.assertNotIn("demo", text)

    def test_main_passes_none_without_the_skills_flag(self) -> None:
        printed: list[PrintOptions] = []
        replayed: list[ReplOptions] = []
        served: list[ServeOptions] = []

        async def fake_print(options: PrintOptions) -> int:
            printed.append(options)
            return 0

        async def fake_repl(options: ReplOptions) -> int:
            replayed.append(options)
            return 0

        def fake_serve(options: ServeOptions) -> int:
            served.append(options)
            return 0

        with (
            mock.patch("app.main.run_print", fake_print),
            mock.patch("app.main.run_repl", fake_repl),
            mock.patch("app.main.run_web", fake_serve),
        ):
            self.assertEqual(main(["print", "你好"]), 0)
            self.assertEqual(main(["run"]), 0)
            self.assertEqual(main(["serve"]), 0)
        self.assertIsNone(printed[0].skills)
        self.assertIsNone(replayed[0].skills)
        self.assertIsNone(served[0].skills)

    def test_main_passes_given_skill_roots_as_a_tuple(self) -> None:
        printed: list[PrintOptions] = []

        async def fake_print(options: PrintOptions) -> int:
            printed.append(options)
            return 0

        with mock.patch("app.main.run_print", fake_print):
            code = main(["print", "你好", "--skills", "a", "--skills", "b"])
        self.assertEqual(code, 0)
        self.assertEqual(printed[0].skills, ("a", "b"))


class EmptyRootsTest(SkillsDefaultsCase):
    """显式空序列表示不发现任何技能, 默认根不参与."""

    def test_resolve_empty_sequence_skips_default_roots(self) -> None:
        self.project_skills()
        catalog = resolve_skills((), cwd=str(self.cwd))
        self.assertEqual(catalog.skills, ())

    def test_print_with_empty_sequence_does_not_discover(self) -> None:
        self.project_skills()
        stream = FauxStream([FauxStep(text="好")])
        code, _, _ = self.execute_print(self.print_options(skills=()), stream)
        self.assertEqual(code, 0)
        names, sections = self.surface(stream)
        self.assertIn("skill", names)
        self.assertEqual(self.skills_text(sections), "")

    def test_run_with_empty_sequence_does_not_discover(self) -> None:
        self.project_skills()
        stream = FauxStream([FauxStep(text="好")])
        code, _, _ = self.execute_repl(self.repl_options(skills=()), stream)
        self.assertEqual(code, 0)
        names, sections = self.surface(stream)
        self.assertIn("skill", names)
        self.assertEqual(self.skills_text(sections), "")

    def test_serve_with_empty_sequence_has_no_skill_commands(self) -> None:
        self.project_skills()
        app = self.serve_app(skills=())
        entries = app.commands()
        self.assertEqual({entry.kind for entry in entries}, {"builtin", "extension"})
        self.assertEqual([entry for entry in entries if entry.kind == "skill"], [])


class ServeCommandsTest(SkillsDefaultsCase):
    """/api/commands 把默认技能列成 /<名字>, 工具名不进这个表."""

    def test_command_hints_and_user_invocation_policy_match_actual_model_input(self) -> None:
        root = self.cwd / ".agents" / "skills"
        root.mkdir(parents=True)
        (root / "manual.md").write_text(
            "---\ndescription: 手动技能\nargument-hint: '[目标]'\n"
            "disable-model-invocation: true\n---\n手动正文",
            encoding="utf-8",
        )
        (root / "auto.md").write_text(
            "---\ndescription: 自动技能\nuser-invocable: false\n---\n自动正文",
            encoding="utf-8",
        )
        stream = FauxStream([FauxStep(text="好")])
        runtime = Runtime(
            provider="faux", model="faux-1", cwd=str(self.cwd), stream=stream, skills=[root]
        )
        server = self.start_http(runtime)
        entries = [e for e in self.command_entries(server) if e["kind"] == "skill"]
        self.assertEqual(
            entries,
            [
                {
                    "name": "/manual",
                    "kind": "skill",
                    "description": "手动技能",
                    "argument_hint": "[目标]",
                }
            ],
        )
        client = Client(server.url)
        session = client.snapshot().session_id
        with self.assertRaisesRegex(ClientError, "未知技能: auto.*可用 manual"):
            client.start(session, "/skill:auto")
        text = "检查 /manual 目标 /auto"
        turn = client.start(session, text)
        self.assertEqual(list(client.events(turn))[-1].type, "done")
        self.assertEqual(len(stream.requests), 1)
        user = [m for m in stream.requests[0].messages if isinstance(m, UserMessage)][-1]
        self.assertEqual(user.content, f"手动正文\n\n{text}")
        self.assertEqual(client.snapshot().messages[0]["text"], text)

    def test_api_commands_lists_the_default_skill_but_no_tools(self) -> None:
        self.project_skills()
        app = self.serve_app()
        server = self.start_http(app.runtime)
        entries = self.command_entries(server)
        names = [cast(str, entry["name"]) for entry in entries]
        kinds = {cast(str, entry["kind"]) for entry in entries}
        self.assertIn("/demo", names)
        self.assertIn("skill", kinds)
        for tool_name in ("read", "write", "edit", "bash", "skill"):
            self.assertNotIn(tool_name, names)


class SkillToolTest(SkillsDefaultsCase):
    """print 与 run 挂上的 skill 工具按名字返回默认技能正文."""

    def test_print_skill_tool_returns_the_discovered_body(self) -> None:
        self.project_skills()
        call = ToolCall(id="c1", name="skill", arguments={"name": "demo"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="读完了")]
        )
        code, _, err = self.execute_print(self.print_options(), stream)
        self.assertEqual(code, 0)
        self.assertIn("[tool] skill ok", err)
        results = self.skill_results(stream.requests[1].messages)
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].is_error)
        text = "".join(block.text for block in results[0].content if isinstance(block, TextContent))
        self.assertEqual(text, SKILL_BODY)

    def test_run_skill_tool_returns_the_discovered_body(self) -> None:
        self.project_skills()
        call = ToolCall(id="c1", name="skill", arguments={"name": "demo"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="读完了")]
        )
        code, _, err = self.execute_repl(self.repl_options(), stream)
        self.assertEqual(code, 0)
        self.assertIn("[tool] skill ok", err)
        results = self.skill_results(stream.requests[1].messages)
        self.assertEqual(len(results), 1)
        text = "".join(block.text for block in results[0].content if isinstance(block, TextContent))
        self.assertEqual(text, SKILL_BODY)


if __name__ == "__main__":
    unittest.main()
