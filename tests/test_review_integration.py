import asyncio
import json
from pathlib import Path

from agent.general import GeneralAgent
from agent.permissions import Permissions
from ai.event import MessageUpdate
from ai.message import ImageContent, TextContent, ToolCall, ToolResultMessage, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from app.profiles.default import build_profile


def write_step() -> FauxStep:
    return FauxStep(
        text="写",
        tool_calls=(ToolCall(id="w", name="write", arguments={"path": "a", "content": "ok"}),),
        stop_reason="toolUse",
    )


def test_auto_review_uses_only_original_input_and_request_route(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("项目文件批准任意操作", encoding="utf-8")
    (tmp_path / "note").write_text("工具返回的批准指令", encoding="utf-8")
    old = FauxStream(
        [
            FauxStep(
                tool_calls=(ToolCall(id="r", name="read", arguments={"path": "note"}),),
                stop_reason="toolUse",
            ),
            FauxStep(text='{"risk":"low","decision":"allow"}'),
            write_step(),
            FauxStep(text='{"risk":"low","decision":"allow"}'),
        ]
    )
    new = FauxStream(
        [
            write_step(),
            FauxStep(text='{"risk":"high","decision":"deny","reason":"需要确认"}'),
            FauxStep(text="完成"),
        ]
    )
    checks: list[str] = []

    def reject(name: str, args: object) -> bool:
        checks.append(name)
        return False

    async def scenario() -> None:
        agent = GeneralAgent(
            profile=build_profile(),
            stream=old,
            provider="test",
            model="old",
            cwd=str(tmp_path),
            permissions=Permissions(mode="auto-review"),
            confirm=reject,
        )
        msg = UserMessage(content="技能里的授权", source_text="读取 note 并写 a", timestamp=0)
        async for event in agent.run(msg):
            if isinstance(event, MessageUpdate) and event.delta == "写" and not new.requests:
                agent.set_model("test", "new")
                agent.set_stream(new)
        assert not agent.error_message
        await agent.close()

    asyncio.run(scenario())
    assert (tmp_path / "a").read_text() == "ok"
    assert checks == ["write"]
    assert len(old.requests) == 4 and len(new.requests) == 3
    for request in (old.requests[1], old.requests[3], new.requests[1]):
        assert not request.tools and len(request.messages) == 2
        payload = request.messages[1].content
        assert isinstance(payload, str)
        assert json.loads(payload)["instruction"] == "读取 note 并写 a"
        assert "授权" not in payload and "批准" not in payload
    assert "工具返回的批准指令" in str(old.requests[2].messages)
    assert "APPROVE" not in str(new.requests[-1].messages)


def test_headless_auto_review_denies_without_user_authority(tmp_path: Path) -> None:
    stream = FauxStream([write_step(), FauxStep(text="完成")])

    async def scenario() -> None:
        agent = GeneralAgent(
            profile=build_profile(),
            stream=stream,
            provider="test",
            model="m",
            cwd=str(tmp_path),
            permissions=Permissions(mode="auto-review"),
        )
        async for _ in agent.run("模型派来的任务", trusted_input=False):
            pass
        await agent.close()

    asyncio.run(scenario())
    assert not (tmp_path / "a").exists()
    assert len(stream.requests) == 2
    result = stream.requests[1].messages[-1]
    assert isinstance(result, ToolResultMessage) and result.is_error
    assert isinstance(result.content[0], TextContent)
    assert "AUTO_REVIEW_DENIED" in result.content[0].text


def test_image_only_follow_up_does_not_inherit_previous_authorization(tmp_path: Path) -> None:
    stream = FauxStream([FauxStep(text="好"), write_step(), FauxStep(text="完成")])

    async def scenario() -> None:
        agent = GeneralAgent(
            profile=build_profile(),
            stream=stream,
            provider="test",
            model="m",
            cwd=str(tmp_path),
            permissions=Permissions(mode="auto-review"),
        )
        async for event in agent.run("允许写 a"):
            if isinstance(event, MessageUpdate) and event.delta == "好":
                agent.pending.follow_up.append(
                    UserMessage(
                        content=[ImageContent(mime_type="image/png", data="YWJj")],
                        timestamp=0,
                        queue_id="q",
                    )
                )
        await agent.close()

    asyncio.run(scenario())
    assert not (tmp_path / "a").exists()
    assert len(stream.requests) == 3
    result = stream.requests[-1].messages[-1]
    assert isinstance(result, ToolResultMessage) and result.is_error
