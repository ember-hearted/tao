"""人话模式的可观察行为。"""

import asyncio
from pathlib import Path

from agent.general import GeneralAgent
from agent.session import SessionStore
from ai.event import MessageUpdate
from ai.message import Message, SystemMessage, ToolCall
from ai.providers.faux import FauxStep, FauxStream
from app.profiles.default import build_profile


def system_text(messages: list[Message]) -> str:
    return "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))


def lead(root: Path, stream: FauxStream) -> GeneralAgent:
    return GeneralAgent(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        stream=stream,
        cwd=str(root),
        session=SessionStore(root / "lead.jsonl", cwd=str(root)),
    )


def test_brief_rewrites_only_the_last_answer_when_enabled(tmp_path: Path) -> None:
    async def scenario() -> None:
        stream = FauxStream([FauxStep(text="好"), FauxStep(text="原答复"), FauxStep(text="改写")])
        agent = lead(tmp_path, stream)
        assert not agent.brief
        async for _ in agent.run("默认"):
            pass
        assert "人话模式" not in system_text(stream.requests[0].messages)
        base_tools = {tool.name for tool in stream.requests[0].tools}

        agent.set_brief(True)
        assert agent.brief
        async for _ in agent.run("开启"):
            pass
        _, ordinary, rewrite = stream.requests
        assert "人话模式" not in system_text(ordinary.messages)
        assert {tool.name for tool in ordinary.tools} == base_tools
        prompt = system_text(rewrite.messages)
        assert "人话模式" in prompt and "先给结论" in prompt
        assert rewrite.messages[-1].content == "原答复"
        assert not rewrite.tools
        assert "先给结论" not in str(agent.messages)
        assert not agent.error_message
        await agent.close()

        closing = FauxStream([FauxStep(text="关闭")])
        reopened = lead(tmp_path, closing)
        assert reopened.brief
        reopened.set_brief(False)
        async for _ in reopened.run("关闭"):
            pass
        assert "人话模式" not in system_text(closing.requests[-1].messages)
        await reopened.close()

        cold = lead(tmp_path, FauxStream([]))
        assert not cold.brief
        await cold.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_brief_applies_to_main_agent_only_and_composes_with_management(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        child = FauxStream([FauxStep(text="证据")])
        dispatch = ToolCall(
            id="d1", name="dispatch_task", arguments={"name": "audit", "task": "看日志"}
        )
        parent_stream = FauxStream(
            [
                FauxStep(tool_calls=(dispatch,), stop_reason="toolUse"),
                FauxStep(text="已派单"),
                FauxStep(text="已交给审查员"),
            ]
        )
        agent = GeneralAgent(
            profile=build_profile(),
            provider="faux",
            model="faux-1",
            stream=parent_stream,
            stream_factory=lambda _provider, _model: child,
            cwd=str(tmp_path),
            session=SessionStore(tmp_path / "lead.jsonl", cwd=str(tmp_path)),
        )
        agent.set_management(True)
        agent.set_brief(True)
        async for _ in agent.run("验收"):
            pass
        first = parent_stream.requests[0]
        prompt = system_text(first.messages)
        assert "超管模式" in prompt
        assert all("人话模式" not in system_text(r.messages) for r in parent_stream.requests[:-1])
        assert "人话模式" in system_text(parent_stream.requests[-1].messages)
        assert not parent_stream.requests[-1].tools
        assert not agent.error_message
        assert "dispatch_task" in {tool.name for tool in first.tools}
        await agent.wait_for_idle()
        assert "人话模式" not in str(child.requests[-1].messages)
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_brief_switch_while_streaming_survives_reopen(tmp_path: Path) -> None:
    async def scenario() -> None:
        stream = FauxStream([FauxStep(text="好"), FauxStep(text="改写")])
        agent = lead(tmp_path, stream)
        async for event in agent.run("开始"):
            if isinstance(event, MessageUpdate):
                agent.set_brief(True)
        assert agent.brief
        assert len(stream.requests) == 2
        assert "人话模式" in system_text(stream.requests[-1].messages)
        assert "人话模式" not in system_text(stream.requests[0].messages)
        await agent.close()
        next_stream = FauxStream([FauxStep(text="接续"), FauxStep(text="接着做")])
        reopened = lead(tmp_path, next_stream)
        async for _ in reopened.run("继续"):
            pass
        messages = next_stream.requests[0].messages
        assert "人话模式" not in system_text(messages)
        assert "人话模式" in system_text(next_stream.requests[-1].messages)
        assert str(messages).count("人话模式已开启") == 1
        await reopened.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))
