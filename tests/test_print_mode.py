"""打印模式自检. 用 FauxStream 注入, 覆盖文本, 工具事件, 退出码, stdio 与会话.

不碰真网络: 文本与工具调用都由 FauxStep 剧本给出, 凭据与扩展目录用临时文件.
审批模式的断言走行为面: 模型看到的工具声明与文件是否真的落盘.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import unittest
from collections.abc import Iterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent.permissions import ApprovalMode
from agent.session import SessionStore
from ai.message import ToolCall
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import RunIssue, StreamChunk, StreamFn, StreamRequest, ThinkingDelta
from app.credentials import credentials_env, load_refs
from app.print_mode import PrintOptions, run_print

EXTENSION_SOURCE = '''"""冒烟扩展: 只注册一个只读工具."""

from ai.message import TextContent
from ai.tool import JsonSchemaObject, ToolResult


class ExtraTool:
    name = "extra"
    label = "extra"
    description = "冒烟用的扩展工具."
    prompt_snippet = None
    prompt_guidelines = None
    constrained_sampling = None
    read_only = True
    category = "read"
    execution_mode = "parallel"
    output_schema = None
    parameters = JsonSchemaObject(properties={})

    def prepare_arguments(self, args):
        return dict(args) if isinstance(args, dict) else {}

    async def execute(self, tool_call_id, params, context, on_update=None):
        del tool_call_id, params, context, on_update
        return ToolResult(content=[TextContent(text="extra")])


def activate(api):
    api.register_tool(ExtraTool())
'''


class PrintModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def options(
        self,
        prompt: str | None = "你好",
        *,
        approval: ApprovalMode = "ask",
        session_path: str | None = None,
        extensions: tuple[str, ...] = (),
        skills: tuple[str, ...] = (),
    ) -> PrintOptions:
        return PrintOptions(
            provider="faux",
            model="faux-1",
            prompt=prompt,
            session_path=session_path,
            cwd=str(self.root),
            system="你是测试助手.",
            approval=approval,
            extensions=extensions,
            skills=skills,
        )

    def run_print(
        self,
        options: PrintOptions,
        stream: StreamFn | None = None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        code = asyncio.run(run_print(options, stream=stream, env=env, out=out, err=err))
        return code, out.getvalue(), err.getvalue()

    def test_text_deltas_go_to_out_and_exit_zero(self) -> None:
        stream = FauxStream([FauxStep(text="你好")])
        code, out, err = self.run_print(self.options(), stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "你好\n")
        self.assertEqual(err, "")

    def test_tool_events_go_to_err_and_exit_zero(self) -> None:
        note = self.root / "note.txt"
        note.write_text("第一行\n", encoding="utf-8")
        call = ToolCall(id="call-read", name="read", arguments={"path": str(note)})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="读完了")]
        )
        code, out, err = self.run_print(self.options(), stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n读完了\n")
        self.assertIn("[tool] read\n", err)
        self.assertIn("[tool] read ok\n", err)

    def test_failed_tool_marks_error_and_exit_zero(self) -> None:
        missing = self.root / "missing.txt"
        call = ToolCall(id="call-read", name="read", arguments={"path": str(missing)})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="读不到")]
        )
        code, _, err = self.run_print(self.options(), stream)
        self.assertEqual(code, 0)
        self.assertIn("[tool] read error\n", err)

    def test_review_denial_is_visible_without_confirmation_channel(self) -> None:
        target = self.root / "blocked.txt"
        call = ToolCall(id="w", name="write", arguments={"path": str(target), "content": "no"})
        stream = FauxStream(
            [
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(text='{"risk":"medium","decision":"deny","reason":"未授权"}'),
                FauxStep(text="未写入"),
            ]
        )
        code, out, err = self.run_print(self.options(approval="auto-review"), stream)
        self.assertEqual(code, 0)
        self.assertIn("AUTO_REVIEW_DENIED", err)
        self.assertNotIn("DENY", out)
        self.assertFalse(target.exists())

    def test_read_only_hides_write_and_exec_tools(self) -> None:
        target = self.root / "created.txt"
        call = ToolCall(
            id="call-write",
            name="write",
            arguments={"path": str(target), "content": "不该落盘"},
        )
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="不能写")]
        )
        code, _, err = self.run_print(self.options(approval="read-only"), stream)
        self.assertEqual(code, 0)
        self.assertFalse(target.exists())
        self.assertIn("[tool] write error", err)
        names = {declaration.name for declaration in stream.requests[0].tools}
        self.assertFalse(names & {"write", "edit", "bash"})
        self.assertTrue({"read", "grep", "find", "ls"} <= names)

    def test_allow_lands_write_and_edit_on_disk(self) -> None:
        target = self.root / "note.txt"
        write_call = ToolCall(
            id="call-write",
            name="write",
            arguments={"path": str(target), "content": "old"},
        )
        edit_call = ToolCall(
            id="call-edit",
            name="edit",
            arguments={
                "path": str(target),
                "edits": [{"oldText": "old", "newText": "new"}],
            },
        )
        stream = FauxStream(
            [
                FauxStep(tool_calls=(write_call,), stop_reason="toolUse"),
                FauxStep(tool_calls=(edit_call,), stop_reason="toolUse"),
                FauxStep(text="改好了"),
            ]
        )
        code, out, err = self.run_print(self.options(approval="allow"), stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n\n改好了\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        self.assertIn("[tool] write ok\n", err)
        self.assertIn("[tool] edit ok\n", err)

    def test_default_allows_workspace_write(self) -> None:
        options = PrintOptions(provider="faux", model="faux-1", cwd=str(self.root), prompt="写文件")
        call = ToolCall(id="write1", name="write", arguments={"path": "note.txt", "content": "x"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="ok")]
        )
        code, _, _ = self.run_print(options, stream)
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "note.txt").read_text(), "x")

    def test_explicit_ask_cannot_write_without_confirmation(self) -> None:
        target = self.root / "blocked.txt"
        call = ToolCall(id="write1", name="write", arguments={"path": str(target), "content": "x"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="ok")]
        )
        self.run_print(self.options(), stream)
        self.assertFalse(target.exists())

    def test_explicit_ask_registers_all_seven_tools(self) -> None:
        stream = FauxStream([FauxStep(text="ok")])
        code, _, _ = self.run_print(self.options(), stream)
        self.assertEqual(code, 0)
        names = {declaration.name for declaration in stream.requests[0].tools}
        self.assertTrue({"read", "bash", "edit", "write", "grep", "find", "ls"} <= names)

    def test_allow_runs_bash_without_asking(self) -> None:
        call = ToolCall(id="call-bash", name="bash", arguments={"command": "ls"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="跑完了")]
        )
        code, out, err = self.run_print(self.options(approval="allow"), stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n跑完了\n")
        self.assertIn("[tool] bash ok\n", err)

    def test_bypass_runs_protected_bash_without_asking(self) -> None:
        call = ToolCall(id="call-bash", name="bash", arguments={"command": "echo TAO_MODELS_FILE"})
        stream = FauxStream(
            [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="跑完了")]
        )
        code, out, err = self.run_print(self.options(approval="bypass"), stream)
        self.assertEqual(code, 0)
        self.assertEqual(out, "\n跑完了\n")
        self.assertIn("[tool] bash ok\n", err)

    def test_stdin_prompt_is_used_when_prompt_missing(self) -> None:
        stream = FauxStream([FauxStep(text="好的")])
        previous = sys.stdin
        sys.stdin = io.StringIO("来自标准输入\n")
        try:
            code, out, _ = self.run_print(self.options(prompt=None), stream)
        finally:
            sys.stdin = previous
        self.assertEqual(code, 0)
        self.assertEqual(out, "好的\n")
        self.assertEqual(stream.requests[0].messages[-1].content, "来自标准输入")

    def test_empty_stdin_returns_two_without_request(self) -> None:
        stream = FauxStream([FauxStep(text="不该出现")])
        previous = sys.stdin
        sys.stdin = io.StringIO("\n")
        try:
            code, out, err = self.run_print(self.options(prompt=None), stream)
        finally:
            sys.stdin = previous
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(stream.requests), 0)
        self.assertIn("prompt", err)

    def test_retry_is_visible_before_recovery_and_only_on_stderr(self) -> None:
        err = io.StringIO()
        out = io.StringIO()
        retry = RunIssue(
            phase="retrying",
            code="TIMEOUT",
            message="请求超时",
            attempt=1,
            max_retries=2,
            delay_ms=500,
        )

        def stream(request: StreamRequest) -> Iterator[StreamChunk]:
            yield ThinkingDelta(text="考虑中")
            yield retry
            self.assertEqual(err.getvalue(), f"[thinking] 考虑中\n{retry.description}\n")
            yield from FauxStream([FauxStep(text="恢复")])(request)

        code = asyncio.run(run_print(self.options(), stream=stream, out=out, err=err))
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "恢复\n")
        self.assertEqual(err.getvalue().count(retry.description), 1)

    def test_runtime_error_returns_one(self) -> None:
        stream = FauxStream([])
        code, out, err = self.run_print(self.options(), stream)
        self.assertEqual(code, 1)
        self.assertEqual(out, "\n")
        self.assertEqual(err.count("剧本用完了"), 1)

    def test_session_file_is_persisted(self) -> None:
        path = self.root / "session.jsonl"
        stream = FauxStream([FauxStep(text="记住了")])
        code, _, _ = self.run_print(self.options(session_path=str(path)), stream)
        self.assertEqual(code, 0)
        self.assertTrue(path.exists())
        store = SessionStore(path, cwd=str(self.root))
        self.assertGreaterEqual(len(store.messages()), 2)

    def test_extensions_and_skills_reach_runtime(self) -> None:
        extensions = self.root / "extensions"
        extensions.mkdir()
        (extensions / "extra.py").write_text(EXTENSION_SOURCE, encoding="utf-8")
        skills = self.root / "skills"
        skill_dir = skills / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: 演示\n---\n正文\n",
            encoding="utf-8",
        )
        stream = FauxStream([FauxStep(text="ok")])
        code, _, _ = self.run_print(
            self.options(extensions=(str(extensions),), skills=(str(skills),)),
            stream,
        )
        self.assertEqual(code, 0)
        names = {declaration.name for declaration in stream.requests[0].tools}
        self.assertIn("extra", names)
        self.assertIn("skill", names)

    def test_missing_api_key_returns_two(self) -> None:
        options = PrintOptions(
            provider="tai-test",
            model="deepseek-v4.1-flash-1017",
            prompt="你好",
            cwd=str(self.root),
        )
        code, out, err = self.run_print(options, env={})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("缺少 API 密钥", err)

    def test_inline_key_without_credentials_file(self) -> None:
        from tests.test_provider import fake_server, sse

        chunks = sse([{"choices": [{"delta": {"content": "ready"}, "finish_reason": "stop"}]}])
        with (
            fake_server(chunks=chunks) as upstream,
            mock.patch.dict(os.environ, {"DSH_CREDENTIALS": str(self.root / "absent.yaml")}),
        ):
            config = {"baseUrl": upstream.base_url, "apiKey": "inline-test-value"}
            Path(os.environ["TAO_MODELS_FILE"]).write_text(
                json.dumps({"providers": {"tai-test": config}}), encoding="utf-8"
            )
            options = PrintOptions(
                provider="tai-test",
                model="deepseek-v4.1-flash-1017",
                prompt="你好",
                cwd=str(self.root),
            )
            code, out, err = self.run_print(options)
            self.assertEqual((code, out, err), (0, "ready\n", ""))
            self.assertEqual(upstream.auths, ["Bearer inline-test-value"])

    def test_load_refs_reads_refs_section_only(self) -> None:
        path = self.root / "creds.yaml"
        path.write_text(
            'tokens:\n  ignored: no\nrefs:\n  KEY_ONE: "value-1"\n  KEY_TWO: two\n',
            encoding="utf-8",
        )
        self.assertEqual(load_refs(path), {"KEY_ONE": "value-1", "KEY_TWO": "two"})

    def test_credentials_env_merges_refs(self) -> None:
        path = self.root / "creds.yaml"
        path.write_text("refs:\n  TAO_TEST_KEY: value\n", encoding="utf-8")
        previous = os.environ.get("DSH_CREDENTIALS")
        os.environ["DSH_CREDENTIALS"] = str(path)
        try:
            env = credentials_env()
        finally:
            if previous is None:
                os.environ.pop("DSH_CREDENTIALS", None)
            else:
                os.environ["DSH_CREDENTIALS"] = previous
        self.assertEqual(env["TAO_TEST_KEY"], "value")
        self.assertIn("DSH_CREDENTIALS", env)
