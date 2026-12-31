import asyncio
from dataclasses import replace
from pathlib import Path

from agent.general import GeneralAgent
from agent.lead import Delivery, LeadStore, dispatch
from agent.permissions import Permissions
from agent.projection import RequestHeader
from agent.session import JsonlBackend, SessionStore
from ai.event import MessageEnd, MessageUpdate, ToolExecutionStart
from ai.message import AssistantMessage, SystemMessage, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamRequest
from app.profiles.default import build_profile


def session_for(root: Path) -> SessionStore:
    return SessionStore(root / "session.jsonl", cwd=str(root), backend=JsonlBackend(root))


def make_agent(
    root: Path, stream: FauxStream, permissions: Permissions | None = None
) -> GeneralAgent:
    return GeneralAgent(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        stream=stream,
        cwd=str(root),
        session=session_for(root),
        permissions=permissions,
    )


ALIGN = ToolCall(
    id="align",
    name="align_request",
    arguments={
        "goal": "你想整理目录。",
        "problem": "当前文件难找。",
        "approach": "我会先列出文件。",
    },
)
ALIGN_STEP = FauxStep(tool_calls=(ALIGN,), stop_reason="toolUse")


def offers_alignment(request: StreamRequest) -> bool:
    return any(tool.name == "align_request" for tool in request.tools)


def test_simple_replies_and_direct_tool_calls_need_no_alignment_round(tmp_path: Path) -> None:
    async def scenario() -> None:
        stream = FauxStream(
            [
                FauxStep(text="完成了一半"),
                FauxStep(
                    tool_calls=(ToolCall(id="ls", name="ls", arguments={}),), stop_reason="toolUse"
                ),
                FauxStep(text="文件列表"),
            ]
        )
        agent = make_agent(tmp_path, stream)
        agent.set_align(True)
        for prompt in ["进度如何", "按刚才的方案列出文件"]:
            async for event in agent.run(prompt):
                if isinstance(event, MessageEnd) and isinstance(event.message, AssistantMessage):
                    assert not event.message.alignment
            assert not agent.error_message
        assert [offers_alignment(r) for r in stream.requests] == [True, True, False]
        assert all(r.tool_choice is None for r in stream.requests)
        assert "align_request" in str(stream.requests[0].messages)
        assert "align_request" not in str(stream.requests[-1].messages)
        await agent.close()

    asyncio.run(scenario())


def test_alignment_is_optional_and_independent_from_final_answer(tmp_path: Path) -> None:
    async def scenario() -> None:
        call = ToolCall(id="ls1", name="ls", arguments={})
        finish = ToolCall(id="end", name="finish", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="默认直接回答"),
                ALIGN_STEP,
                FauxStep(tool_calls=(call,), stop_reason="toolUse"),
                FauxStep(tool_calls=(finish,), stop_reason="toolUse"),
                FauxStep(text="文件列表"),
            ]
        )
        agent = make_agent(tmp_path, stream)
        assert not agent.align
        async for _ in agent.run("你好"):
            pass
        agent.set_align(True)
        agent.set_brief(True)
        order: list[str] = []
        async for event in agent.run("整理目录"):
            if isinstance(event, MessageEnd) and isinstance(event.message, AssistantMessage):
                order.append("align" if event.message.alignment else "assistant")
            if isinstance(event, ToolExecutionStart):
                order.append(event.tool_name)
        assert order == ["align", "assistant", "ls", "assistant", "assistant"]
        default, align, work, done, answer = stream.requests
        assert default.tools and "Before acting on a user request" not in str(default.messages)
        assert not offers_alignment(default)
        assert {t.name for t in align.tools} >= {"align_request", "ls", "finish"}
        declaration = next(t for t in align.tools if t.name == "align_request")
        assert declaration.parameters.required == ("goal", "problem", "approach")
        assert align.tool_choice == "required"
        assert not any(map(offers_alignment, [work, done, answer]))
        assert "Brief mode" not in str(align.messages)
        assert work.tools and work.tool_choice == done.tool_choice == "required"
        assert "你想整理目录。 当前文件难找。 我会先列出文件。" in str(work.messages)
        assert work.messages[-1].role == "user"
        assert answer.tool_choice == "none" and "Brief mode" in str(answer.messages)
        assert not agent.error_message
        await agent.close()
        store = session_for(tmp_path)
        headers = [
            RequestHeader.from_dict(e.payload) for e in store.events() if e.type == "request/header"
        ]
        assert [h.phase for h in headers if h.phase] == ["final_answer"]
        reopened = make_agent(tmp_path, FauxStream([FauxStep(text="关闭")]))
        assert reopened.align
        assert any(isinstance(m, AssistantMessage) and m.alignment for m in reopened.messages)
        reopened.set_align(False)
        reopened.set_brief(False)
        async for _ in reopened.run("不用复述"):
            pass
        assert not reopened.error_message
        await reopened.close()
        cold = make_agent(tmp_path, FauxStream([]))
        assert not cold.align
        await cold.close()

    asyncio.run(scenario())


def test_live_switch_applies_to_next_user_input_not_internal_turns(tmp_path: Path) -> None:
    async def scenario() -> None:
        stream = FauxStream(
            [
                FauxStep(text="原始回答"),
                ALIGN_STEP,
                FauxStep(text="执行插话"),
                FauxStep(text="关闭后直接回答"),
                FauxStep(text="内部通知"),
                FauxStep(text="后台任务"),
                ALIGN_STEP,
                FauxStep(text="正常执行"),
            ]
        )
        agent = make_agent(tmp_path, stream)
        async for event in agent.run("原始请求"):
            if not isinstance(event, MessageUpdate) or not event.delta:
                continue
            if len(stream.requests) == 1 and not agent.align:
                agent.set_align(True)
                agent.pending.steering.append(
                    UserMessage(content="插话", queue_id="a", timestamp=1)
                )
            elif len(stream.requests) == 2 and agent.align:
                agent.set_align(False)
                agent.pending.follow_up.append(
                    UserMessage(content="追加", queue_id="b", timestamp=2)
                )
        assert [offers_alignment(r) for r in stream.requests] == [False, True, False, False]
        assert not agent.align
        agent.set_align(True)
        async for _ in agent.run(UserMessage(content="通知", settings_notice=True, timestamp=3)):
            pass
        async for _ in agent.run("后台运行", trusted_input=False):
            pass
        async for _ in agent.run("新的请求"):
            pass
        assert [offers_alignment(r) for r in stream.requests[4:]] == [False, False, True, False]
        assert not agent.error_message
        await agent.close()

    asyncio.run(scenario())


def test_failed_or_interrupted_alignment_never_starts_work(tmp_path: Path) -> None:
    async def scenario() -> None:
        call = ToolCall(id="ls1", name="ls", arguments={})
        for step in [
            FauxStep(tool_calls=(replace(ALIGN, arguments={}),)),
            FauxStep(tool_calls=(replace(ALIGN, arguments={**ALIGN.arguments, "goal": "  "}),)),
            FauxStep(tool_calls=(replace(ALIGN, arguments_error="incomplete"),)),
            FauxStep(tool_calls=(call, ALIGN), stop_reason="toolUse"),
            FauxStep(tool_calls=(ALIGN, ALIGN), stop_reason="toolUse"),
            FauxStep(tool_calls=(ALIGN,), stop_reason="length"),
            ALIGN_STEP,
        ]:
            stream = FauxStream([step, FauxStep(text="不应执行")])
            agent = make_agent(tmp_path, stream)
            agent.set_align(True)
            async for event in agent.run("查文件"):
                assert not isinstance(event, ToolExecutionStart)
                if isinstance(event, MessageUpdate):
                    assert step is ALIGN_STEP
                    await agent.abort()
            assert len(stream.requests) == 1
            if step is ALIGN_STEP:
                assert agent.aborted
            else:
                assert agent.error_message
            await agent.close()

    asyncio.run(scenario())


def test_denied_alignment_leaves_the_normal_request_intact(tmp_path: Path) -> None:
    async def scenario() -> None:
        stream = FauxStream([FauxStep(text="直接回答")])
        permissions = Permissions(mode="bypass", approvals={"align_request": "deny"})
        agent = make_agent(tmp_path, stream, permissions)
        agent.set_align(True)
        async for _ in agent.run("整理目录"):
            pass
        (request,) = stream.requests
        assert request.tools and not offers_alignment(request)
        assert "align_request" not in str(request.messages)
        assert not agent.error_message
        await agent.close()

    asyncio.run(scenario())


def test_repeated_alignment_blocks_the_whole_batch(tmp_path: Path) -> None:
    async def scenario() -> None:
        call = ToolCall(id="ls", name="ls", arguments={})
        stream = FauxStream([ALIGN_STEP, FauxStep(tool_calls=(ALIGN, call), stop_reason="toolUse")])
        agent = make_agent(tmp_path, stream)
        agent.set_align(True)
        async for event in agent.run("整理目录"):
            assert not isinstance(event, ToolExecutionStart)
        assert agent.error_message
        assert [offers_alignment(r) for r in stream.requests] == [True, False]
        await agent.close()

    asyncio.run(scenario())


def test_leader_can_align_but_dispatched_worker_cannot(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = session_for(tmp_path)
        actor = session.ensure_id()
        store = LeadStore(session.backend.directory)
        store.command(actor, {"action": "promote", "path": str(session.path)})
        stream = FauxStream([ALIGN_STEP, FauxStep(text="已分配"), FauxStep(text="已完成")])
        agent = make_agent(tmp_path, stream)
        agent.set_align(True)
        async for _ in agent.run("安排整理目录"):
            pass
        first, second = stream.requests
        assert offers_alignment(first) and not offers_alignment(second)
        assert all("lead_assign" in {t.name for t in r.tools} for r in [first, second])
        store.command(actor, {"action": "demote"})
        item = Delivery("task", actor, session.path, "整理目录", 1)
        token = dispatch.set(item)
        try:
            async for _ in agent.run(item.prompt()):
                pass
        finally:
            dispatch.reset(token)
        assert not offers_alignment(stream.requests[-1])
        assert "Worker protocol" in str(stream.requests[-1].messages)
        await agent.close()

    asyncio.run(scenario())


def test_restored_rules_keep_custom_instructions_without_forced_alignment(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = session_for(tmp_path)
        store.append_message(
            SystemMessage(
                content="",
                timestamp=1,
                sections={
                    "rules": (
                        "<rules>\n- Keep this rule\n"
                        "- Before acting on a user request, restate the user's goal and the "
                        "problem it solves in your own words, then proceed\n</rules>"
                    )
                },
            )
        )
        stream = FauxStream([FauxStep(text="直接回答")])
        agent = make_agent(tmp_path, stream)
        async for _ in agent.run("旧会话"):
            pass
        (request,) = stream.requests
        assert "Keep this rule" in str(request.messages)
        assert "Before acting on a user request" not in agent.prompt_text
        assert "Before acting on a user request" not in str(request.messages)
        await agent.close()

    asyncio.run(scenario())
