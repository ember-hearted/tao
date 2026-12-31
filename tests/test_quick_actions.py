"""快捷动作的行为自检: 扩展注册, 会话级开关提示注入, 以及 Web 端执行."""

from __future__ import annotations

import asyncio
import http.client
import json
import textwrap
import threading
from pathlib import Path
from typing import cast

import pytest

from agent.extensions import QuickAction, load_extensions
from agent.general import GeneralAgent
from agent.session import SessionStore
from ai.message import JsonValue, Message, SystemMessage, ToolCall
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamFn
from app.profiles.default import build_profile
from app.web import WebApp, WebServer

QUICK_SOURCE = """
from __future__ import annotations

from agent.extensions import ExtensionAPI, QuickAction, RegisteredCommand


def ping(args: str) -> str:
    return f"pong {args}"


async def echo(ctx) -> str | None:
    return await ctx.run_command("ping", "hi")


def send(ctx) -> str:
    ctx.send_message("你好")
    return "已排队"


async def switch_model(ctx) -> str:
    await ctx.set_model("faux", "faux-2")
    return f"{ctx.provider}/{ctx.model}"


def boom(ctx) -> str:
    raise RuntimeError("坏了")


def activate(api: ExtensionAPI) -> None:
    api.register_command(RegisteredCommand(name="ping", handler=ping))
    api.register_quick_action(
        QuickAction(id="echo", label="回声", description="调用 ping", icon="*", handler=echo)
    )
    api.register_quick_action(QuickAction(id="send", label="发送", handler=send))
    api.register_quick_action(QuickAction(id="switch-model", label="换模型", handler=switch_model))
    api.register_quick_action(QuickAction(id="boom", label="坏", handler=boom))
    api.register_quick_action(
        QuickAction(
            id="terse",
            label="精简",
            description="短答",
            kind="switch",
            prompt="回答只给一句话.",
        )
    )
"""


def write_extension(root: Path, source: str = QUICK_SOURCE, name: str = "quick.py") -> Path:
    directory = root / "ext"
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    return directory


def system_text(messages: list[Message]) -> str:
    return "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))


def agent_with(root: Path, stream: FauxStream, extensions: Path) -> GeneralAgent:
    return GeneralAgent(
        profile=build_profile(),
        provider="faux",
        model="faux-1",
        stream=stream,
        cwd=str(root),
        session=SessionStore(root / "lead.jsonl", cwd=str(root)),
        extensions=(extensions,),
    )


def test_quick_action_validation_rejects_bad_shapes() -> None:
    with pytest.raises(ValueError):
        QuickAction(id="Bad Id", label="坏")
    with pytest.raises(ValueError):
        QuickAction(id="ok", label=" ")
    with pytest.raises(ValueError):
        QuickAction(id="ok", label="好", prompt="只给开关")
    with pytest.raises(ValueError, match="at_loop_end"):
        QuickAction(id="btn", label="按钮", at_loop_end=True)
    with pytest.raises(ValueError, match="at_loop_end"):
        QuickAction(id="empty", label="空白", kind="switch", prompt=" ", at_loop_end=True)
    with pytest.raises(ValueError, match="clear_prompt_on_disable"):
        QuickAction(id="ok", label="好", kind="switch", prompt="x", clear_prompt_on_disable=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="clear_prompt_on_disable"):
        QuickAction(id="btn", label="按钮", clear_prompt_on_disable=False)
    with pytest.raises(ValueError):
        QuickAction(id="ok", label="好", kind="other")  # type: ignore[arg-type]


def test_duplicate_quick_action_id_rejects_later_extension(tmp_path: Path) -> None:
    directory = tmp_path / "ext"
    directory.mkdir()
    (directory / "a.py").write_text(
        textwrap.dedent(
            """
            from agent.extensions import ExtensionAPI, QuickAction

            def activate(api: ExtensionAPI) -> None:
                api.register_quick_action(QuickAction(id="same", label="第一个"))
            """
        ).lstrip(),
        encoding="utf-8",
    )
    (directory / "b.py").write_text(
        textwrap.dedent(
            """
            from agent.extensions import ExtensionAPI, QuickAction, RegisteredCommand

            def ping(args: str) -> str:
                return args

            def activate(api: ExtensionAPI) -> None:
                api.register_command(RegisteredCommand(name="ping", handler=ping))
                api.register_quick_action(QuickAction(id="same", label="第二个"))
            """
        ).lstrip(),
        encoding="utf-8",
    )

    registry = load_extensions([directory])

    assert list(registry.quick_actions()) == ["same"]
    assert registry.quick_actions()["same"].label == "第一个"
    assert registry.commands() == {}
    assert len(registry.errors) == 1
    assert "快捷动作 id 重复: same" in registry.errors[0].error


def test_quick_switch_prompt_is_session_scoped_and_restored(tmp_path: Path) -> None:
    async def scenario() -> None:
        extensions = write_extension(tmp_path)
        stream = FauxStream([FauxStep(text="默认"), FauxStep(text="开启")])
        agent = agent_with(tmp_path, stream, extensions)
        assert not agent.quick_action_active("terse")
        async for _ in agent.run("默认"):
            pass
        assert "回答只给一句话." not in system_text(stream.requests[0].messages)

        agent.set_quick_action_active("terse", True)
        assert agent.quick_action_active("terse") is True
        async for _ in agent.run("开启"):
            pass
        assert "回答只给一句话." in system_text(stream.requests[1].messages)
        await agent.close()

        reopened = agent_with(tmp_path, FauxStream([FauxStep(text="仍开启")]), extensions)
        assert reopened.quick_action_active("terse") is True
        reopened.set_quick_action_active("terse", False)
        assert reopened.quick_action_active("terse") is False
        await reopened.close()

        fresh = agent_with(tmp_path, FauxStream([]), extensions)
        assert fresh.quick_action_active("terse") is False
        await fresh.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_switch_disable_clears_prompt_from_prompt_builder(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = write_extension(
            tmp_path,
            QUICK_SOURCE
            + """
    api.register_quick_action(QuickAction(
        id="sticky", label="留下", kind="switch", prompt="留下这段提示.",
        clear_prompt_on_disable=False,
    ))
""",
        )
        agent = agent_with(tmp_path, FauxStream([FauxStep(text="好")]), directory)
        agent.update_prompt({"addendum": "回答只给一句话."})
        agent.set_quick_action_active("terse", True)
        agent.set_quick_action_active("terse", False)
        assert "回答只给一句话." not in agent.prompt_text
        agent.update_prompt({"addendum": "留下这段提示."})
        agent.set_quick_action_active("sticky", True)
        agent.set_quick_action_active("sticky", False)
        assert "留下这段提示." in agent.prompt_text
        await agent.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_prompt_retention_only_after_activation_survives_reopen(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = write_extension(
            tmp_path,
            QUICK_SOURCE
            + """
    api.register_quick_action(QuickAction(
        id="sticky", label="留下", kind="switch", prompt="sticky-rule",
        clear_prompt_on_disable=False,
    ))
""",
        )
        stream = FauxStream([FauxStep(text="好") for _ in range(3)])
        agent = agent_with(tmp_path, stream, directory)
        async for _ in agent.run("初始"):
            pass
        assert "sticky-rule" not in system_text(stream.requests[-1].messages)
        for action in ("terse", "sticky"):
            agent.set_quick_action_active(action, True)
            agent.set_quick_action_active(action, False)
        await agent.close()
        agent = agent_with(tmp_path, stream, directory)
        assert not agent.quick_action_active("sticky")
        for enable in (False, True):
            agent.set_quick_action_active("sticky", enable)
            async for _ in agent.run("再问"):
                pass
            text = system_text(stream.requests[-1].messages)
            assert text.count("sticky-rule") == 1
            assert "回答只给一句话." not in text
        await agent.close()

    asyncio.run(scenario())


def test_disable_only_removes_standalone_prompt_blocks(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = write_extension(tmp_path)
        agent = agent_with(tmp_path, FauxStream([]), directory)
        rule = "回答只给一句话."
        other = f"反例: {rule} 不适用于此处。"
        agent.force_system_prompt(rule)
        agent.update_prompt({"addendum": f"保留\n\n{rule}", "other": other})
        agent.set_quick_action_active("terse", True)
        agent.set_quick_action_active("terse", False)
        assert agent.prompt_text == f"保留\n\n{other}"
        await agent.close()
        reopened = agent_with(tmp_path, FauxStream([]), directory)
        assert reopened.prompt_text == f"保留\n\n{other}"
        await reopened.close()

    asyncio.run(scenario())


def test_loop_end_answer_keeps_full_answer_without_brief(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = write_extension(
            tmp_path,
            QUICK_SOURCE
            + """
    api.register_quick_action(QuickAction(
        id="keep", label="keep", kind="switch", at_loop_end=True, prompt="format-keep"
    ))
""",
        )
        stream = FauxStream(
            [
                FauxStep(
                    tool_calls=(ToolCall(id="done", name="finish", arguments={}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text="回答"),
            ]
        )
        agent = agent_with(tmp_path, stream, directory)
        agent.set_quick_action_active("keep", True)
        async for _ in agent.run("原问题"):
            pass
        prompt = system_text(stream.requests[-1].messages)
        assert "format-keep" in prompt
        assert "Answer the user's request now" in prompt
        assert "Brief mode" not in prompt
        assert 'Quick mode "keep"' not in str(stream.requests[0].messages)
        assert "format-keep" not in str(stream.requests[0].messages)
        await agent.close()

    asyncio.run(scenario())


def test_multiple_final_switches_share_one_answer_in_registration_order(tmp_path: Path) -> None:
    async def scenario() -> None:
        directory = write_extension(
            tmp_path,
            QUICK_SOURCE
            + """
    for name in ("first", "second", "off"):
        api.register_quick_action(QuickAction(
            id=name, label=name, kind="switch", at_loop_end=True, prompt="format-" + name
        ))
""",
        )
        stream = FauxStream(
            [
                FauxStep(
                    tool_calls=(ToolCall(id="done", name="finish", arguments={}),),
                    stop_reason="toolUse",
                ),
                FauxStep(text="收尾"),
                FauxStep(text="下一轮"),
            ]
        )
        agent = agent_with(tmp_path, stream, directory)
        for name in ("second", "terse", "first"):
            agent.set_quick_action_active(name, True)
        agent.set_brief(True)
        async for _ in agent.run("原问题"):
            pass
        regular, answer = stream.requests
        assert "回答只给一句话." in system_text(regular.messages)
        assert "format-" not in str(regular.messages)
        prompt = system_text(answer.messages)
        assert (
            prompt.index("Brief mode")
            < prompt.index("format-first")
            < prompt.index("format-second")
        )
        assert "format-off" not in prompt and "回答只给一句话." in prompt
        assert [m for m in answer.messages if m.role == "user"] == [
            m for m in regular.messages if m.role == "user"
        ]
        assert answer.messages[-1].role == "toolResult"
        assert not answer.tools
        assert not agent.error_message
        assert "format-" not in str(agent.messages)
        events = SessionStore(tmp_path / "lead.jsonl", cwd=str(tmp_path)).events()
        snapshots = [
            e.payload["system_message"] for e in events if e.payload.get("phase") == "final_answer"
        ]
        assert snapshots == [
            m.to_dict()
            for m in answer.messages
            if isinstance(m, SystemMessage) and "format-first" in str(m.content)
        ]
        agent.set_brief(False)
        for name in ("first", "second"):
            agent.set_quick_action_active(name, False)
        async for _ in agent.run("继续"):
            pass
        assert len(stream.requests) == 3
        assert "format-" not in str(stream.requests[-1].messages)
        assert not agent.error_message
        await agent.close()

    asyncio.run(scenario())


class _Client:
    def __init__(self, root: Path, extensions: Path) -> None:
        self.root = root
        self.factory_calls: list[tuple[str, str]] = []
        stream = FauxStream([FauxStep(text="好")])

        def factory(provider: str, model: str) -> StreamFn:
            self.factory_calls.append((provider, model))
            return cast(StreamFn, FauxStream([FauxStep(text="换了")]))

        self.runtime = GeneralAgent(
            profile=build_profile(),
            provider="faux",
            model="faux-1",
            stream=stream,
            cwd=str(root),
            session=SessionStore(root / "web.jsonl", cwd=str(root)),
            extensions=(extensions,),
        )
        self.app = WebApp(
            self.runtime,
            provider="faux",
            model="faux-1",
            stream_factory=factory,
        )
        self.server = WebServer(self.app, port=0)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="test-quick-actions",
            daemon=True,
        )
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def post(self, path: str, payload: dict[str, JsonValue]) -> tuple[int, dict[str, JsonValue]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5.0)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode()
            connection.request(
                "POST",
                path,
                body=body,
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            raw = response.read()
            return response.status, cast(dict[str, JsonValue], json.loads(raw))
        finally:
            connection.close()


def test_web_quick_actions_run_buttons_switch_model_and_report_errors(
    tmp_path: Path,
) -> None:
    extensions = write_extension(tmp_path)
    client = _Client(tmp_path, extensions)
    try:
        status, settings = client.post("/api/settings", {})
        assert status == 200
        actions = cast(list[dict[str, JsonValue]], settings["quick_actions"])
        assert [item["id"] for item in actions] == ["echo", "send", "switch-model", "boom", "terse"]
        terse = next(item for item in actions if item["id"] == "terse")
        assert terse == {
            "id": "terse",
            "label": "精简",
            "description": "短答",
            "icon": None,
            "kind": "switch",
            "at_loop_end": False,
            "clear_prompt_on_disable": True,
            "active": False,
        }

        status, result = client.post("/api/quick-actions", {"id": "echo"})
        assert status == 200
        assert result["output"] == "pong hi"
        assert result["send"] == []

        status, result = client.post("/api/quick-actions", {"id": "send"})
        assert status == 200
        assert result["output"] == "已排队"
        assert result["send"] == [{"text": "你好", "display": "发送"}]

        status, result = client.post("/api/quick-actions", {"id": "switch-model"})
        assert status == 200
        assert result["output"] == "faux/faux-2"
        switched = cast(dict[str, JsonValue], result["settings"])
        assert switched["model"] == "faux-2"
        assert client.factory_calls == [("faux", "faux-2")]

        status, error = client.post("/api/quick-actions", {"id": "boom"})
        assert status == 400
        assert "快捷动作 boom 失败" in cast(str, error["error"])
        assert "坏了" in cast(str, error["error"])

        status, result = client.post("/api/quick-actions", {"id": "terse"})
        assert status == 200
        saved = cast(dict[str, JsonValue], result["settings"])
        active = next(
            item
            for item in cast(list[dict[str, JsonValue]], saved["quick_actions"])
            if item["id"] == "terse"
        )
        assert active["active"] is True
        assert client.runtime.quick_action_active("terse") is True

        status, result = client.post("/api/quick-actions", {"id": "terse", "enabled": False})
        assert status == 200
        assert client.runtime.quick_action_active("terse") is False

        assert client.post("/api/quick-actions", {"id": "terse", "enabled": "yes"})[0] == 400
        assert client.post("/api/quick-actions", {"id": "missing"})[0] == 404
        assert client.post("/api/quick-actions", {"id": "echo", "enabled": True})[0] == 400
        assert client.post("/api/quick-actions", {"id": "echo", "extra": 1})[0] == 400
        assert client.post("/api/quick-actions", {"id": ""})[0] == 400
    finally:
        client.close()
