import asyncio
from pathlib import Path

from agent.extensions import ExtensionDraft, ExtensionRegistry, QuickAction
from agent.general import GeneralAgent
from agent.session import SessionStore
from ai.event import MessageUpdate
from ai.message import (
    AssistantMessage,
    Message,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from ai.providers.faux import FauxStep, FauxStream
from app.profiles.default import build_profile


def agent_for(path: Path, stream: FauxStream, model: str = "a") -> GeneralAgent:
    registry = ExtensionRegistry()
    draft = ExtensionDraft()
    draft.register_quick_action(
        QuickAction(id="q", label="短答", kind="switch", prompt="回答用十个字")
    )
    registry.commit(draft)
    return GeneralAgent(
        profile=build_profile(),
        stream=stream,
        provider="faux",
        model=model,
        cwd=str(path),
        session=SessionStore(path / "session.jsonl", cwd=str(path)),
        extensions=registry,
    )


def notices(messages: list[Message]) -> list[str]:
    return [
        m.content
        for m in messages
        if isinstance(m, UserMessage)
        and m.settings_notice
        and isinstance(m.content, str)
        and m.content.startswith('<system-reminder kind="settings-change">')
    ]


def test_live_switch_preserves_pending_calls_and_refreshes_the_following_request(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        call = ToolCall(id="old", name="ls", arguments={"path": "."})
        old = FauxStream([FauxStep(text="查", tool_calls=(call,), stop_reason="toolUse")])
        step = ToolCall(id="lead", name="list_agents", arguments={})
        new = FauxStream(
            [FauxStep(text="看", tool_calls=(step,), stop_reason="toolUse"), FauxStep(text="完")]
        )
        agent = agent_for(tmp_path, old)
        async for event in agent.run("检查"):
            if not isinstance(event, MessageUpdate):
                continue
            if event.delta == "查":
                agent.set_model("other", "b")
                agent.set_stream(new)
                agent.set_thinking_level("high")
                agent.set_management(True)
                agent.set_brief(True)
                agent.set_quick_action_active("q", True)
                agent.set_quick_action_active("q", True)
            if event.delta == "看":
                agent.set_management(False)
                agent.set_brief(False)
                agent.set_quick_action_active("q", False)
                agent.set_thinking_level("low")

        assert not agent.error_message
        assert len(old.requests) == 1 and not notices(old.requests[0].messages)
        first, second = new.requests
        assert first.thinking_level == "high" and second.thinking_level == "low"
        assert "bash" not in {tool.name for tool in first.tools}
        assert "dispatch_task" in {tool.name for tool in first.tools}
        assert "bash" in {tool.name for tool in second.tools}
        assert "dispatch_task" not in {tool.name for tool in second.tools}
        assert isinstance(first.messages[0], SystemMessage)
        assert "回答用十个字" in str(first.messages[0].content)
        assert "回答用十个字" not in str(second.messages[0].content)
        assert "Management mode" not in str(second.messages[0].content)
        changes = "\n".join(notices(first.messages))
        assert "faux/a" in changes and "other/b" in changes
        assert "bash" in changes and "dispatch_task" in changes
        assert changes.count("短答") == 1
        assert "disabled" in notices(second.messages)[-1]
        assert notices(agent.messages) == notices(second.messages)
        assistants = [m for m in agent.messages if isinstance(m, AssistantMessage)]
        assert [(m.provider, m.model) for m in assistants] == [
            ("faux", "a"),
            ("other", "b"),
            ("other", "b"),
        ]
        for index, message in enumerate(agent.messages):
            if isinstance(message, ToolResultMessage):
                assert not message.is_error
                assert isinstance(agent.messages[index - 1], AssistantMessage)
        await agent.close()

    asyncio.run(scenario())


def test_model_notice_tracks_actual_route_across_reopen(tmp_path: Path) -> None:
    async def scenario() -> None:
        before = FauxStream([FauxStep(text="旧")])
        agent = agent_for(tmp_path, before)
        agent.set_model("faux", "b")
        async for _ in agent.run("第一条"):
            pass
        assert not notices(before.requests[0].messages)
        agent.set_model("faux", "c")
        await agent.close()
        after = FauxStream([FauxStep(text="新"), FauxStep(text="同")])
        agent = agent_for(tmp_path, after, "c")
        async for _ in agent.run("第二条"):
            pass
        agent.set_model("faux", "b")
        agent.set_model("faux", "c")
        agent.set_thinking_level("high")
        async for _ in agent.run("第三条"):
            pass
        first, second = after.requests
        changes = notices(first.messages)
        assert (
            len(changes) == 1
            and "generated by b" in changes[0]
            and "continuing with c" in changes[0]
        )
        assert changes == notices(second.messages)
        await agent.close()

    asyncio.run(scenario())


def test_disabling_management_during_dispatch_does_not_drop_child(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatch = ToolCall(
            id="d", name="dispatch_task", arguments={"name": "test", "task": "检查"}
        )
        stream = FauxStream(
            [
                FauxStep(text="派", tool_calls=(dispatch,), stop_reason="toolUse"),
                FauxStep(text="收到"),
            ]
        )
        child = FauxStream([FauxStep(text="核验完毕")])
        agent = GeneralAgent(
            profile=build_profile(),
            provider="faux",
            model="a",
            stream=stream,
            stream_factory=lambda _provider, _model: child,
            session=SessionStore(tmp_path / "s.jsonl", cwd=str(tmp_path)),
            cwd=str(tmp_path),
        )
        agent.set_management(True)
        async for event in agent.run("核验"):
            if isinstance(event, MessageUpdate) and event.delta == "派":
                agent.set_management(False)
                assert not agent.management
        assert not agent.error_message
        await agent.wait_for_idle()
        assert len(child.requests) == 1
        assert "bash" in {tool.name for tool in stream.requests[1].tools}
        assert any(
            isinstance(m, UserMessage) and "核验完毕" in str(m.content) for m in agent.messages
        )
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))
