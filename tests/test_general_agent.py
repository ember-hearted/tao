"""通用 agent 装配的验收测试.

证明: 领域声明只给提示, 工具与审批; 通用能力 (扩展, 技能, 压缩, 子代理,
任务板, 定时任务, IM, 权限) 自动接线; 外部领域文件可被 app 直接运行.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from agent.extensions import ExtensionRegistry
from agent.general import ConfirmTool, GeneralAgent
from agent.im import FileImAdapter, ImService
from agent.permissions import Permissions
from agent.profile import AgentProfile, ContextMode, ProfileError, load_profile
from agent.runtime import Runtime
from agent.schedule import ScheduleService
from ai.message import JsonValue, Message, SystemMessage, TextContent, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)
from app.agents import resolve_profile
from app.print_mode import PrintOptions, run_print


class EchoTool:
    name: str = "echo"
    label: str = "回声"
    description: str = "把 text 原样返回"
    prompt_snippet: str | None = "echo: 回声"
    prompt_guidelines: str | None = None
    constrained_sampling: ConstrainedSampling | None = None
    read_only: bool = True
    category: ToolCategory = "read"
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    output_schema: JsonValue = None
    parameters: JsonSchemaObject = JsonSchemaObject(
        properties={"text": {"type": "string"}}, required=("text",)
    )

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        return args if isinstance(args, dict) else {}

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        text = params.get("text")
        return make_result(f"ECHO:{text}" if isinstance(text, str) else "ECHO:")


def _all_text(messages: Sequence[Message]) -> str:
    parts: list[str] = []
    for message in messages:
        if isinstance(message, SystemMessage) and message.sections:
            parts.extend(value for value in message.sections.values() if isinstance(value, str))
        content = message.content
        if isinstance(content, str):
            parts.append(content)
        else:
            for block in content:
                if isinstance(block, TextContent):
                    parts.append(block.text)
    return "\n".join(parts)


async def _consume(agent: Runtime, text: str) -> None:
    async for _event in agent.run(text):
        pass


def _run(agent: Runtime, text: str = "开始") -> None:
    asyncio.run(_consume(agent, text))


def _profile(
    *,
    system: str = "你是知识库助手.",
    tools: Sequence[EchoTool] = (EchoTool(),),
    approvals: dict[str, Literal["allow", "ask", "deny"]] | None = None,
) -> AgentProfile:
    from agent.profile import ToolApproval

    typed_approvals: dict[str, ToolApproval] = {} if approvals is None else approvals
    return AgentProfile(name="kb", system=system, tools=tools, approvals=typed_approvals)


def _agent(
    tmp_path: Path,
    profile: AgentProfile,
    *,
    stream: FauxStream | None = None,
    confirm: ConfirmTool | None = None,
    context_window: int | None = None,
    schedule: ScheduleService | None = None,
    im: ImService | None = None,
    extensions: ExtensionRegistry | Sequence[str | Path] | None = None,
    skills: Sequence[Path] | None = None,
) -> GeneralAgent:
    return GeneralAgent(
        profile=profile,
        stream=stream if stream is not None else FauxStream([]),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        permissions=Permissions(mode="allow"),
        confirm=confirm,
        context_window=context_window,
        schedule=schedule,
        im=im,
        extensions=extensions,
        skills=skills,
    )


def _extension_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "extensions"
    directory.mkdir()
    (directory / "upper.py").write_text(
        "from __future__ import annotations\n"
        "from ai.message import JsonValue\n"
        "from ai.tool import JsonSchemaObject, ToolContext, ToolResult, ToolUpdate, make_result\n"
        "from agent.extensions import ExtensionAPI\n"
        "class UpperTool:\n"
        "    name = 'upper'\n"
        "    label = '大写'\n"
        "    description = '转大写'\n"
        "    prompt_snippet = 'upper: 大写'\n"
        "    prompt_guidelines = None\n"
        "    constrained_sampling = None\n"
        "    read_only = True\n"
        "    category = 'read'\n"
        "    execution_mode = 'parallel'\n"
        "    output_schema = None\n"
        "    parameters = JsonSchemaObject(\n"
        "        properties={'text': {'type': 'string'}}, required=('text',)\n"
        "    )\n"
        "    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:\n"
        "        return args if isinstance(args, dict) else {}\n"
        "    async def execute(self, tool_call_id: str, params: dict[str, JsonValue], "
        "context: ToolContext, on_update: ToolUpdate | None = None) -> ToolResult:\n"
        "        del tool_call_id, context, on_update\n"
        "        raw = params.get('text')\n"
        "        return make_result(raw.upper() if isinstance(raw, str) else '')\n"
        "def activate(api: ExtensionAPI) -> None:\n"
        "    api.register_tool(UpperTool())\n",
        encoding="utf-8",
    )
    return directory


def _skill_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "skills" / "guide"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: guide\ndescription: 领域手册\n---\n先查证再回答.\n",
        encoding="utf-8",
    )
    return directory


def test_general_agent_wires_generic_capabilities_and_extensions(tmp_path: Path) -> None:
    schedule = ScheduleService(tmp_path / "schedule.json")
    im = ImService(tmp_path / "im")
    im.register_adapter(FileImAdapter(tmp_path / "im"), default=True)
    extension_dir = _extension_dir(tmp_path)
    skill = _skill_dir(tmp_path)
    agent = _agent(
        tmp_path,
        _profile(),
        schedule=schedule,
        im=im,
        extensions=[str(extension_dir)],
        skills=[skill],
    )
    names = set(agent.tool_names)
    expected = {
        "echo",
        "upper",
        "skill",
        "subagent",
        "send_message",
        "list_agents",
        "wait_agent",
        "team_task_add",
        "team_task_claim",
        "team_task_complete",
        "team_task_release",
        "team_task_reopen",
        "team_task_reassign",
        "team_task_list",
        "schedule_create",
        "schedule_list",
        "schedule_view",
        "schedule_edit",
        "im_history",
        "im_read",
        "im_send",
        "im_reply",
    }
    assert expected <= names
    assert "你是知识库助手." in agent.prompt_text
    assert agent.profile.name == "kb"
    assert agent.team_board.enabled is True
    assert agent.schedule is schedule
    assert agent.im is im


def test_profile_declared_approval_ask_denies_without_channel_or_confirm(tmp_path: Path) -> None:
    profile = _profile(approvals={"echo": "ask"})
    stream = FauxStream(
        [
            FauxStep(
                tool_calls=(_tool_call("call-1", "echo", {"text": "hi"}),), stop_reason="toolUse"
            ),
            FauxStep(text="完成"),
        ]
    )
    agent = _agent(tmp_path, profile, stream=stream)
    _run(agent)
    assert "需要人工审批" in _all_text(stream.requests[1].messages)
    assert "ECHO:hi" not in _all_text(stream.requests[1].messages)


def test_profile_declared_approval_ask_accepts_confirm_true(tmp_path: Path) -> None:
    profile = _profile(approvals={"echo": "ask"})
    stream = FauxStream(
        [
            FauxStep(
                tool_calls=(_tool_call("call-1", "echo", {"text": "hi"}),), stop_reason="toolUse"
            ),
            FauxStep(text="完成"),
        ]
    )
    calls: list[str] = []

    async def confirm(name: str, args: dict[str, JsonValue]) -> bool:
        del args
        calls.append(name)
        return True

    agent = _agent(tmp_path, profile, stream=stream, confirm=confirm)
    _run(agent)
    assert calls == ["echo"]
    assert "ECHO:hi" in _all_text(stream.requests[1].messages)


def test_profile_declared_deny_blocks_even_with_confirm(tmp_path: Path) -> None:
    profile = _profile(approvals={"echo": "deny"})
    stream = FauxStream(
        [
            FauxStep(
                tool_calls=(_tool_call("call-1", "echo", {"text": "hi"}),), stop_reason="toolUse"
            ),
            FauxStep(text="完成"),
        ]
    )

    async def confirm(name: str, args: dict[str, JsonValue]) -> bool:
        del name, args
        return True

    agent = _agent(tmp_path, profile, stream=stream, confirm=confirm)
    _run(agent)
    text = _all_text(stream.requests[1].messages)
    assert "领域声明禁止调用工具 echo" in text
    assert "ECHO:hi" not in text


def test_domain_switches_relay_and_persistence(tmp_path: Path) -> None:
    from agent.session import SessionStore
    from agent.sql_sessions import SQLiteBackend
    from ai.sse import EventBuffer

    profile = AgentProfile(
        name="reports",
        system="original",
        tools=(EchoTool(),),
        subagents=False,
        team=False,
        schedule=False,
        im=False,
    )
    backend = SQLiteBackend(tmp_path / "db", directory=tmp_path)
    relay = EventBuffer()
    agent = GeneralAgent(
        profile=profile,
        stream=FauxStream([FauxStep(text="saved")]),
        system="override",
        provider="faux",
        model="faux-1",
        session_backend=backend,
        relay=relay,
        cwd=str(tmp_path),
    )
    assert agent.tool_names == ("echo",)
    _run(agent)
    assert "override" in agent.prompt_text and "original" not in agent.prompt_text
    assert relay.events_since(0)[-1].type == "agent_end"
    assert relay.draft() == {}
    [(_, _, path, _)] = backend.files()
    assert "saved" in _all_text(SessionStore(path, cwd=str(tmp_path), backend=backend).messages())


def test_context_mode_validation() -> None:
    assert AgentProfile(name="default").context_mode is ContextMode.FULL
    assert AgentProfile(name="full", context_mode=ContextMode.FULL).window_size is None
    for invalid in (None, 0, -1, True):
        with pytest.raises(ProfileError, match="window_size"):
            AgentProfile(name="bad", context_mode=ContextMode.SLIDING, window_size=invalid)
    with pytest.raises(ProfileError, match="window_size"):
        AgentProfile(name="bad", window_size=1)


@pytest.mark.parametrize("mode", ["full", "sliding", "slidng"])
def test_external_profile_rejects_string_context_mode(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "profile.py"
    path.write_text(
        "from agent.profile import AgentProfile\n"
        f'profile = AgentProfile(name="example", context_mode={mode!r})\n',
        encoding="utf-8",
    )
    with pytest.raises(ProfileError, match="context_mode"):
        load_profile(path)


def test_sliding_profile_preserves_tool_batch_and_full_history(tmp_path: Path) -> None:
    stream = FauxStream(
        [
            FauxStep(text="旧答复\n不在摘要里", thinking="不要带入"),
            FauxStep(
                tool_calls=(_tool_call("call-1", "echo", {"text": "hi"}),), stop_reason="toolUse"
            ),
            FauxStep(text="完成"),
            FauxStep(text="继续"),
        ]
    )
    profile = replace(_profile(), context_mode=ContextMode.SLIDING, window_size=1)
    agent = _agent(tmp_path, profile, stream=stream)
    _run(agent, "旧问题\n详情")
    _run(agent, "用工具")
    second = stream.requests[2].messages
    assert [m.role for m in second[-4:]] == ["user", "user", "assistant", "toolResult"]
    assert second[-4].content == "(previous conversation summary)\nUser: 旧问题\nAssistant: 旧答复"
    assert second[-3].content == "用工具"
    assert "ECHO:hi" in _all_text(second)
    _run(agent, "后续")
    assert "Tool echo succeeded" in str(stream.requests[-1].messages[-2].content)
    assert "不在摘要里" in _all_text(agent.messages)
    assert "不在摘要里" not in _all_text(stream.requests[-1].messages)


def test_general_agent_enables_compaction_from_model_config(tmp_path: Path) -> None:
    stream = FauxStream(
        [
            FauxStep(text="a" * 1000),
            FauxStep(text="语义摘要"),
            FauxStep(text="第二轮答复"),
        ]
    )
    agent = GeneralAgent(
        profile=_profile(),
        stream=stream,
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        permissions=Permissions(mode="allow"),
        context_window=1000,
    )
    _run(agent, "问题1\n关键细节" + "x" * 1200)
    _run(agent, "问题2" + "y" * 1200)
    assert len(stream.requests) == 3
    summary, resumed = stream.requests[1:]
    assert not summary.tools
    assert "关键细节" in str(summary.messages[-1].content)
    assert "问题2" not in str(summary.messages[-1].content)
    assert isinstance(resumed.messages[0], SystemMessage)
    assert resumed.messages[1].content == "(previous conversation summary)\n语义摘要"
    assert "问题2" in str(resumed.messages[-1].content)
    assert "第二轮答复" in _all_text(agent.messages)
    configured = GeneralAgent(
        profile=_profile(),
        stream=FauxStream([]),
        provider="deepseek",
        model="deepseek-chat",
        cwd=str(tmp_path),
        permissions=Permissions(mode="allow"),
    )
    assert configured.context_window == 128000
    configured.set_model("faux", "faux-1")
    assert configured.context_window is None
    agent.set_model("deepseek", "deepseek-chat")
    assert agent.context_window == 1000


def test_external_profile_runs_through_print_without_workspace_tools(tmp_path: Path) -> None:
    module = tmp_path / "kb_agent.py"
    module.write_text(
        "from __future__ import annotations\n"
        "from ai.message import JsonValue\n"
        "from ai.tool import JsonSchemaObject, ToolContext, ToolResult, ToolUpdate, make_result\n"
        "from agent.profile import AgentProfile\n"
        "class KbTool:\n"
        "    name = 'kb_lookup'\n"
        "    label = '查库'\n"
        "    description = '查领域知识库'\n"
        "    prompt_snippet = 'kb_lookup: 查领域知识库'\n"
        "    prompt_guidelines = '回答前先用 kb_lookup 查证'\n"
        "    constrained_sampling = None\n"
        "    read_only = True\n"
        "    category = 'read'\n"
        "    execution_mode = 'parallel'\n"
        "    output_schema = None\n"
        "    parameters = JsonSchemaObject(\n"
        "        properties={'query': {'type': 'string'}}, required=('query',)\n"
        "    )\n"
        "    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:\n"
        "        return args if isinstance(args, dict) else {}\n"
        "    async def execute(self, tool_call_id: str, params: dict[str, JsonValue], "
        "context: ToolContext, on_update: ToolUpdate | None = None) -> ToolResult:\n"
        "        del tool_call_id, context, on_update\n"
        "        q = params.get('query')\n"
        "        return make_result('结果:' + (q if isinstance(q, str) else ''))\n"
        "def build_profile() -> AgentProfile:\n"
        "    return AgentProfile(\n"
        "        name='knowledge', system='你是知识领域助手.', tools=(KbTool(),)\n"
        "    )\n",
        encoding="utf-8",
    )
    stream = FauxStream([FauxStep(text="好的")])
    import io

    out = io.StringIO()
    err = io.StringIO()
    code = asyncio.run(
        run_print(
            PrintOptions(
                agent=str(module),
                provider="faux",
                model="faux-1",
                prompt="问",
                cwd=str(tmp_path),
                approval="allow",
            ),
            stream=stream,
            out=out,
            err=err,
        )
    )
    assert code == 0, err.getvalue()
    names = {declaration.name for declaration in stream.requests[0].tools}
    assert "kb_lookup" in names
    assert "team_task_add" in names
    assert "schedule_create" in names
    assert "im_send" in names
    assert "read" not in names
    assert "write" not in names
    assert "你是知识领域助手." in _all_text(stream.requests[0].messages)


def test_resolve_profile_finds_workspace_agents_dir(tmp_path: Path) -> None:
    agents = tmp_path / ".agents" / "agents"
    agents.mkdir(parents=True)
    (agents / "mini.py").write_text(
        "from agent.profile import AgentProfile\n"
        "profile = AgentProfile(name='mini', system='迷你助手')\n",
        encoding="utf-8",
    )
    profile = resolve_profile("mini", str(tmp_path))
    assert profile.name == "mini"
    assert profile.system == "迷你助手"


def _tool_call(call_id: str, name: str, arguments: dict[str, JsonValue]):
    from ai.message import ToolCall

    return ToolCall(id=call_id, name=name, arguments=arguments)


def test_subagent_notice_waits_for_the_tool_batch_before_it_lands(tmp_path: Path) -> None:
    from agent.session import SessionStore
    from ai.message import AssistantMessage, ToolCall, ToolResultMessage
    from app.profiles.default import build_profile

    child = FauxStream([FauxStep(text="child done")])
    parent_stream = FauxStream(
        [
            FauxStep(
                tool_calls=(_tool_call("spawn-1", "subagent", {"name": "worker", "task": "做事"}),),
                stop_reason="toolUse",
            ),
            FauxStep(
                tool_calls=(
                    _tool_call(
                        "wait-1",
                        "wait_agent",
                        {"targets": ["lead/worker"], "timeout": 5},
                    ),
                ),
                stop_reason="toolUse",
            ),
            FauxStep(text="收到"),
        ]
    )
    path = tmp_path / "lead.jsonl"
    agent = GeneralAgent(
        profile=build_profile(),
        stream=parent_stream,
        provider="faux",
        model="faux-1",
        stream_factory=lambda _p, _m: child,
        cwd=str(tmp_path),
        session=SessionStore(path, cwd=str(tmp_path)),
        permissions=Permissions(mode="allow"),
    )

    async def first_turn() -> None:
        async for _event in agent.run("派个子代理"):
            pass
        await agent.wait_for_idle()
        await agent.close()

    asyncio.run(first_turn())

    resumed_stream = FauxStream([FauxStep(text="继续")])
    resumed = GeneralAgent(
        profile=build_profile(),
        stream=resumed_stream,
        provider="faux",
        model="faux-1",
        stream_factory=lambda _p, _m: FauxStream([]),
        cwd=str(tmp_path),
        session=SessionStore(path, cwd=str(tmp_path)),
        permissions=Permissions(mode="allow"),
    )

    async def next_turn() -> None:
        async for _event in resumed.run("下一步"):
            pass
        await resumed.wait_for_idle()
        await resumed.close()

    asyncio.run(next_turn())
    messages = resumed_stream.requests[0].messages
    call_index = next(
        i
        for i, message in enumerate(messages)
        if isinstance(message, AssistantMessage)
        and any(isinstance(block, ToolCall) and block.id == "wait-1" for block in message.content)
    )
    result = messages[call_index + 1]
    assert isinstance(result, ToolResultMessage)
    assert result.tool_call_id == "wait-1"
    notice = messages[call_index + 2]
    assert isinstance(notice, UserMessage)
    assert isinstance(notice.content, str)
    assert notice.content.startswith("source=subagent name=lead/worker status=completed")
