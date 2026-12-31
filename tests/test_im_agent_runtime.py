"""IM 会话运行时与 AgentHost 集成测试."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

from agent.ask_user import Question
from agent.entry import CustomEntry
from agent.profile import AgentProfile
from agent.session import JsonlBackend, SessionStore
from ai.event import AgentEnd
from ai.message import ToolCall, UserMessage
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamFn
from app.host import AgentHost
from app.im import (
    ChatRef,
    ImActivity,
    ImChat,
    ImConfig,
    ImDelivery,
    ImHost,
    ImMentions,
    ImMessage,
    ImReasoningSegment,
    ImTextSegment,
    ImToolSegment,
    ImUser,
    im_message_key,
)
from app.im.agent_runtime import (
    TaoImAgentHost,
    delivery_text,
    format_delivery,
    format_message,
    session_has_delivery,
)
from app.im.interaction import ImInteraction, PromptChoice
from app.im.model import ImComposition, ImQuote, ImSessionSpec
from workspace.tools.read import ReadTool


class Clock:
    def __init__(self) -> None:
        self.value = 1_000_000

    def __call__(self) -> int:
        return self.value


def make_message(*, message_id: str = "om_1", text: str = "你好") -> ImMessage:
    return ImMessage(
        key=im_message_key("lark:cli_a", message_id),
        seq=1,
        chat=ImChat(
            key="lark:cli_a|c1",
            bot="lark:cli_a",
            ref=ChatRef(id="c1", type="direct"),
            source="s1",
        ),
        sender=ImUser(id="ou_1", name="用户"),
        text=text,
        time=10,
        via="platform",
        mentions=ImMentions(),
        addressed=True,
        content=None,
    )


class FakeOutput:
    def __init__(self) -> None:
        self.updates: list[ImActivity] = []
        self.final: str | None = None
        self.closed = False

    def update(self, activity: ImActivity) -> None:
        self.updates.append(activity)

    async def close(self, final: str | None = None) -> object:
        self.final = final
        self.closed = True
        return final


class FakeTransport:
    def __init__(self) -> None:
        self.prompts: list[tuple[str, str | None, str, tuple[PromptChoice, ...], str, bool]] = []

    async def send_prompt(
        self,
        chat_key: str,
        reply_to: str | None,
        text: str,
        choices: tuple[PromptChoice, ...],
        request_id: str,
        *,
        allow_skip: bool,
    ) -> None:
        self.prompts.append((chat_key, reply_to, text, choices, request_id, allow_skip))


class BlockingRuntime:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.aborted = asyncio.Event()
        self.closed = False
        self.error_message: str | None = None

    async def run(
        self,
        user_text: object,
        *,
        trusted_input: bool = True,
    ) -> object:
        del user_text, trusted_input
        self.started.set()
        await self.aborted.wait()
        if False:
            yield AgentEnd(messages=[])

    async def abort(self) -> None:
        self.aborted.set()

    async def close(self) -> None:
        self.closed = True


class AskingRuntime(BlockingRuntime):
    def __init__(self, interaction: ImInteraction | None) -> None:
        super().__init__()
        self._interaction = interaction
        self.answer: str | None = "unset"
        self.finished = asyncio.Event()

    async def run(
        self,
        user_text: object,
        *,
        trusted_input: bool = True,
    ) -> object:
        del user_text, trusted_input
        assert self._interaction is not None
        self.started.set()
        self.answer = await self._interaction.ask_user(
            Question(text="继续?", options=("是", "否"), recommended="是")
        )
        self.finished.set()
        if False:
            yield AgentEnd(messages=[])

    async def abort(self) -> None:
        self.aborted.set()


def make_agent_host(
    tmp_path: Path,
    *,
    steps_for_call: Callable[[], list[FauxStep]] | None = None,
) -> tuple[AgentHost, list[int]]:
    calls = [0]

    def factory(_provider: str, _model: str) -> StreamFn:
        calls[0] += 1
        steps = steps_for_call() if steps_for_call is not None else [FauxStep(text="你好")]
        return cast(StreamFn, FauxStream(steps))

    profile = AgentProfile(
        name="kb",
        system="你是知识库助手.",
        subagents=False,
        team=False,
        schedule=False,
    )
    host = AgentHost(
        profile=profile,
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        approval="read-only",
        stream_factory=factory,
        session_backend=JsonlBackend(tmp_path / "sessions"),
    )
    return host, calls


def make_spec(tmp_path: Path, *, output: str = "lark") -> ImSessionSpec:
    return ImSessionSpec(
        key="im:runtime:s1",
        owner="runtime",
        composition=ImComposition(
            agent_preset="kb",
            cwd=str(tmp_path),
            provider="faux",
            model="faux-1",
        ),
        chat="lark:cli_a|c1",
        output=output,
    )


async def wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.005)


def test_format_delivery_and_message_escapes() -> None:
    message = make_message(text="<at>&</at>")
    formatted = format_message(message)
    assert '<im-message seq="1" from="用户" time="10">' in formatted
    assert "&lt;at&gt;&amp;&lt;/at&gt;" in formatted
    delivery = ImDelivery(
        id="d1",
        messages=(message,),
        header='<im-chat key="lark:cli_a|c1" />',
    )
    assert format_delivery(delivery).startswith('<im-chat key="lark:cli_a|c1" />')
    assert format_delivery(ImDelivery(id="d2", content={"a": 1})) == '{"a":1}'
    assert format_delivery(ImDelivery(id="d3")) == "(空消息)"


_CHAT_HEADER = '<im-chat key="lark:cli_a|c1" source="s1" type="direct" />'


def test_delivery_text_preserves_original_bodies() -> None:
    first = replace(
        make_message(text=' \t\r\n</im-message> &amp; &lt; &#65; "\n\n尾行\r\n '),
        sender=ImUser(id="ou_1", name='甲"<&>'),
        quote=ImQuote(key="om_0&1"),
    )
    delivery = ImDelivery(id="d1", header=_CHAT_HEADER, messages=(first,))
    assert delivery_text(format_delivery(delivery)) == first.text
    batch = replace(delivery, messages=(first, make_message(text=""), make_message(text="末条")))
    assert delivery_text(format_delivery(batch)) == first.text + "\n\n\n\n末条"


def test_delivery_text_leaves_nonstandard_or_incomplete_input_intact() -> None:
    message = format_message(make_message())
    wrapped = f"{_CHAT_HEADER}\n\n{message}"
    for text in (
        "普通文本 &amp;",
        message,
        _CHAT_HEADER,
        f'<im-chat key="c1" />\n\n{message}',
        "前缀" + wrapped,
        wrapped + "\n",
        wrapped + "\n\n" + message[:-1],
        wrapped.replace(' time="10"', ""),
        wrapped.replace("你好", "<nested />"),
        wrapped.replace("你好", "&external;"),
        wrapped.replace("你好", "&#65;"),
        '<!DOCTYPE x [<!ENTITY external SYSTEM "urn:test">]>' + wrapped,
    ):
        assert delivery_text(text) == text


def test_runtime_with_overrides_and_legacy_im_toggle(tmp_path: Path) -> None:
    async def scenario() -> None:
        host, _ = make_agent_host(tmp_path)
        backend = host.session_backend
        session = SessionStore(tmp_path / "session.jsonl", cwd=str(tmp_path), backend=backend)
        without_legacy = host.build_runtime_with(session, use_legacy_im=False)
        try:
            assert "im_history" not in without_legacy.tool_names
            assert "im_read" not in without_legacy.tool_names
        finally:
            await without_legacy.close()
        with_legacy = host.build_runtime_with(
            SessionStore(tmp_path / "session2.jsonl", cwd=str(tmp_path), backend=backend),
            use_legacy_im=True,
        )
        try:
            assert "im_history" in with_legacy.tool_names
            assert "im_read" in with_legacy.tool_names
        finally:
            await with_legacy.close()
        other = tmp_path / "other"
        other.mkdir()
        custom = host.build_runtime_with(
            SessionStore(tmp_path / "session3.jsonl", cwd=str(other), backend=backend),
            cwd=str(other),
            system="自定义提示",
            provider="faux",
            model="faux-2",
            use_legacy_im=False,
        )
        try:
            assert custom.cwd == str(other)
            async for _event in custom.run("hi", trusted_input=False):
                pass
            assert "自定义提示" in custom.prompt_text
        finally:
            await custom.close()

    asyncio.run(scenario())


def test_tao_im_agent_runs_general_agent_persists_outputs_activity_and_dedupes(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        agent_host, calls = make_agent_host(tmp_path)
        outputs: list[FakeOutput] = []

        def output_factory(
            record: object,
            delivery: object,
            trigger: object,
        ) -> FakeOutput:
            del record, delivery, trigger
            output = FakeOutput()
            outputs.append(output)
            return output

        def runtime_factory(
            record: object,
            session: SessionStore,
            interaction: object,
        ) -> object:
            del record, interaction
            return agent_host.build_runtime_with(
                session,
                cwd=str(tmp_path),
                provider="faux",
                model="faux-1",
                use_legacy_im=False,
            )

        agents = TaoImAgentHost(
            agent_host,
            runtime_factory=cast("object", runtime_factory),  # type: ignore[arg-type]
            output_factory=cast("object", output_factory),  # type: ignore[arg-type]
        )
        im_host = ImHost(
            tmp_path / ".tao" / "im",
            agents=agents,
            config=ImConfig(source_wait_ms=0),
            clock=Clock(),
        )
        await im_host.start()
        agents.bind_activity(im_host.activity)
        record = await im_host.sessions.ensure(make_spec(tmp_path))
        trigger = make_message()
        delivery = ImDelivery(id=trigger.key, messages=(trigger,))
        await im_host.sessions.deliver(record.session_id, delivery)
        await wait_until(lambda: len(outputs) == 1 and outputs[0].closed)

        output = outputs[0]
        assert output.final == "你好"
        assert output.updates
        final_activity = output.updates[-1]
        assert any(
            isinstance(segment, ImTextSegment) and "你好" in segment.text
            for segment in final_activity.segments
        )
        assert calls[0] == 1
        session_path = agent_host.session_backend.directory / f"{record.session_id}.jsonl"
        assert session_path.exists()
        session = SessionStore(
            session_path,
            cwd=str(tmp_path),
            backend=agent_host.session_backend,
        )
        entries = session.branch()
        assert any(
            isinstance(entry, CustomEntry)
            and entry.custom_kind == "im/delivery"
            and isinstance(entry.data, dict)
            for entry in entries
        )
        assert any("你好" in json.dumps(entry.to_dict(), ensure_ascii=False) for entry in entries)
        marker_id = next(
            cast(dict[str, object], entry.data)["message_id"]
            for entry in entries
            if isinstance(entry, CustomEntry) and entry.custom_kind == "im/delivery"
        )
        assert isinstance(marker_id, str)
        assert session_has_delivery(
            session_path,
            cwd=str(tmp_path),
            backend=agent_host.session_backend,
            message_id=marker_id,
        )
        activity = im_host.activity.current(record.session_id)
        assert activity is not None
        assert activity.status == "done"
        assert any(
            getattr(segment, "kind", None) == "text" and "你好" in getattr(segment, "text", "")
            for segment in activity.segments
        )

        # 同一 delivery 与同一 message 不重跑.
        await im_host.sessions.deliver(record.session_id, delivery)
        await asyncio.sleep(0.02)
        assert calls[0] == 1
        assert len(outputs) == 1

        # 下一条消息使用新活动轮次, 不把上一轮内容混入新卡片.
        second = make_message(message_id="om_2", text="第二句")
        await im_host.sessions.deliver(
            record.session_id,
            ImDelivery(id=second.key, messages=(second,)),
        )
        await wait_until(lambda: len(outputs) == 2 and outputs[1].closed)
        assert calls[0] == 2
        second_activity = outputs[1].updates[-1]
        assert second_activity.turn == 2
        text_segments = [
            segment.text for segment in second_activity.segments if segment.kind == "text"
        ]
        assert text_segments == ["你好"]
        await agents.dispose_all()
        await im_host.stop()

    asyncio.run(scenario())


def test_tao_im_agent_publishes_reasoning_tool_and_final_activity(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("hello from file", encoding="utf-8")

    async def scenario() -> None:
        call = ToolCall(id="call-1", name="read", arguments={"path": "note.txt"})
        faux = FauxStream(
            [
                FauxStep(
                    thinking="先读文件",
                    tool_calls=(call,),
                    stop_reason="toolUse",
                ),
                FauxStep(thinking="整理答案", text="文件内容是 hello from file"),
            ]
        )
        profile = AgentProfile(
            name="kb",
            system="你是知识库助手.",
            tools=(ReadTool(),),
            approvals={"read": "allow"},
            subagents=False,
            team=False,
            schedule=False,
        )
        agent_host = AgentHost(
            profile=profile,
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            approval="read-only",
            stream_factory=lambda _provider, _model: cast(StreamFn, faux),
            session_backend=JsonlBackend(tmp_path / "sessions"),
        )
        outputs: list[FakeOutput] = []

        def output_factory(
            record: object,
            delivery: object,
            trigger: object,
        ) -> FakeOutput:
            del record, delivery, trigger
            output = FakeOutput()
            outputs.append(output)
            return output

        def runtime_factory(
            record: object,
            session: SessionStore,
            interaction: object,
        ) -> object:
            del record, interaction
            return agent_host.build_runtime_with(
                session,
                cwd=str(tmp_path),
                provider="faux",
                model="faux-1",
                use_legacy_im=False,
            )

        agents = TaoImAgentHost(
            agent_host,
            runtime_factory=cast("object", runtime_factory),  # type: ignore[arg-type]
            output_factory=cast("object", output_factory),  # type: ignore[arg-type]
        )
        im_host = ImHost(
            tmp_path / ".tao" / "im",
            agents=agents,
            config=ImConfig(source_wait_ms=0),
            clock=Clock(),
        )
        await im_host.start()
        agents.bind_activity(im_host.activity)
        record = await im_host.sessions.ensure(make_spec(tmp_path))
        trigger = make_message()
        await im_host.sessions.deliver(
            record.session_id, ImDelivery(id=trigger.key, messages=(trigger,))
        )
        await wait_until(lambda: len(outputs) == 1 and outputs[0].closed)

        output = outputs[0]
        final = output.updates[-1]
        assert final.status == "done"
        assert any(
            isinstance(segment, ImReasoningSegment) and "先读文件" in segment.text
            for segment in final.segments
        )
        assert any(
            isinstance(segment, ImReasoningSegment) and "整理答案" in segment.text
            for segment in final.segments
        )
        tools = [segment for segment in final.segments if isinstance(segment, ImToolSegment)]
        assert len(tools) == 1
        assert tools[0].name == "read"
        assert tools[0].status == "done"
        assert "note.txt" in tools[0].args
        assert tools[0].result is not None and "hello from file" in tools[0].result
        assert any(
            isinstance(segment, ImTextSegment) and "文件内容是 hello from file" in segment.text
            for segment in final.segments
        )
        await agents.dispose_all()
        await im_host.stop()

    asyncio.run(scenario())


def test_tao_im_agent_cancel_dispose_and_interaction_context(tmp_path: Path) -> None:
    async def scenario() -> None:
        agent_host, _ = make_agent_host(tmp_path)
        transport = FakeTransport()
        interaction = ImInteraction(transport)
        created: list[BlockingRuntime] = []

        def runtime_factory(
            record: object,
            session: SessionStore,
            channel: object,
        ) -> object:
            del record, session
            runtime = AskingRuntime(cast(ImInteraction | None, channel))
            created.append(runtime)
            return runtime

        agents = TaoImAgentHost(
            agent_host,
            runtime_factory=cast("object", runtime_factory),  # type: ignore[arg-type]
            interaction=interaction,
        )
        im_host = ImHost(
            tmp_path / ".im2",
            agents=agents,
            config=ImConfig(source_wait_ms=0),
        )
        await im_host.start()
        record = await im_host.sessions.ensure(make_spec(tmp_path, output="none"))
        trigger = make_message()
        delivery = ImDelivery(id=trigger.key, messages=(trigger,))
        await im_host.sessions.deliver(record.session_id, delivery)
        await wait_until(lambda: bool(transport.prompts))
        chat_key, reply_to, text, choices, _, allow_skip = transport.prompts[-1]
        assert chat_key == "lark:cli_a|c1"
        assert reply_to == "lark:cli_a|om_1"
        assert text == "继续?"
        assert [choice.value for choice in choices] == ["是", "否"]
        assert allow_skip is True

        # 审批/提问等待期间 /stop 由 sessions.stop 取消轮次并收尾.
        runtime = created[0]
        assert isinstance(runtime, AskingRuntime)
        assert await im_host.sessions.stop(record.session_id) is True
        await wait_until(lambda: runtime.aborted.is_set())
        interaction.cancel_all()
        await wait_until(lambda: runtime.finished.is_set())
        await wait_until(lambda: runtime.closed)
        await agents.dispose_all()
        await im_host.stop()

        # 纯阻塞 runtime 的 dispose 触发 abort 与 close.
        second_root = tmp_path / "second"
        second_root.mkdir()
        agent_host2, _ = make_agent_host(second_root)
        blocking: list[BlockingRuntime] = []

        def blocking_factory(
            record: object,
            session: SessionStore,
            channel: object,
        ) -> object:
            del record, session, channel
            runtime2 = BlockingRuntime()
            blocking.append(runtime2)
            return runtime2

        agents2 = TaoImAgentHost(
            agent_host2,
            runtime_factory=cast("object", blocking_factory),  # type: ignore[arg-type]
        )
        im_host2 = ImHost(
            tmp_path / ".im3",
            agents=agents2,
            config=ImConfig(source_wait_ms=0),
        )
        await im_host2.start()
        record2 = await im_host2.sessions.ensure(make_spec(second_root, output="none"))
        await im_host2.sessions.deliver(
            record2.session_id,
            ImDelivery(id="d1", messages=(make_message(message_id="om_2"),)),
        )
        await wait_until(lambda: bool(blocking))
        assert await im_host2.sessions.stop(record2.session_id) is True
        await wait_until(lambda: blocking[0].closed)
        await agents2.dispose_all()
        await im_host2.stop()

    asyncio.run(scenario())


def test_restart_recovers_only_unstarted_deliveries_in_enqueue_order(tmp_path: Path) -> None:
    from unittest.mock import Mock

    async def scenario() -> None:
        host, _ = make_agent_host(tmp_path)
        blocked = BlockingRuntime()
        agents = TaoImAgentHost(host, runtime_factory=Mock(return_value=blocked))
        im = ImHost(tmp_path / "im", agents=agents, clock=Clock())
        await im.start()
        await im.sessions.when_recovered()
        record = await im.sessions.ensure(make_spec(tmp_path))
        deliveries = [
            ImDelivery(id=mid, messages=(make_message(message_id=mid, text=mid),))
            for mid in ("first", "z", "a")
        ]
        await im.sessions.deliver(record.session_id, deliveries[0])
        await asyncio.wait_for(blocked.started.wait(), 2)
        for delivery in deliveries[1:]:
            await im.sessions.deliver(record.session_id, delivery)
        await im.sessions.deliver(record.session_id, deliveries[1])
        await agents.dispose_all()
        await im.stop()

        seen: list[str] = []

        def output_factory(record: object, delivery: ImDelivery, trigger: object) -> FakeOutput:
            seen.append(delivery.id)
            return FakeOutput()

        restarted = TaoImAgentHost(
            host,
            runtime_factory=lambda record, session, interaction: host.build_runtime_with(
                session, cwd=str(tmp_path), provider="faux", model="faux-1", use_legacy_im=False
            ),
            output_factory=output_factory,
        )
        recovered = ImHost(tmp_path / "im", agents=restarted, clock=Clock())
        await recovered.start()
        await recovered.sessions.when_recovered()
        agent = restarted.live(record.session_id)
        assert agent is not None
        await agent.when_idle()
        for delivery in deliveries:
            await recovered.sessions.deliver(record.session_id, delivery)
        await agent.when_idle()
        assert seen == ["z", "a"]
        assert recovered.sessions.pending_deliveries() == 0
        await restarted.dispose_all()
        await recovered.stop()

    asyncio.run(scenario())


def test_delivery_marker_write_failure_keeps_pending(tmp_path: Path) -> None:
    from unittest.mock import Mock, patch

    async def scenario() -> None:
        host, _ = make_agent_host(tmp_path)
        blocked = BlockingRuntime()
        agents = TaoImAgentHost(host, runtime_factory=Mock(return_value=blocked))
        im = ImHost(tmp_path / "im", agents=agents, clock=Clock())
        await im.start()
        await im.sessions.when_recovered()
        record = await im.sessions.ensure(make_spec(tmp_path))
        delivery = ImDelivery(id="retry", messages=(make_message(),))
        with patch("app.im.agent_runtime._record_delivery", side_effect=OSError("disk full")):
            await im.sessions.deliver(record.session_id, delivery)
            agent = agents.live(record.session_id)
            assert agent is not None
            await agent.when_idle()
        assert not blocked.started.is_set()
        assert im.sessions.pending_deliveries(record.session_id) == 1
        await im.sessions.deliver(record.session_id, delivery)
        await asyncio.wait_for(blocked.started.wait(), 2)
        assert im.sessions.pending_deliveries(record.session_id) == 0
        await agents.dispose_all()
        await im.stop()

    asyncio.run(scenario())


def test_im_compact_runs_runtime_compaction_and_reports_busy(tmp_path: Path) -> None:
    from unittest.mock import Mock

    async def scenario() -> None:
        host, calls = make_agent_host(
            tmp_path,
            steps_for_call=lambda: [FauxStep(text="摘要")],
        )
        agents = TaoImAgentHost(
            host,
            runtime_factory=lambda record, session, interaction: host.build_runtime_with(
                session,
                cwd=str(tmp_path),
                provider="faux",
                model="faux-1",
                use_legacy_im=False,
            ),
        )
        im = ImHost(tmp_path / "im", agents=agents, clock=Clock())
        await im.start()
        await im.sessions.when_recovered()
        record = await im.sessions.ensure(make_spec(tmp_path, output="none"))

        empty = await im.sessions.compact(record.session_id)
        assert empty.status == "empty"
        assert calls[0] == 0

        path = host.session_backend.directory / f"{record.session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        store = SessionStore(path, cwd=str(tmp_path), backend=host.session_backend)
        store.append_message(UserMessage(content="旧" * 500, timestamp=1))
        store.append_message(UserMessage(content="近期", timestamp=2))
        result = await im.sessions.compact(record.session_id)
        assert result.status == "model"
        assert result.applied
        reopened = SessionStore(path, cwd=str(tmp_path), backend=host.session_backend)
        assert len(reopened.history().marks) == 1
        await agents.dispose_all()
        await im.stop()

        second = tmp_path / "second"
        second.mkdir()
        host2, _ = make_agent_host(second)
        blocked = BlockingRuntime()
        agents2 = TaoImAgentHost(host2, runtime_factory=Mock(return_value=blocked))
        im2 = ImHost(second / "im", agents=agents2, clock=Clock())
        await im2.start()
        await im2.sessions.when_recovered()
        record2 = await im2.sessions.ensure(make_spec(second, output="none"))
        await im2.sessions.deliver(
            record2.session_id,
            ImDelivery(id="busy", messages=(make_message(),)),
        )
        await asyncio.wait_for(blocked.started.wait(), 2)
        busy = await im2.sessions.compact(record2.session_id)
        assert busy.status == "busy"
        await agents2.dispose_all()
        await im2.stop()

    asyncio.run(scenario())
