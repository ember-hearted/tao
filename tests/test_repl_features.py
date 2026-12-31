"""REPL 外壳能力自检: 运行中插话, 危险动作确认, 扩展命令分派.

用脚本化 input_fn 与 FauxStream 注入, 不碰真网络. 慢工具来自临时扩展, 给
运行中的插话留出确定的等待时间, 不靠线程调度碰运气.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import textwrap
import threading
import unittest
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent.permissions import ApprovalMode
from agent.projection import RequestHeader
from agent.session import SessionStore
from ai.message import (
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers.config import ProviderError
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamChunk, StreamFn, StreamRequest
from app.main import main
from app.repl import (
    ReplOptions,
    _InputEvent,
    _InputPump,
    _Line,
    live_stream_factory,
    repl_prompt,
    run_repl,
)

EXTENSION_SOURCE = """
from __future__ import annotations

import asyncio

from ai.message import JsonValue, TextContent
from ai.tool import JsonSchemaObject, ToolContext, ToolResult, ToolUpdate
from agent.extensions import ExtensionAPI, RegisteredCommand


class SlowTool:
    name = "slow"
    label = "慢工具"
    description = "等一会儿再回答, 给插话留出时间."
    prompt_guidelines = None
    constrained_sampling = None
    read_only = True
    category = "read"
    execution_mode = "parallel"
    output_schema = None
    parameters = JsonSchemaObject(properties={})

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
        await asyncio.sleep(0.05)
        return ToolResult(content=[TextContent(text="慢完了")])


class ExtWriteTool:
    name = "extwrite"
    label = "扩展写"
    description = "扩展注册的写工具."
    prompt_guidelines = None
    constrained_sampling = None
    read_only = False
    category = "write"
    execution_mode = "sequential"
    output_schema = None
    parameters = JsonSchemaObject(properties={})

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
        return ToolResult(content=[TextContent(text="扩展写完了")])


def ping(args: str) -> str:
    return f"pong {args}"


async def echo(args: str) -> str:
    return f"async {args}"


def quiet(args: str) -> None:
    del args


def boom(args: str) -> str:
    raise RuntimeError(f"炸了 {args}")


def activate(api: ExtensionAPI) -> None:
    api.register_tool(ExtWriteTool())
    api.register_tool(SlowTool())
    api.register_command(RegisteredCommand(name="echo", handler=echo))
    api.register_command(RegisteredCommand(name="ping", description="回一声", handler=ping))
    api.register_command(RegisteredCommand(name="quiet", handler=quiet))
    api.register_command(RegisteredCommand(name="boom", handler=boom))
"""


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


def user_texts(messages: Sequence[object]) -> list[str]:
    """请求里的用户文本, 按出现顺序."""
    return [
        message.content
        for message in messages
        if isinstance(message, UserMessage) and isinstance(message.content, str)
    ]


def tool_results(messages: Sequence[object]) -> list[ToolResultMessage]:
    """请求里的工具结果消息."""
    return [message for message in messages if isinstance(message, ToolResultMessage)]


def headers(store: SessionStore) -> list[RequestHeader]:
    """会话里落下的请求头, 按出现顺序."""
    return [
        RequestHeader.from_dict(event.payload)
        for event in store.events()
        if event.type == "request/header"
    ]


class ReplFeaturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.extensions = self.root / "extensions"
        self.extensions.mkdir()
        (self.extensions / "features.py").write_text(
            textwrap.dedent(EXTENSION_SOURCE).lstrip(), encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def options(
        self,
        *,
        approval: ApprovalMode = "ask",
        with_extensions: bool = True,
        thinking: str | None = None,
        session_path: str | None = None,
        stream_factory: Callable[[str, str], StreamFn] | None = None,
    ) -> ReplOptions:
        return ReplOptions(
            provider="faux",
            model="faux-1",
            session_path=session_path,
            cwd=str(self.root),
            system="你是测试助手.",
            thinking=thinking,
            approval=approval,
            extensions=(str(self.extensions),) if with_extensions else (),
            stream_factory=stream_factory,
        )

    def execute(
        self,
        options: ReplOptions,
        lines: list[str],
        stream: FauxStream | None,
    ) -> tuple[int, str, str, list[str]]:
        input_fn, prompts = scripted_input(lines)
        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(
            run_repl(options, stream=stream, env={}, input_fn=input_fn, out=out, err=err)
        )
        return code, out.getvalue(), err.getvalue(), prompts

    # ---- steering ----

    def test_queued_line_waits_until_the_turn_finishes(self) -> None:
        call = ToolCall(id="c1", name="slow", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="想一下", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="本轮先答完"),
                FauxStep(text="排队收到了"),
            ]
        )
        code, out, err, prompts = self.execute(
            self.options(approval="allow"), ["开始", "", "插话"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(stream.requests), 3)
        first = user_texts(stream.requests[0].messages)
        second = user_texts(stream.requests[1].messages)
        third = user_texts(stream.requests[2].messages)
        self.assertEqual(first, ["开始"])
        self.assertEqual(second, ["开始"])
        self.assertEqual(third, ["开始", "插话"])
        self.assertIn("(queued) 插话", err)
        self.assertEqual(out, "想一下\n本轮先答完\n排队收到了\n")
        self.assertEqual(prompts, [repl_prompt()] * 4)

    def test_thinking_goes_to_err_with_one_prefix(self) -> None:
        stream = FauxStream([FauxStep(thinking="先想", text="答")])
        code, out, err, _ = self.execute(self.options(), ["问", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "答\n")
        self.assertEqual(err, "[thinking] 先想\n")

    def test_quit_during_run_aborts_before_the_next_request(self) -> None:
        call = ToolCall(id="c1", name="slow", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="想一下", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="不该到"),
            ]
        )
        code, out, err, prompts = self.execute(self.options(), ["开始", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(len(stream.requests), 1)
        self.assertEqual(out, "想一下\n")
        self.assertIn("已中止", err)
        self.assertEqual(prompts, [repl_prompt()] * 2)

    def test_ctrl_c_during_run_aborts_without_exiting(self) -> None:
        call = ToolCall(id="c1", name="slow", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="想一下", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="不该到"),
            ]
        )
        calls = 0

        def read(prompt: str) -> str:
            nonlocal calls
            del prompt
            calls += 1
            if calls == 1:
                return "开始"
            if calls == 2:
                raise KeyboardInterrupt
            return "/quit"

        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(
            run_repl(self.options(), stream=stream, env={}, input_fn=read, out=out, err=err)
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(stream.requests), 1)
        self.assertIn("已中止当前轮", err.getvalue())

    def test_input_pump_keeps_an_abandoned_line(self) -> None:
        input_fn, prompts = scripted_input(["预置行"])

        async def scenario() -> str:
            pump = _InputPump(input_fn)
            first = pump.next_event()
            await asyncio.wait([first])
            # 模拟一轮先结束: 不消费这一行就离开, 再回来时同一条还在.
            second = pump.next_event()
            event: _InputEvent = await second
            assert isinstance(event, _Line)
            return event.text

        self.assertEqual(asyncio.run(scenario()), "预置行")
        self.assertEqual(prompts, [repl_prompt()])

    # ---- confirmation ----

    def test_ask_user_collects_a_choice_without_extra_approval(self) -> None:
        call = ToolCall(
            id="q",
            name="ask_user",
            arguments={"question": "格式?", "options": ["JSON", "CSV"], "recommended": "CSV"},
        )
        for typed, expected in (("2", "CSV"), ("YAML", "YAML"), ("JSON", "JSON")):
            stream = FauxStream(
                [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="完成")]
            )
            _, _, err, _ = self.execute(self.options(), ["选择", typed], stream)
            self.assertIn("格式?", err)
            self.assertIn("[推荐]", err)
            self.assertNotIn("[confirm]", err)
            self.assertNotIn("(queued)", err)
            result = tool_results(stream.requests[1].messages)[0]
            self.assertEqual(result.details, {"status": "answered", "answer": expected})

    def test_ask_user_reprompts_on_blank_answer(self) -> None:
        call = ToolCall(
            id="q",
            name="ask_user",
            arguments={"question": "格式?", "options": ["JSON", "CSV"], "recommended": "CSV"},
        )
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="完成")]
        )
        _, _, err, _ = self.execute(self.options(), ["选择", "", "自定义格式"], stream)
        self.assertIn("请输入回答或选项序号", err)
        result = tool_results(stream.requests[1].messages)[0]
        self.assertEqual(result.details, {"status": "answered", "answer": "自定义格式"})

    def test_ask_user_rejects_entire_mixed_batch_before_writing(self) -> None:
        write = ToolCall(id="w", name="write", arguments={"path": "mixed.txt", "content": "x"})
        ask = ToolCall(id="q", name="ask_user", arguments={"question": "格式?"})
        for calls in ((write, ask), (ask, write)):
            stream = FauxStream(
                [FauxStep(tool_calls=calls, stop_reason="toolUse"), FauxStep(text="完成")]
            )
            self.execute(self.options(approval="allow"), ["开始"], stream)
            self.assertFalse((self.root / "mixed.txt").exists())
            results = tool_results(stream.requests[1].messages)
            self.assertEqual(
                [r.details for r in results], [{"code": "TOOL_REQUIRES_SINGLE_CALL"}] * 2
            )

    def test_write_is_denied_when_the_answer_is_no(self) -> None:
        target = self.root / "denied.txt"
        call = ToolCall(id="c1", name="write", arguments={"path": str(target), "content": "内容"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="算了"),
            ]
        )
        code, _, err, _ = self.execute(self.options(), ["写文件", "n"], stream)
        self.assertEqual(code, 0)
        self.assertFalse(target.exists())
        self.assertIn("[confirm] write", err)
        self.assertIn("(deny)", err)
        self.assertIn("[tool] write error", err)
        results = tool_results(stream.requests[1].messages)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].is_error)
        block = results[0].content[0]
        self.assertIsInstance(block, TextContent)
        assert isinstance(block, TextContent)
        self.assertIn("拒绝", block.text)

    def test_write_runs_when_answered_yes(self) -> None:
        target = self.root / "allowed.txt"
        call = ToolCall(id="c1", name="write", arguments={"path": str(target), "content": "内容"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="写好了"),
            ]
        )
        code, out, err, _ = self.execute(self.options(), ["写文件", "y"], stream)
        self.assertEqual(code, 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "内容")
        self.assertIn("(allow)", err)
        self.assertIn("[tool] write ok", err)
        self.assertEqual(out, "\n写好了\n")

    def test_allow_mode_writes_without_asking(self) -> None:
        target = self.root / "silent.txt"
        call = ToolCall(id="c1", name="write", arguments={"path": str(target), "content": "内容"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="写好了"),
            ]
        )
        code, _, err, _ = self.execute(self.options(approval="allow"), ["写文件"], stream)
        self.assertEqual(code, 0)
        self.assertTrue(target.exists())
        self.assertNotIn("[confirm]", err)
        self.assertIn("[tool] write ok", err)

    def test_read_only_hides_core_and_extension_write_tools(self) -> None:
        target = self.root / "readonly.txt"
        write_call = ToolCall(
            id="c1", name="write", arguments={"path": str(target), "content": "内容"}
        )
        ext_call = ToolCall(id="c2", name="extwrite", arguments={})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(write_call, ext_call), stop_reason="toolUse"),
                FauxStep(text="没写"),
            ]
        )
        code, _, err, prompts = self.execute(self.options(approval="read-only"), ["写文件"], stream)
        self.assertEqual(code, 0)
        self.assertFalse(target.exists())
        self.assertNotIn("[confirm]", err)
        self.assertIn("[tool] write error", err)
        names = {declaration.name for declaration in stream.requests[0].tools}
        self.assertFalse(names & {"write", "edit", "bash", "extwrite"})
        self.assertTrue({"read", "grep", "find", "ls"} <= names)
        results = tool_results(stream.requests[1].messages)
        texts = [
            block.text
            for result in results
            for block in result.content
            if isinstance(block, TextContent)
        ]
        self.assertIn("没有名为 write 的工具", texts)
        self.assertIn("没有名为 extwrite 的工具", texts)
        # 第二轮读取在 EOF 处收尾, 所以 prompt 读到两次.
        self.assertEqual(prompts, [repl_prompt()] * 2)

    def test_read_tool_is_not_confirmed(self) -> None:
        note = self.root / "note.txt"
        note.write_text("第一行\n", encoding="utf-8")
        call = ToolCall(id="c1", name="read", arguments={"path": str(note)})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="读完了"),
            ]
        )
        code, out, err, prompts = self.execute(self.options(), ["读一下", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertNotIn("[confirm]", err)
        self.assertIn("[tool] read ok", err)
        self.assertEqual(out, "\n读完了\n")
        self.assertEqual(prompts, [repl_prompt()] * 2)

    def test_eof_at_confirmation_denies_and_exits(self) -> None:
        target = self.root / "eof.txt"
        call = ToolCall(id="c1", name="write", arguments={"path": str(target), "content": "内容"})
        stream = FauxStream([FauxStep(tool_calls=(call,), stop_reason="toolUse")])
        code, _, err, _ = self.execute(self.options(), ["写文件"], stream)
        self.assertEqual(code, 0)
        self.assertFalse(target.exists())
        self.assertIn("[confirm] write", err)

    def test_quit_at_confirmation_denies_before_exiting(self) -> None:
        target = self.root / "quit.txt"
        call = ToolCall(id="c1", name="write", arguments={"path": str(target), "content": "内容"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="不该到"),
            ]
        )
        code, _, err, _ = self.execute(self.options(), ["写文件", "/quit"], stream)
        self.assertEqual(code, 0)
        self.assertFalse(target.exists())
        self.assertIn("(deny)", err)

    def test_confirmation_shows_full_arguments_and_defaults_to_deny(self) -> None:
        call = ToolCall(id="w", name="write", arguments={"content": "x" * 500, "path": "tail.txt"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="取消")]
        )
        _, _, err, _ = self.execute(self.options(), ["写入", ""], stream)
        self.assertIn("tail.txt", err)
        self.assertIn("(deny)", err)
        self.assertFalse((self.root / "tail.txt").exists())

    def test_ask_user_free_text_and_skip_are_not_steering(self) -> None:
        call = ToolCall(id="q", name="ask_user", arguments={"question": "给谁看?"})
        for answer in ("同事", "/skip"):
            stream = FauxStream(
                [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="完成")]
            )
            _, _, err, _ = self.execute(
                self.options(approval="read-only"), ["提问", answer], stream
            )
            self.assertNotIn("(queued)", err)
            result = tool_results(stream.requests[1].messages)[0]
            expected = (
                {"status": "skipped"}
                if answer == "/skip"
                else {"status": "answered", "answer": answer}
            )
            self.assertEqual(result.details, expected)

    # ---- extension commands ----

    def test_commands_list_and_dispatch(self) -> None:
        stream = FauxStream([])
        lines = [
            "/commands",
            "/cmd ping hi",
            "/cmd echo",
            "/cmd quiet",
            "/cmd boom x",
            "/cmd nope",
            "/cmd",
            "/quit",
        ]
        code, out, err, _ = self.execute(self.options(), lines, stream)
        self.assertEqual(code, 0)
        self.assertIn("ping  回一声", out)
        self.assertIn("echo\n", out)
        self.assertIn("pong hi\n", out)
        self.assertIn("async \n", out)
        self.assertIn("炸了 x", err)
        self.assertIn("未知命令: nope", err)
        self.assertIn("用法: /cmd", err)
        self.assertEqual(stream.requests, [])

    def test_undeclared_extension_read_requires_approval(self) -> None:
        call = ToolCall(id="slow", name="slow", arguments={})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="ok")]
        )
        _, _, err, _ = self.execute(self.options(), ["开始", "n"], stream)
        self.assertIn("[confirm] slow", err)
        self.assertIn("[tool] slow error", err)

    def test_extension_write_tool_is_confirmed(self) -> None:
        call = ToolCall(id="c1", name="extwrite", arguments={})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="算了"),
            ]
        )
        code, _, err, _ = self.execute(self.options(), ["写一下", "n"], stream)
        self.assertEqual(code, 0)
        self.assertIn("[confirm] extwrite", err)
        results = tool_results(stream.requests[1].messages)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].is_error)

    def test_commands_without_extensions(self) -> None:
        stream = FauxStream([])
        code, out, err, _ = self.execute(
            self.options(with_extensions=False), ["/commands", "/cmd ping", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertIn("changes  查看本次变更说明", out)
        self.assertNotIn("没有可用的扩展命令", out)
        self.assertIn("未知命令: ping", err)
        self.assertEqual(stream.requests, [])

    # ---- settings ----

    def test_settings_shows_current_values(self) -> None:
        code, out, err, _ = self.execute(
            self.options(thinking="medium"), ["/settings", "/quit"], FauxStream([])
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "provider: faux\nmodel: faux-1\nthinking: medium\n"
            "default_approval: ask\nworkspace_approval: inherit\nsession_approval: inherit\n"
            "approval: ask\nsandbox: 关\n"
            "auto_title: 关\nauto_title_rounds: 3\nworktree: workspace\n"
            "auto_review: 关\noutput_language: auto\n",
        )
        self.assertEqual(err, "")

        code, out, _, _ = self.execute(self.options(), ["/settings", "/quit"], FauxStream([]))
        self.assertEqual(code, 0)
        self.assertIn("thinking: 未指定\n", out)

    def test_settings_thinking_change_reaches_next_request(self) -> None:
        stream = FauxStream([FauxStep(text="一"), FauxStep(text="二")])
        lines = ["/settings thinking low", "第一问", "/settings thinking high", "第二问", "/quit"]
        code, out, err, _ = self.execute(self.options(), lines, stream)
        self.assertEqual(code, 0)
        self.assertEqual([request.thinking_level for request in stream.requests], ["low", "high"])
        self.assertIn("thinking: low\n", out)
        self.assertIn("thinking: high\n", out)
        self.assertEqual(err, "")

    def test_settings_model_switches_provider_model_and_stream(self) -> None:
        first = FauxStream([FauxStep(text="旧流")])
        second = FauxStream([FauxStep(text="新流")])
        calls: list[tuple[str, str]] = []

        def factory(provider: str, model: str) -> StreamFn:
            calls.append((provider, model))
            return second

        path = self.root / "settings.jsonl"
        options = self.options(thinking="low", stream_factory=factory, session_path=str(path))
        lines = ["/settings model deepseek/deepseek-chat", "/settings", "问", "/quit"]
        code, out, err, _ = self.execute(options, lines, first)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("deepseek", "deepseek-chat")])
        self.assertEqual(first.requests, [])
        self.assertEqual(len(second.requests), 1)
        self.assertEqual(second.requests[0].thinking_level, "low")
        self.assertEqual(err, "")
        self.assertIn("model: deepseek/deepseek-chat\n", out)
        self.assertIn("provider: deepseek\nmodel: deepseek-chat\nthinking: low\n", out)

        store = SessionStore(path, cwd=str(self.root))
        header = headers(store)[-1]
        self.assertEqual((header.provider, header.model), ("deepseek", "deepseek-chat"))
        self.assertEqual(header.thinking_level, "low")

    def test_settings_rejects_invalid_values_without_exiting(self) -> None:
        lines = [
            "/settings thinking max",
            "/settings thinking",
            "/settings model faux",
            "/settings model /faux-2",
            "/settings thing",
            "/quit",
        ]
        code, out, err, _ = self.execute(self.options(), lines, FauxStream([]))
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("未知思考档位: max", err)
        self.assertIn("用法: /settings thinking <off|low|medium|high>", err)
        self.assertIn("用法: /settings model <provider>/<model>", err)
        self.assertIn("用法: /settings [thinking", err)

    def test_settings_bad_factory_keeps_the_current_model(self) -> None:
        def factory(provider: str, model: str) -> StreamFn:
            raise ProviderError(f"{provider} 没有模型 {model}")

        path = self.root / "factory.jsonl"
        stream = FauxStream([FauxStep(text="照旧")])
        options = self.options(stream_factory=factory, session_path=str(path))
        code, out, err, _ = self.execute(
            options, ["/settings model deepseek/nope", "问", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "照旧\n")
        self.assertIn("切换模型失败: deepseek 没有模型 nope", err)
        self.assertEqual(len(stream.requests), 1)

        store = SessionStore(path, cwd=str(self.root))
        header = headers(store)[-1]
        self.assertEqual((header.provider, header.model), ("faux", "faux-1"))

    def test_settings_worktree_location(self) -> None:
        lines = [
            "/settings worktree home",
            "/settings",
            "/settings worktree 工作区",
            "/settings",
            "/quit",
        ]
        code, out, err, _ = self.execute(self.options(), lines, FauxStream([]))
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("worktree: home\n", out)
        self.assertIn("worktree: workspace\n", out)

        code, out, err, _ = self.execute(
            self.options(), ["/settings worktree nowhere", "/quit"], FauxStream([])
        )
        self.assertEqual(code, 0)
        self.assertIn("用法: /settings worktree <workspace|home>", err)

    def test_settings_unexpected_factory_error_does_not_exit(self) -> None:
        def factory(provider: str, model: str) -> StreamFn:
            del provider, model
            raise RuntimeError("工厂炸了")

        stream = FauxStream([FauxStep(text="还能跑")])
        options = self.options(stream_factory=factory)
        code, out, err, _ = self.execute(
            options, ["/settings model deepseek/deepseek-chat", "问", "/quit"], stream
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "还能跑\n")
        self.assertIn("切换模型失败: 工厂炸了", err)
        self.assertEqual(len(stream.requests), 1)

    def test_settings_model_without_a_factory_keeps_the_model(self) -> None:
        stream = FauxStream([FauxStep(text="照旧")])
        code, out, err, _ = self.execute(
            self.options(),
            ["/settings model deepseek/deepseek-chat", "/settings", "问", "/quit"],
            stream,
        )
        self.assertEqual(code, 0)
        self.assertIn("没有可用的流工厂", err)
        self.assertIn("provider: faux\nmodel: faux-1\n", out)
        self.assertEqual(len(stream.requests), 1)

    def test_settings_apply_to_next_request_while_a_turn_is_running(self) -> None:
        call = ToolCall(id="c1", name="slow", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="想一下", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="跑完了"),
            ]
        )
        code, out, err, _ = self.execute(
            self.options(thinking="low", approval="allow"),
            ["开始", "/settings thinking high"],
            stream,
        )
        self.assertEqual(code, 0)
        self.assertIn("thinking: high", out)
        self.assertIn("跑完了", out)
        self.assertEqual([r.thinking_level for r in stream.requests], ["low", "high"])
        self.assertNotIn("运行中不能改设置", err)

    def test_production_streams_switch_off_loop_during_turn(self) -> None:
        call = ToolCall(id="c1", name="slow", arguments={})
        first = FauxStream([FauxStep(text="开始", tool_calls=(call,), stop_reason="toolUse")])
        second = FauxStream([FauxStep(text="完成")])
        threads: list[int] = []

        def source(stream: FauxStream) -> StreamFn:
            def read(request: StreamRequest) -> Iterator[StreamChunk]:
                threads.append(threading.get_ident())
                yield from stream(request)

            return read

        def adapter(*, model: str, **kwargs: object) -> StreamFn:
            return source(first if model == "faux-1" else second)

        with mock.patch("app.repl.create_stream", side_effect=adapter):
            code, out, err, _ = self.execute(
                self.options(approval="allow", thinking="low"),
                ["问", "/settings model faux/faux-2", "/settings thinking high"],
                None,
            )
        self.assertEqual(code, 0, err)
        self.assertIn("完成", out)
        self.assertEqual(first.requests[0].thinking_level, "low")
        self.assertEqual(second.requests[0].thinking_level, "high")
        self.assertIn("model: faux/faux-2", out)
        self.assertNotIn(threading.get_ident(), threads)

    def test_selected_stream_reads_model_changes_before_each_request(self) -> None:
        from tests.test_provider import fake_server, sse

        path = self.root / "models.json"
        chunks = sse([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}])
        with (
            fake_server(chunks=chunks) as server,
            mock.patch.dict(os.environ, {"TAO_MODELS_FILE": str(path)}),
        ):

            def configure(seed: int) -> None:
                model = {"id": "qwen3", "extraBody": {"seed": seed}}
                provider = {"baseUrl": server.base_url, "models": [model]}
                path.write_text(json.dumps({"providers": {"ollama": provider}}), encoding="utf-8")

            configure(1)
            stream = live_stream_factory({}, 5, require_key=True)("ollama", "qwen3")
            request = StreamRequest(messages=[UserMessage(content="问", timestamp=0)], tools=[])
            list(stream(request))
            configure(2)
            list(stream(request))
            self.assertEqual([body["seed"] for body in server.bodies], [1, 2])

    def test_running_settings_report_active_and_pending_values(self) -> None:
        call = ToolCall(id="c1", name="slow", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="开始", tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text="完成"),
            ]
        )
        with mock.patch("app.repl.save_defaults"):
            code, out, err, _ = self.execute(
                self.options(approval="allow"),
                ["问", "/settings approval read-only", "/settings sandbox on", "/settings"],
                stream,
            )
        self.assertEqual(code, 0, err)
        self.assertIn("approval: allow (待生效: read-only)", out)
        self.assertIn("sandbox: 关 (待生效: 开)", out)
        self.assertIn("write", {tool.name for tool in stream.requests[1].tools})

    def test_session_approval_does_not_change_workspace_or_global(self) -> None:
        path = self.root / "a.jsonl"
        opts = self.options(session_path=str(path))
        code, _, err, _ = self.execute(
            opts,
            [
                "/settings default_approval workspace-write",
                "/settings workspace_approval read-only",
                "/settings approval bypass",
                "/quit",
            ],
            FauxStream([]),
        )
        self.assertEqual(code, 0, err)
        _, out, _, _ = self.execute(opts, ["/settings", "/quit"], FauxStream([]))
        self.assertIn("session_approval: bypass", out)
        _, out, _, _ = self.execute(
            replace(opts, session_path=None, new_session=True),
            ["/settings", "/quit"],
            FauxStream([]),
        )
        self.assertIn("default_approval: workspace-write", out)
        self.assertIn("workspace_approval: read-only", out)
        self.assertIn("session_approval: inherit", out)
        self.assertIn("\napproval: read-only", out)
        _, out, _, _ = self.execute(opts, ["/settings approval inherit", "/quit"], FauxStream([]))
        self.assertIn("approval: read-only", out)

    def test_locked_approval_does_not_change_defaults(self) -> None:
        with mock.patch("app.repl.save_defaults") as save:
            code, out, err, _ = self.execute(
                replace(self.options(approval="read-only"), approval_locked=True),
                ["/settings approval bypass", "/settings", "/quit"],
                FauxStream([]),
            )
        self.assertEqual(code, 0)
        self.assertIn("锁定", err)
        self.assertIn("approval: read-only", out)
        save.assert_not_called()

    def test_settings_restores_thinking_from_the_session(self) -> None:
        path = self.root / "settings.jsonl"
        first = self.execute(
            self.options(session_path=str(path)),
            ["/settings thinking high", "/quit"],
            FauxStream([]),
        )
        self.assertEqual(first[0], 0)
        second = self.execute(
            self.options(session_path=str(path)), ["/settings", "/quit"], FauxStream([])
        )
        self.assertEqual(second[0], 0)
        self.assertIn("thinking: high\n", second[1])

    def test_settings_factory_builds_the_initial_stream(self) -> None:
        stream = FauxStream([FauxStep(text="工厂给的")])
        options = self.options(stream_factory=lambda provider, model: stream)
        code, out, err, _ = self.execute(options, ["问", "/quit"], None)
        self.assertEqual(code, 0)
        self.assertEqual(out, "工厂给的\n")
        self.assertEqual(err, "")
        self.assertEqual(len(stream.requests), 1)

    def test_settings_factory_failure_at_startup_returns_two(self) -> None:
        def factory(provider: str, model: str) -> StreamFn:
            del provider, model
            raise ProviderError("没有这个名字")

        code, out, err, prompts = self.execute(self.options(stream_factory=factory), ["问"], None)
        self.assertEqual(code, 2)
        self.assertEqual((out, prompts), ("", []))
        self.assertIn("没有这个名字", err)


class CliTest(unittest.TestCase):
    def test_approval_allow_flag_turns_confirmation_off(self) -> None:
        captured: list[ReplOptions] = []

        async def fake_repl(options: ReplOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_repl", fake_repl):
            code = main(["run", "--provider", "faux", "--model", "faux-1", "--approval", "allow"])
        self.assertEqual(code, 0)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].approval, "allow")
        self.assertTrue(captured[0].approval_locked)

    def test_run_uses_workspace_write_by_default(self) -> None:
        captured: list[ReplOptions] = []

        async def fake_repl(options: ReplOptions) -> int:
            captured.append(options)
            return 0

        with mock.patch("app.main.run_repl", fake_repl):
            code = main(["run", "--provider", "faux", "--model", "faux-1"])
        self.assertEqual(code, 0)
        self.assertEqual(captured[0].approval, "workspace-write")


if __name__ == "__main__":
    unittest.main()
