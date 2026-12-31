import asyncio
from pathlib import Path

from agent.general import GeneralAgent
from agent.projection import RequestHeader
from agent.session import SessionStore
from ai.event import MessageEnd, MessageUpdate, ToolExecutionStart
from ai.message import AssistantMessage, SystemMessage, ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from app.profiles.default import build_profile


def make_agent(root: Path, stream: FauxStream) -> GeneralAgent:
    return GeneralAgent(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        stream=stream,
        cwd=str(root),
        session=SessionStore(root / "session.jsonl", cwd=str(root)),
    )


def test_alignment_is_optional_and_independent_from_final_answer(tmp_path: Path) -> None:
    async def scenario() -> None:
        call = ToolCall(id="ls1", name="ls", arguments={})
        finish = ToolCall(id="end", name="finish", arguments={})
        stream = FauxStream(
            [
                FauxStep(text="默认直接回答"),
                FauxStep(text="你想看看目录里有哪些文件。"),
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
        async for event in agent.run("列出文件"):
            if isinstance(event, MessageEnd) and isinstance(event.message, AssistantMessage):
                order.append("align" if event.message.alignment else "assistant")
            if isinstance(event, ToolExecutionStart):
                order.append(event.tool_name)
        assert order == ["align", "assistant", "ls", "assistant", "assistant"]
        default, align, work, done, answer = stream.requests
        assert default.tools and "Before acting on a user request" not in str(default.messages)
        assert not align.tools and align.tool_choice == "none"
        assert "Brief mode" not in str(align.messages)
        assert work.tools and work.tool_choice == done.tool_choice == "required"
        assert "你想看看目录里有哪些文件" in str(work.messages)
        assert work.messages[-1].role == "user"
        assert answer.tool_choice == "none" and "Brief mode" in str(answer.messages)
        assert not agent.error_message
        await agent.close()
        store = SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path))
        headers = [
            RequestHeader.from_dict(e.payload) for e in store.events() if e.type == "request/header"
        ]
        assert [h.phase for h in headers if h.phase] == ["alignment", "final_answer"]
        prompt = next(h.system_message for h in headers if h.phase == "alignment")
        assert prompt and prompt in align.messages and prompt not in work.messages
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
                FauxStep(text="理解插话"),
                FauxStep(text="执行插话"),
                FauxStep(text="关闭后直接回答"),
                FauxStep(text="内部通知"),
                FauxStep(text="后台任务"),
                FauxStep(text="新请求对齐"),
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
        assert [r.tool_choice for r in stream.requests] == [None, "none", None, None]
        assert not agent.align
        agent.set_align(True)
        async for _ in agent.run(UserMessage(content="通知", settings_notice=True, timestamp=3)):
            pass
        async for _ in agent.run("后台运行", trusted_input=False):
            pass
        async for _ in agent.run("新的请求"):
            pass
        assert [r.tool_choice for r in stream.requests[4:]] == [None, None, "none", None]
        assert not agent.error_message
        await agent.close()

    asyncio.run(scenario())


def test_failed_or_interrupted_alignment_never_starts_work(tmp_path: Path) -> None:
    async def scenario() -> None:
        call = ToolCall(id="ls1", name="ls", arguments={})
        for step in [
            FauxStep(thinking="仅思考", text="  "),
            FauxStep(text="强行调用", tool_calls=(call,), stop_reason="toolUse"),
            FauxStep(text="截断", stop_reason="length"),
            FauxStep(text="用户中止"),
        ]:
            stream = FauxStream([step, FauxStep(text="不应执行")])
            agent = make_agent(tmp_path, stream)
            agent.set_align(True)
            async for event in agent.run("查文件"):
                assert not isinstance(event, ToolExecutionStart)
                if isinstance(event, MessageUpdate) and step.text == "用户中止":
                    await agent.abort()
            assert len(stream.requests) == 1
            assert agent.aborted or agent.error_message
            await agent.close()

    asyncio.run(scenario())


def test_restored_rules_keep_custom_instructions_without_forced_alignment(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path))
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
