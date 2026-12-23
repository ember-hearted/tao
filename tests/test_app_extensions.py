"""全局扩展目录与启动期扩展错误输出的行为自检.

conftest 把 ~/.tao/extensions 指到临时目录下的 .tao/extensions, 所以在
tmp_path / ".tao" / "extensions" 写文件就是写用户级扩展; 不创建这个目录
就代表用户没有全局扩展.
"""

from __future__ import annotations

import asyncio
import io
import textwrap
from pathlib import Path
from unittest import mock

import app.agents as app_agents
from agent.profile import AgentProfile
from agent.session import SessionStore
from ai.message import TextContent, ToolCall, ToolResultMessage
from ai.providers.faux import FauxStep, FauxStream
from app.agents import build_general_agent, merge_extension_dirs
from app.print_mode import PrintOptions, run_print
from app.profiles.default import build_profile
from app.repl import ReplOptions, run_repl
from app.web import ServeOptions, WebApp
from app.web.server import run_web

TOOL_SOURCE = """
from ai.message import TextContent
from ai.tool import JsonSchemaObject, ToolResult


class ExtensionTool:
    name = "__NAME__"
    label = "__NAME__"
    description = "测试扩展工具."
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
        return ToolResult(content=[TextContent(text="__REPLY__")])


def activate(api):
    api.register_tool(ExtensionTool())
"""

BAD_EXTENSION = """
from agent.extensions import ExtensionAPI


def activate(api: ExtensionAPI) -> None:
    raise RuntimeError("全局扩展坏了")
"""


def write_extension(directory: Path, name: str, source: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    return path


def write_tool_extension(directory: Path, name: str, tool: str, reply: str) -> Path:
    source = TOOL_SOURCE.replace("__NAME__", tool).replace("__REPLY__", reply)
    return write_extension(directory, name, source)


def tool_names(stream: FauxStream) -> set[str]:
    return {declaration.name for declaration in stream.requests[0].tools}


def tool_reply(stream: FauxStream) -> str:
    message = stream.requests[1].messages[-1]
    assert isinstance(message, ToolResultMessage)
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


def extension_error_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("[extension]")]


def scripted_input(lines: list[str]):
    pending = list(lines)

    def read(_prompt: str) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    return read


class _FakeWebServer:
    """替身服务: 只让 run_web 走完装配并返回."""

    def __init__(self, app: WebApp, *, host: str, port: int) -> None:
        self.app = app
        self.url = f"http://{host}:{port}"

    def __enter__(self) -> _FakeWebServer:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.app.close()

    def serve_forever(self) -> None:
        return None


def test_global_extension_registers_and_executes_through_print(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    write_tool_extension(global_dir, "extra.py", "extra", "extra-ok")
    call = ToolCall(id="c1", name="extra", arguments={})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="好了")]
    )
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="跑一下",
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert "extra" in tool_names(stream)
    assert tool_reply(stream) == "extra-ok"
    assert out.getvalue() == "\n好了\n"
    assert err.getvalue() == "[tool] extra\n[tool] extra ok\n"


def test_missing_global_dir_leaves_no_extension_registry(tmp_path: Path) -> None:
    assert not app_agents.global_extensions_dir().exists()
    agent = build_general_agent(
        profile=build_profile(),
        stream=FauxStream([]),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        session=SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path)),
    )
    assert agent.extensions is None


def test_merge_extension_dirs_puts_cli_then_profile_then_global(tmp_path: Path) -> None:
    cli = tmp_path / "cli"
    profile_dir = tmp_path / "profile"
    global_dir = tmp_path / ".tao" / "extensions"
    global_dir.mkdir(parents=True)
    profile = AgentProfile(name="demo", extensions=(profile_dir,))

    work = tmp_path / "work"
    work.mkdir()
    assert merge_extension_dirs([str(cli)], profile, cwd=str(work)) == (
        str(cli),
        str(profile_dir),
        str(global_dir),
    )


def test_merge_extension_dirs_dedupes_by_string(tmp_path: Path) -> None:
    cli = tmp_path / "cli"
    profile_dir = tmp_path / "profile"
    global_dir = tmp_path / ".tao" / "extensions"
    global_dir.mkdir(parents=True)
    profile = AgentProfile(name="demo", extensions=(cli, profile_dir, global_dir))

    work = tmp_path / "work"
    work.mkdir()
    assert merge_extension_dirs([str(cli), str(cli), str(global_dir)], profile, cwd=str(work)) == (
        str(cli),
        str(global_dir),
        str(profile_dir),
    )


def test_merge_extension_dirs_skips_missing_global_dir(tmp_path: Path) -> None:
    cli = tmp_path / "cli"
    profile_dir = tmp_path / "profile"
    profile = AgentProfile(name="demo", extensions=(profile_dir,))

    work = tmp_path / "work"
    work.mkdir()
    merged = merge_extension_dirs([str(cli)], profile, cwd=str(work))

    assert merged == (str(cli), str(profile_dir))


def test_broken_global_extension_is_reported_by_print(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    write_tool_extension(global_dir, "good.py", "extra", "extra-ok")
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    call = ToolCall(id="c1", name="extra", arguments={})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="好了")]
    )
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                prompt="跑一下",
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert "extra" in tool_names(stream)
    assert tool_reply(stream) == "extra-ok"
    errors = extension_error_lines(err.getvalue())
    assert len(errors) == 1
    assert str(bad_path) in errors[0]
    assert "RuntimeError" in errors[0]
    assert "全局扩展坏了" in errors[0]


def test_broken_global_extension_is_reported_by_repl(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    write_tool_extension(global_dir, "good.py", "extra", "extra-ok")
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    call = ToolCall(id="c1", name="extra", arguments={})
    stream = FauxStream(
        [FauxStep(tool_calls=(call,), stop_reason="toolUse"), FauxStep(text="好了")]
    )
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_repl(
            ReplOptions(
                provider="faux",
                model="faux-1",
                session_path=str(tmp_path / "session.jsonl"),
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            input_fn=scripted_input(["跑一下"]),
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert "好了\n" in out.getvalue()
    assert "[tool] extra ok\n" in err.getvalue()
    errors = extension_error_lines(err.getvalue())
    assert len(errors) == 1
    assert str(bad_path) in errors[0]
    assert "RuntimeError" in errors[0]
    assert "全局扩展坏了" in errors[0]


def test_broken_global_extension_is_reported_by_serve(tmp_path: Path) -> None:
    global_dir = tmp_path / ".tao" / "extensions"
    bad_path = write_extension(global_dir, "bad.py", BAD_EXTENSION)
    out, err = io.StringIO(), io.StringIO()
    options = ServeOptions(
        provider="faux",
        model="faux-1",
        session_path=str(tmp_path / "session.jsonl"),
        cwd=str(tmp_path),
        port=0,
    )

    with mock.patch("app.web.server.WebServer", _FakeWebServer):
        code = run_web(options, stream=FauxStream([]), out=out, err=err)

    assert code == 0
    errors = extension_error_lines(err.getvalue())
    assert len(errors) == 1
    assert str(bad_path) in errors[0]
    assert "RuntimeError" in errors[0]
    assert "全局扩展坏了" in errors[0]


def test_cli_and_profile_extension_dirs_still_load(tmp_path: Path) -> None:
    assert not app_agents.global_extensions_dir().exists()
    cli_dir = tmp_path / "cli-extensions"
    profile_dir = tmp_path / "profile-extensions"
    write_tool_extension(cli_dir, "cli.py", "cli_tool", "cli-ok")
    write_tool_extension(profile_dir, "profile.py", "profile_tool", "profile-ok")
    profile = AgentProfile(name="demo", extensions=(profile_dir,))
    stream = FauxStream([FauxStep(text="好了")])
    out, err = io.StringIO(), io.StringIO()

    code = asyncio.run(
        run_print(
            PrintOptions(
                provider="faux",
                model="faux-1",
                agent=profile,
                prompt="看工具",
                cwd=str(tmp_path),
                extensions=(str(cli_dir),),
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )

    assert code == 0
    assert {"cli_tool", "profile_tool"} <= tool_names(stream)
    assert err.getvalue() == ""
