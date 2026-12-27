"""行式 REPL 自检. 用脚本化 input_fn 与 FauxStream 注入, 不碰真网络.

覆盖: 多轮历史, 退出命令, EOF, 空行, 工具事件走 err, 缺省新建会话与
--continue/--session/--new 的取路, 运行失败不退出 REPL, 凭据问题退出 2,
Ctrl+C 中止当前轮, CLI 参数装配.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import textwrap
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent.permissions import ApprovalMode
from agent.session import JsonlBackend, SessionStore, session_id_from_path, workspace_sessions_dir
from ai.message import AssistantMessage, TextContent, ToolCall, UserMessage
from ai.providers.config import ProviderError
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamFn, StreamRequest
from app.agents import build_general_agent, resolve_agent_skills, resolve_profile
from app.main import DEFAULT_MODEL, DEFAULT_PROVIDER, build_parser, main
from app.print_mode import PrintOptions
from app.repl import (
    ReplOptions,
    _dispatch,
    _new_session_path,
    _Settings,
    repl_banner,
    repl_prompt,
    run_repl,
)


def scripted_input(lines: list[str]) -> tuple[Callable[[str], str], list[str]]:
    """按脚本逐行返回; 脚本用尽后抛 EOFError. 返回读取函数与收到的 prompt."""
    pending = list(lines)
    prompts: list[str] = []

    def read(prompt: str) -> str:
        prompts.append(prompt)
        if not pending:
            raise EOFError
        return pending.pop(0)

    return read, prompts


class InterruptingStream:
    """第一次请求就抛 KeyboardInterrupt, 模拟流中被 Ctrl+C 打断."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, request: StreamRequest) -> Iterator[StreamChunk]:
        del request
        self.calls += 1
        raise KeyboardInterrupt


def assistant_texts(messages: Sequence[object]) -> list[str]:
    """从请求消息里取助手文本块, 用来断言上一轮回答进了下一轮请求."""
    return [
        block.text
        for message in messages
        if isinstance(message, AssistantMessage)
        for block in message.content
        if isinstance(block, TextContent)
    ]


class ReplTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.enterContext(
            mock.patch("agent.session.sessions_dir", return_value=self.root / ".tao" / "sessions")
        )
        self.sessions_dir = workspace_sessions_dir(self.root / ".tao" / "sessions", self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def options(
        self,
        *,
        provider: str = "faux",
        model: str = "faux-1",
        session_path: str | None = None,
        continue_latest: bool = False,
        new_session: bool = False,
        approval: ApprovalMode = "ask",
        extensions: Sequence[str] = (),
    ) -> ReplOptions:
        return ReplOptions(
            provider=provider,
            model=model,
            session_path=session_path,
            continue_latest=continue_latest,
            new_session=new_session,
            cwd=str(self.root),
            system="你是测试助手.",
            approval=approval,
            extensions=tuple(extensions),
        )

    def write_extension(self, name: str) -> Path:
        directory = self.root / "ext"
        directory.mkdir(exist_ok=True)
        path = directory / "commands.py"
        path.write_text(
            textwrap.dedent(
                f"""
                from agent.extensions import RegisteredCommand


                def handler(args: str) -> str:
                    return "{name} " + args


                def activate(api) -> None:
                    api.register_command(
                        RegisteredCommand(name="{name}", description="测试命令", handler=handler)
                    )
                """
            ).lstrip(),
            encoding="utf-8",
        )
        return path

    def session_files(self) -> list[Path]:
        """工作区目录里落下的会话文件, 按文件名排序."""
        return sorted(self.sessions_dir.glob("*.jsonl"))

    def execute(
        self,
        options: ReplOptions,
        lines: list[str],
        stream: StreamFn | None = None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str, list[str]]:
        input_fn, prompts = scripted_input(lines)
        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(
            run_repl(options, stream=stream, env=env, input_fn=input_fn, out=out, err=err)
        )
        return code, out.getvalue(), err.getvalue(), prompts

    def test_second_turn_sees_the_first_turn(self) -> None:
        stream = FauxStream([FauxStep(text="答一"), FauxStep(text="答二")])
        code, out, err, prompts = self.execute(
            self.options(), ["第一问", "第二问", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "答一\n答二\n")
        self.assertEqual(err, "")
        self.assertEqual(prompts, [repl_prompt()] * 3)
        self.assertEqual(len(stream.requests), 2)
        second = stream.requests[1].messages
        self.assertIn("第一问", [m.content for m in second if isinstance(m, UserMessage)])
        self.assertIn("答一", assistant_texts(second))

    def test_quit_commands_exit_without_running(self) -> None:
        for command in ("/quit", "/exit", "exit"):
            with self.subTest(command=command):
                stream = FauxStream([FauxStep(text="不该出现")])
                code, out, err, prompts = self.execute(self.options(), [command, "第二行"], stream)
                self.assertEqual(code, 0)
                self.assertEqual(out, "")
                self.assertEqual(err, "")
                self.assertEqual(prompts, [repl_prompt()])
                self.assertEqual(stream.requests, [])

    def test_eof_exits_zero_without_running(self) -> None:
        stream = FauxStream([])
        code, out, err, prompts = self.execute(self.options(), [], stream)
        self.assertEqual(code, 0)
        self.assertEqual((out, err, prompts), ("", "", [repl_prompt()]))
        self.assertEqual(stream.requests, [])

    def test_blank_lines_are_ignored(self) -> None:
        stream = FauxStream([FauxStep(text="好")])
        code, out, _, _ = self.execute(self.options(), ["", "   ", "\t", "你好", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "好\n")
        self.assertEqual(len(stream.requests), 1)
        last = stream.requests[0].messages[-1]
        assert isinstance(last, UserMessage)
        self.assertEqual(last.content, "你好")

    def test_tool_events_go_to_err(self) -> None:
        note = self.root / "note.txt"
        note.write_text("第一行\n", encoding="utf-8")
        call = ToolCall(id="call-read", name="read", arguments={"path": str(note)})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="读完了")]
        )
        code, out, err, _ = self.execute(self.options(), ["读一下", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n读完了\n")
        self.assertIn("[tool] read\n", err)
        self.assertIn("[tool] read ok\n", err)

    def test_compact_does_not_submit_a_turn(self) -> None:
        stream = FauxStream([FauxStep(text=t) for t in ("答复", "精简目标", "继续")])
        code, out, _, _ = self.execute(
            self.options(), ["/compact", "开始" * 300, "/compact", "下一步", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertIn("暂无可压缩的历史", out)
        self.assertIn("模型摘要", out)
        self.assertEqual(len(stream.requests), 3)
        self.assertEqual(stream.requests[1].tools, [])
        self.assertIn("精简目标", str(stream.requests[-1].messages))
        self.assertIn("(previous conversation summary)", str(stream.requests[-1].messages))

    def test_reload_rereads_extension_files_without_a_turn(self) -> None:
        extension = self.write_extension("first")
        pending = ["/commands", "/reload", "/commands", "/quit"]

        def read(_prompt: str) -> str:
            if not pending:
                raise EOFError
            line = pending.pop(0)
            if line == "/reload":
                self.write_extension("second")
            return line

        out, err = io.StringIO(), io.StringIO()
        code = asyncio.run(
            run_repl(
                self.options(extensions=(str(extension.parent),)),
                stream=FauxStream([]),
                input_fn=read,
                out=out,
                err=err,
            )
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        before, _, after = out.getvalue().partition("已重新加载扩展与技能\n")
        self.assertIn("first  测试命令", before)
        self.assertIn("second  测试命令", after)
        self.assertNotIn("first", after)

    def test_reload_dispatch_returns_the_rebuilt_runtime(self) -> None:
        extension = self.write_extension("first")
        options = ReplOptions(
            provider="faux",
            model="faux-1",
            cwd=str(self.root),
            session_path=str(self.root / "session.jsonl"),
            extensions=(str(extension.parent),),
        )
        stream = FauxStream([])
        profile = resolve_profile(options.agent, options.cwd)
        skills = resolve_agent_skills(profile, options.skills, cwd=options.cwd)
        runtime = build_general_agent(
            profile=profile,
            stream=stream,
            provider=options.provider,
            model=options.model,
            cwd=options.cwd,
            extensions=options.extensions,
            skills=skills,
            session=SessionStore(options.session_path or "", cwd=options.cwd),
        )
        settings = _Settings(
            provider=options.provider,
            model=options.model,
            options=options,
            stream=stream,
            session_path=options.session_path,
            profile=profile,
            skills=skills,
        )
        self.write_extension("second")
        out, err = io.StringIO(), io.StringIO()
        action, rebuilt = asyncio.run(_dispatch("/reload", runtime, settings, out, err))
        self.assertEqual(action, "handled")
        self.assertIsNot(rebuilt, runtime)
        self.assertEqual(out.getvalue(), "已重新加载扩展与技能\n")
        self.assertEqual(err.getvalue(), "")
        commands = rebuilt.extensions.commands() if rebuilt.extensions else {}
        self.assertIn("second", commands)
        self.assertNotIn("first", commands)
        out, err = io.StringIO(), io.StringIO()
        action, same = asyncio.run(_dispatch("/reload", rebuilt, settings, out, err, running=True))
        self.assertEqual(action, "handled")
        self.assertIs(same, rebuilt)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "请在本轮结束后重新加载\n")

    def test_help_lists_commands_without_running(self) -> None:
        code, out, err, prompts = self.execute(self.options(), ["/help", "/quit"], FauxStream([]))
        self.assertEqual(code, 0)
        self.assertIn("/quit", out)
        self.assertIn("Ctrl+C", out)
        self.assertEqual(err, "")
        self.assertEqual(prompts, [repl_prompt()] * 2)

    def test_default_session_gets_a_timestamped_file(self) -> None:
        stream = FauxStream([FauxStep(text="记住了")])
        code, _, _, _ = self.execute(self.options(), ["记住", "/quit"], stream)
        files = self.session_files()
        self.assertEqual(code, 0)
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^\d{8}-\d{6}-[0-9a-f]{32}\.jsonl$")
        store = SessionStore(files[0], cwd=str(self.root))
        self.assertGreaterEqual(len(store.messages()), 2)
        # 文件头里的会话 id 与文件名尾段一致.
        header = store.header
        self.assertIsNotNone(header)
        assert header is not None
        self.assertEqual(header.id, session_id_from_path(files[0]))
        self.assertEqual(header.id, files[0].stem.rsplit("-", 1)[1])

    def test_consecutive_default_runs_do_not_share_a_file(self) -> None:
        first = FauxStream([FauxStep(text="一")])
        second = FauxStream([FauxStep(text="二")])
        self.assertEqual(self.execute(self.options(), ["第一问", "/quit"], first)[0], 0)
        self.assertEqual(self.execute(self.options(), ["第二问", "/quit"], second)[0], 0)
        files = self.session_files()
        self.assertEqual(len(files), 2)
        self.assertNotEqual(files[0].name, files[1].name)
        # 第二轮从空会话开始, 看不到第一轮的问题.
        self.assertEqual(
            [m.content for m in second.requests[0].messages if isinstance(m, UserMessage)],
            ["第二问"],
        )

    def test_continue_resumes_the_latest_session_file(self) -> None:
        directory = self.sessions_dir
        older = directory / "20200101-000000.jsonl"
        newer = directory / "20200102-000000.jsonl"
        for path, question in ((older, "旧问"), (newer, "新问")):
            code, _, _, _ = self.execute(
                self.options(session_path=str(path)),
                [question, "/quit"],
                FauxStream([FauxStep(text="答")]),
            )
            self.assertEqual(code, 0)
        # 文件名时间戳新的那个文件, 即使旧文件名文件的 mtime 更晚.
        os.utime(older, (4_000_000_000, 4_000_000_000))
        stream = FauxStream([FauxStep(text="续答")])
        code, _, _, _ = self.execute(self.options(continue_latest=True), ["再问", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [older, newer])
        texts = [m.content for m in stream.requests[0].messages if isinstance(m, UserMessage)]
        self.assertEqual(texts, ["新问", "再问"])
        old_texts = [
            m.content
            for m in SessionStore(older, cwd=str(self.root)).messages()
            if isinstance(m, UserMessage)
        ]
        self.assertEqual(old_texts, ["旧问"])

    def test_continue_skips_archived_sessions_after_restart(self) -> None:
        backend = JsonlBackend(self.sessions_dir)
        latest = self.sessions_dir / "20201231-120001.jsonl"
        older = self.sessions_dir / "20201231-120000.jsonl"
        for path in (older, latest):
            SessionStore(path, cwd=str(self.root), backend=backend).append_message(
                UserMessage(content=path.stem, timestamp=0)
            )
        backend.set_archived(latest, True)
        stream = FauxStream([FauxStep(text="续答")])
        code, _, _, _ = self.execute(self.options(continue_latest=True), ["再问", "/quit"], stream)
        self.assertEqual(code, 0)
        texts = [m.content for m in stream.requests[0].messages if isinstance(m, UserMessage)]
        self.assertEqual(texts, [older.stem, "再问"])
        self.assertEqual([row[2] for row in backend.files(archived=True)], [latest])

    def test_continue_accepts_the_old_live_jsonl(self) -> None:
        live = self.sessions_dir / "live.jsonl"
        self.execute(
            self.options(session_path=str(live)),
            ["旧问", "/quit"],
            FauxStream([FauxStep(text="旧答")]),
        )
        stream = FauxStream([FauxStep(text="续答")])
        code, _, _, _ = self.execute(self.options(continue_latest=True), ["再问", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(self.session_files(), [live])
        texts = [m.content for m in stream.requests[0].messages if isinstance(m, UserMessage)]
        self.assertEqual(texts, ["旧问", "再问"])

    def test_continue_without_a_sessions_dir_creates_a_file(self) -> None:
        stream = FauxStream([FauxStep(text="新会话")])
        code, out, _, _ = self.execute(
            self.options(continue_latest=True), ["你好", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "新会话\n")
        self.assertEqual(len(self.session_files()), 1)
        self.assertRegex(self.session_files()[0].name, r"^\d{8}-\d{6}-[0-9a-f]{32}\.jsonl$")

    def test_continue_with_an_empty_sessions_dir_creates_a_file(self) -> None:
        self.sessions_dir.mkdir(parents=True)
        stream = FauxStream([FauxStep(text="新会话")])
        code, out, _, _ = self.execute(
            self.options(continue_latest=True), ["你好", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "新会话\n")
        self.assertEqual(len(self.session_files()), 1)
        self.assertRegex(self.session_files()[0].name, r"^\d{8}-\d{6}-[0-9a-f]{32}\.jsonl$")

    def test_explicit_session_path_wins_over_continue(self) -> None:
        directory = self.sessions_dir
        directory.mkdir(parents=True)
        existing = directory / "20200101-000000.jsonl"
        existing.touch()
        explicit = self.root / "explicit.jsonl"
        stream = FauxStream([FauxStep(text="显式")])
        code, _, _, _ = self.execute(
            self.options(session_path=str(explicit), continue_latest=True),
            ["问", "/quit"],
            stream,
        )
        self.assertEqual(code, 0)
        self.assertTrue(explicit.exists())
        self.assertEqual(existing.stat().st_size, 0)

    def test_explicit_session_path_is_resumed(self) -> None:
        path = self.root / "custom.jsonl"
        first = FauxStream([FauxStep(text="记得")])
        code, _, _, _ = self.execute(
            self.options(session_path=str(path)), ["第一问", "/quit"], first
        )
        self.assertEqual(code, 0)
        self.assertTrue(path.exists())
        second = FauxStream([FauxStep(text="答二")])
        code, _, _, _ = self.execute(
            self.options(session_path=str(path)), ["第二问", "/quit"], second
        )
        self.assertEqual(code, 0)
        messages = second.requests[0].messages
        self.assertIn("第一问", [m.content for m in messages if isinstance(m, UserMessage)])

    def test_new_session_uses_a_timestamped_file(self) -> None:
        first = self.execute(
            self.options(new_session=True), ["一", "/quit"], FauxStream([FauxStep(text="一")])
        )
        second = self.execute(
            self.options(new_session=True), ["二", "/quit"], FauxStream([FauxStep(text="二")])
        )
        self.assertEqual(first[0], 0)
        self.assertEqual(second[0], 0)
        sessions = sorted(self.sessions_dir.glob("*.jsonl"))
        self.assertEqual(len(sessions), 2)
        self.assertNotEqual(sessions[0], sessions[1])
        self.assertNotIn("live.jsonl", [path.name for path in sessions])

    def test_new_session_path_avoids_existing_files(self) -> None:
        directory = self.root / "sessions"
        directory.mkdir()
        taken = directory / ("20261210-143000-" + "a" * 32 + ".jsonl")
        taken.touch()
        with mock.patch("app.repl.new_session_id", side_effect=["a" * 32, "b" * 32]):
            picked = Path(_new_session_path(directory, "20261210-143000"))
        self.assertEqual(picked.name, "20261210-143000-" + "b" * 32 + ".jsonl")

    def test_new_session_path_avoids_an_unwritten_current_session(self) -> None:
        directory = self.root / "sessions"
        directory.mkdir()
        avoid = directory / ("20261210-143000-" + "a" * 32 + ".jsonl")
        with mock.patch("app.repl.new_session_id", side_effect=["a" * 32, "b" * 32]):
            picked = Path(_new_session_path(directory, "20261210-143000", avoid=avoid))
        self.assertEqual(picked.name, "20261210-143000-" + "b" * 32 + ".jsonl")

    def test_provider_failure_replaces_raw_error_once(self) -> None:
        error = ProviderError("raw provider response", status=401)

        def stream(request: StreamRequest) -> Iterator[StreamChunk]:
            raise error

        code, out, err, _ = self.execute(self.options(), ["第一问", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n")
        self.assertEqual(err, f"{error.issue.description}\n")

    def test_runtime_error_is_reported_without_exiting(self) -> None:
        stream = FauxStream([])
        code, out, err, prompts = self.execute(self.options(), ["第一问", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n")
        self.assertEqual(err.count("剧本用完了"), 1)
        self.assertEqual(prompts, [repl_prompt()] * 2)

    def test_ctrl_c_at_prompt_continues_then_second_exits(self) -> None:
        calls = 0

        def read(prompt: str) -> str:
            nonlocal calls
            del prompt
            calls += 1
            raise KeyboardInterrupt

        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(
            run_repl(self.options(), stream=FauxStream([]), input_fn=read, out=out, err=err)
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, 2)
        self.assertIn("Ctrl+C", err.getvalue())

    def test_ctrl_c_during_run_aborts_and_keeps_reading(self) -> None:
        stream = InterruptingStream()
        code, out, err, prompts = self.execute(
            self.options(), ["第一问", "第二问", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(stream.calls, 1)
        self.assertEqual(prompts, [repl_prompt()] * 3)
        self.assertIn("Ctrl+C", err)
        self.assertTrue(err.endswith("已中止\n"))
        self.assertNotIn("运行失败", err)
        self.assertNotIn("重试", err)

    def test_second_ctrl_c_during_run_exits(self) -> None:
        calls = 0

        def read(prompt: str) -> str:
            nonlocal calls
            del prompt
            calls += 1
            if calls == 1:
                raise KeyboardInterrupt
            return "你好"

        stream = InterruptingStream()
        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(run_repl(self.options(), stream=stream, input_fn=read, out=out, err=err))
        self.assertEqual(code, 0)
        self.assertEqual(calls, 2)
        self.assertEqual(stream.calls, 1)
        self.assertEqual(out.getvalue(), "")

    def test_inline_key_without_credentials_file(self) -> None:
        Path(os.environ["TAO_MODELS_FILE"]).write_text(
            '{"providers":{"tai-test":{"apiKey":"inline-test-value"}}}', encoding="utf-8"
        )
        options = self.options(provider=DEFAULT_PROVIDER, model=DEFAULT_MODEL)
        with mock.patch.dict(os.environ, {"DSH_CREDENTIALS": str(self.root / "absent.yaml")}):
            code, out, err, _ = self.execute(options, ["/settings", "/quit"])
        self.assertEqual(code, 0, err)
        self.assertNotIn("inline-test-value", out + err)

    def test_missing_api_key_returns_two(self) -> None:
        options = self.options(provider=DEFAULT_PROVIDER, model=DEFAULT_MODEL)
        code, out, err, prompts = self.execute(options, ["你好"], env={})
        self.assertEqual(code, 2)
        self.assertEqual((out, prompts), ("", []))
        self.assertIn("缺少 API 密钥", err)

    def test_default_stream_is_built_with_create_stream(self) -> None:
        options = self.options(provider="ollama", model="qwen3")
        code, out, err, _ = self.execute(options, ["/settings", "/quit"], None, env={})
        self.assertEqual(code, 0)
        self.assertIn("provider: ollama\nmodel: qwen3\n", out)
        self.assertEqual(err, "")

    def test_interactive_terminal_prints_the_tau_banner(self) -> None:
        class Tty(io.StringIO):
            encoding = "utf-8"

            def isatty(self) -> bool:
                return True

        out = Tty()
        err = io.StringIO()
        input_fn, prompts = scripted_input(["/quit"])
        code = asyncio.run(
            run_repl(self.options(), stream=FauxStream([]), input_fn=input_fn, out=out, err=err)
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.getvalue().startswith(repl_banner(out)))
        self.assertEqual(out.getvalue().splitlines()[0], "τ tao")
        self.assertEqual(prompts, [repl_prompt()])
        self.assertEqual(err.getvalue(), "")

    def test_mark_uses_tau_on_utf8_and_falls_back_otherwise(self) -> None:
        class Wide:
            encoding = "utf-8"

        class Narrow:
            encoding = "cp1252"

        class Unspecified:
            encoding = None

        class Unknown:
            encoding = "not-a-codec"

        self.assertEqual(repl_prompt(Wide()), "τ > ")
        self.assertEqual(repl_banner(Wide()), "τ tao\n")
        self.assertEqual(repl_prompt(Narrow()), "> ")
        self.assertEqual(repl_banner(Narrow()), "tao\n")
        self.assertEqual(repl_prompt(Unspecified()), "τ > ")
        self.assertEqual(repl_banner(Unknown()), "tao\n")


class CliTest(unittest.TestCase):
    def test_run_subcommand_builds_repl_options(self) -> None:
        captured: list[ReplOptions] = []

        async def fake_repl(options: ReplOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_repl", fake_repl):
            code = main(
                [
                    "run",
                    "--new",
                    "--provider",
                    "faux",
                    "--model",
                    "faux-1",
                    "--approval",
                    "allow",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(captured), 1)
        options = captured[0]
        self.assertTrue(options.new_session)
        self.assertFalse(options.continue_latest)
        self.assertIsNone(options.session_path)
        self.assertEqual((options.provider, options.model), ("faux", "faux-1"))
        self.assertEqual(options.approval, "allow")

    def test_run_continue_flag_builds_continue_latest(self) -> None:
        captured: list[ReplOptions] = []

        async def fake_repl(options: ReplOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_repl", fake_repl):
            code = main(["run", "--continue", "--provider", "faux", "--model", "faux-1"])
        self.assertEqual(code, 0)
        options = captured[0]
        self.assertTrue(options.continue_latest)
        self.assertFalse(options.new_session)
        self.assertIsNone(options.session_path)

    def test_run_without_session_flags_starts_a_new_session(self) -> None:
        captured: list[ReplOptions] = []

        async def fake_repl(options: ReplOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_repl", fake_repl):
            code = main(["run", "--provider", "faux", "--model", "faux-1"])
        self.assertEqual(code, 0)
        options = captured[0]
        self.assertFalse(options.continue_latest)
        self.assertFalse(options.new_session)
        self.assertIsNone(options.session_path)

    def test_print_subcommand_keeps_print_options(self) -> None:
        captured: list[PrintOptions] = []

        async def fake_print(options: PrintOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_print", fake_print):
            code = main(["print", "你好"])
        self.assertEqual(code, 0)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].prompt, "你好")
        self.assertEqual(captured[0].provider, DEFAULT_PROVIDER)
        self.assertEqual(captured[0].model, DEFAULT_MODEL)

    def test_run_rejects_session_with_new(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            build_parser().parse_args(["run", "--new", "--session", "x.jsonl"])
        self.assertEqual(caught.exception.code, 2)

    def test_run_rejects_session_with_new_through_main(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["run", "--new", "--session", "x.jsonl"])

    def test_run_rejects_continue_with_other_session_flags(self) -> None:
        for flags in (("--continue", "--new"), ("--continue", "--session", "x.jsonl")):
            with self.subTest(flags=flags):
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as caught,
                ):
                    main(["run", *flags])
                self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
