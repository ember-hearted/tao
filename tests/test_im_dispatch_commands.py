"""IM dispatcher 与聊天命令测试."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from agent.compaction import CompactionResult
from app.im import (
    ChatRef,
    ImActivityTracker,
    ImChat,
    ImCommand,
    ImComposition,
    ImConfig,
    ImDelivery,
    ImHandled,
    ImHost,
    ImIgnored,
    ImInboundEvent,
    ImMessage,
    ImMessageEvent,
    ImOutcome,
    ImSessionHost,
    ImSessionRecord,
    ImSessionSpec,
    ImSourceConfig,
    ImSourceDispatch,
    ImUser,
    im_message_key,
    parse_command,
)
from app.im.commands import ImCommands
from app.im.dispatcher import ImDispatcher, dispatcher_session_key
from app.im.model import ImMentions


class Clock:
    def __init__(self) -> None:
        self.value = 1_000_000

    def __call__(self) -> int:
        return self.value


class FakeAgent:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.running = False
        self.cancelled = 0
        self.accepted: list[tuple[str, ImDelivery]] = []
        self.compact_calls = 0
        self.compact_result = CompactionResult("empty")
        self.compact_error: Exception | None = None

    def cancel(self) -> None:
        self.running = False
        self.cancelled += 1

    async def accept(self, message_id: str, delivery: ImDelivery) -> None:
        self.accepted.append((message_id, delivery))

    async def when_idle(self) -> None:
        await asyncio.sleep(0)

    async def compact(self) -> CompactionResult:
        self.compact_calls += 1
        if self.compact_error is not None:
            raise self.compact_error
        return self.compact_result


class FakeAgents:
    def __init__(self) -> None:
        self.live_agents: dict[str, FakeAgent] = {}
        self.opened: list[str] = []
        self.disposed: list[str] = []

    def live(self, session_id: str) -> FakeAgent | None:
        return self.live_agents.get(session_id)

    async def open(self, record: ImSessionRecord) -> FakeAgent:
        session_id = record.session_id
        self.opened.append(session_id)
        agent = self.live_agents.get(session_id)
        if agent is None:
            agent = FakeAgent(session_id)
            self.live_agents[session_id] = agent
        return agent

    async def dispose(self, session_id: str) -> None:
        self.disposed.append(session_id)
        self.live_agents.pop(session_id, None)

    async def exists(self, session_id: str) -> bool:
        del session_id
        return False

    async def has_message(self, session_id: str, message_id: str) -> bool:
        del session_id, message_id
        return False


def make_dispatch(**overrides: object) -> ImSourceDispatch:
    values: dict[str, object] = {
        "agent_preset": "default",
        "provider": "p",
        "model": "m",
        "cwd": "/tmp/work",
        "output": "lark",
        "delivery": "steer",
        "prompt": "指引",
    }
    values.update(overrides)
    return ImSourceDispatch(**values)  # type: ignore[arg-type]


def make_source(
    source_id: str = "s1",
    *,
    dispatch: ImSourceDispatch | object | None = "default",
) -> ImSourceConfig:
    if dispatch == "default":
        resolved: ImSourceDispatch | None = make_dispatch()
    else:
        resolved = dispatch  # type: ignore[assignment]
    return ImSourceConfig(
        id=source_id,
        bot="lark:cli_a",
        users=("ou_1",),
        writable=True,
        dispatch=resolved,
    )


def inbound(
    *,
    message_id: str = "m1",
    event_id: str = "e1",
    chat_id: str = "c1",
    chat_type: str = "direct",
    sender: str = "ou_1",
    text: str = "你好",
    mentions_self: bool = False,
) -> ImInboundEvent:
    return ImInboundEvent(
        bot="lark:cli_a",
        self_id="ou_bot",
        event_id=event_id,
        message_id=message_id,
        chat=ChatRef(id=chat_id, type=chat_type),  # type: ignore[arg-type]
        sender=ImUser(id=sender),
        text=text,
        time=10,
        mentions=ImMentions(self_=mentions_self),
    )


def test_dispatcher_keys_separate_sources_threads_and_legacy_history() -> None:
    key = dispatcher_session_key("s1", "lark:cli_a|g1#thread1")
    assert key != dispatcher_session_key("s1", "lark:cli_a|g1#thread2")
    assert key != dispatcher_session_key("s2", "lark:cli_a|g1#thread1")
    assert key != "im:dispatcher:s1"
    assert dispatcher_session_key("a:b", "c|d") != dispatcher_session_key("a", "b:c|d")


def test_dispatcher_isolates_chats_and_reuses_same_chat(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        agents = FakeAgents()
        clock = Clock()
        host = ImHost(
            tmp_path / "im",
            agents=agents,  # type: ignore[arg-type]
            config=ImConfig(source_wait_ms=0),
            clock=clock,
        )
        await host.start()
        host.sources.provide(make_source())
        dispatcher = ImDispatcher(host.sessions)
        host.intake.on_message(dispatcher.handle)
        await host.intake.receive(inbound())
        await host.intake.idle()

        record = host.sessions.get(dispatcher_session_key("s1", "lark:cli_a|c1"))
        assert record is not None
        assert record.owner == "dispatcher"
        assert record.chat == "lark:cli_a|c1"
        assert record.output == "lark"
        assert record.meta == {"prompt": "指引", "source": "s1"}
        agent = agents.live_agents[record.session_id]
        assert len(agent.accepted) == 1
        message_id, delivery = agent.accepted[0]
        assert message_id.startswith("im-")
        assert delivery.id == "lark:cli_a|m1"
        assert delivery.mode == "steer"
        assert delivery.header == '<im-chat key="lark:cli_a|c1" source="s1" type="direct" />'
        stored = host.store.latest("lark:cli_a|c1")
        assert stored is not None
        state = host.store.state(stored.key)
        assert state is not None
        assert state.outcome == ImHandled(by="dispatcher", sessions=(record.session_id,))
        assert host.sessions.trigger(record.session_id) == stored

        await host.intake.receive(inbound(message_id="m2", event_id="e2", chat_id="c2"))
        await host.intake.idle()
        record2 = host.sessions.get(dispatcher_session_key("s1", "lark:cli_a|c2"))
        assert record2 is not None and record2.chat == "lark:cli_a|c2"
        assert record.session_id != record2.session_id
        assert len(agent.accepted) == 1
        assert len(agents.live_agents[record2.session_id].accepted) == 1
        await host.intake.receive(inbound(message_id="m3", event_id="e3", chat_id="c1"))
        await host.intake.idle()
        assert [d.id for _, d in agent.accepted] == ["lark:cli_a|m1", "lark:cli_a|m3"]

        await host.stop()

    asyncio.run(scenario())


def test_dispatcher_ignores_addressed_group_and_no_dispatch(tmp_path: Path) -> None:
    async def scenario() -> None:
        agents = FakeAgents()
        host = ImHost(
            tmp_path / "im",
            agents=agents,  # type: ignore[arg-type]
            config=ImConfig(source_wait_ms=0),
        )
        await host.start()
        host.sources.provide(make_source("group"))
        dispatcher = ImDispatcher(host.sessions)
        host.intake.on_message(dispatcher.handle)
        await host.intake.receive(
            inbound(
                message_id="m1",
                event_id="e1",
                chat_id="g1",
                chat_type="group",
                text="没提到",
                mentions_self=False,
            )
        )
        await host.intake.idle()
        stored = host.store.latest("lark:cli_a|g1")
        assert stored is not None
        state = host.store.state(stored.key)
        assert state is not None and isinstance(state.outcome, ImIgnored)
        assert host.sessions.list() == []

        await host.intake.receive(
            inbound(
                message_id="m2",
                event_id="e2",
                chat_id="g1",
                chat_type="group",
                text="@bot 提到",
                mentions_self=True,
            )
        )
        await host.intake.idle()
        record = host.sessions.get(dispatcher_session_key("group", "lark:cli_a|g1"))
        assert record is not None and record.chat == "lark:cli_a|g1"
        await host.stop()

        agents2 = FakeAgents()
        host2 = ImHost(
            tmp_path / "im2",
            agents=agents2,  # type: ignore[arg-type]
            config=ImConfig(source_wait_ms=0),
        )
        await host2.start()
        host2.sources.provide(make_source("plain", dispatch=None))
        host2.intake.on_message(ImDispatcher(host2.sessions).handle)
        await host2.intake.receive(inbound(message_id="m3", event_id="e3", chat_id="c3"))
        await host2.intake.idle()
        assert host2.sessions.list() == []
        assert agents2.opened == []
        await host2.stop()

    asyncio.run(scenario())


def test_dispatcher_resets_on_composition_change(tmp_path: Path) -> None:
    async def scenario() -> None:
        agents = FakeAgents()
        host = ImHost(
            tmp_path / "im",
            agents=agents,  # type: ignore[arg-type]
            config=ImConfig(source_wait_ms=0),
        )
        await host.start()
        withdraw = host.sources.provide(make_source())
        dispatcher = ImDispatcher(host.sessions)
        host.intake.on_message(dispatcher.handle)
        await host.intake.receive(inbound())
        await host.intake.idle()
        old = host.sessions.get(dispatcher_session_key("s1", "lark:cli_a|c1"))
        assert old is not None
        assert old.generation == 0
        old_agent = agents.live_agents[old.session_id]

        withdraw()
        host.sources.provide(make_source(dispatch=make_dispatch(model="m2", output="post")))
        await host.intake.receive(inbound(message_id="m2", event_id="e2"))
        await host.intake.idle()
        new = host.sessions.get(dispatcher_session_key("s1", "lark:cli_a|c1"))
        assert new is not None
        assert new.generation == 1
        assert new.session_id != old.session_id
        assert new.composition.model == "m2"
        assert new.output == "post"
        assert old.session_id in agents.disposed
        assert old.session_id not in agents.live_agents
        assert len(old_agent.accepted) == 1
        new_agent = agents.live_agents[new.session_id]
        assert len(new_agent.accepted) == 1
        await host.stop()

    asyncio.run(scenario())


def make_message(
    *,
    text: str = "/status",
    chat_id: str = "c1",
    chat_type: str = "direct",
    source_id: str = "s1",
    addressed: bool = True,
    command_name: str | None = None,
) -> ImMessageEvent:
    command = (
        ImCommand(name=command_name, raw_input="")
        if command_name is not None
        else parse_command(text)
    )
    chat = ImChat(
        key=f"lark:cli_a|{chat_id}",
        bot="lark:cli_a",
        ref=ChatRef(id=chat_id, type=chat_type),  # type: ignore[arg-type]
        source=source_id,
    )
    source = make_source(source_id)
    message = ImMessage(
        key=im_message_key("lark:cli_a", "om_1"),
        seq=1,
        chat=chat,
        sender=ImUser(id="ou_1"),
        text=text,
        time=10,
        via="platform",
        mentions=ImMentions(self_=addressed and chat_type == "group"),
        addressed=addressed,
        command=command,
        content=None,
    )
    return ImMessageEvent(message=message, source=source)


def test_commands_stop_new_status_and_passthrough(tmp_path: Path) -> None:
    async def scenario() -> None:
        agents = FakeAgents()
        config = ImConfig(source_wait_ms=0)
        sessions = ImSessionHost(
            tmp_path / "im",
            agents=agents,  # type: ignore[arg-type]
            config=config,
        )
        await sessions.start()
        record = await sessions.ensure(
            ImSessionSpec(
                key=dispatcher_session_key("s1", "lark:cli_a|c1"),
                owner="dispatcher",
                composition=ImComposition(
                    agent_preset="default",
                    cwd="/tmp/work",
                    provider="p",
                    model="m",
                ),
                chat="lark:cli_a|c1",
                output="lark",
            )
        )
        agent = await sessions.agent(record.session_id)
        assert isinstance(agent, FakeAgent)
        agent.running = True
        tracker = ImActivityTracker(sessions)
        tracker.turn_started(record.session_id, 1)
        replies: list[str] = []
        canceled: list[str] = []

        async def reply(event: ImMessageEvent, text: str) -> None:
            del event
            replies.append(text)

        commands = ImCommands(
            sessions,
            reply,
            activity=tracker,
            cancel_interaction=canceled.append,
        )

        async def proceed() -> ImOutcome:
            return ImIgnored(reason="passed")

        for name in ("status", "stop", "new", "compact"):
            await commands.handle(make_message(command_name=name, chat_id="c2"), proceed)
            assert replies[-1] == "当前聊天还没有会话。"
        assert agent.cancelled == 0
        assert agents.disposed == []
        canceled.clear()

        stop_event = make_message(command_name="stop")
        outcome = await commands.handle(stop_event, proceed)
        assert outcome == ImHandled(by="commands")
        assert replies[-1] == "已停止当前轮次。"
        assert agent.cancelled == 1
        assert canceled == ["lark:cli_a|c1"]
        assert (await commands.handle(stop_event, proceed)) == ImHandled(by="commands")
        assert replies[-1] == "当前没有运行中的轮次。"

        with patch.object(sessions, "pending_deliveries", return_value=2) as pending:
            status = await commands.handle(make_message(command_name="status"), proceed)
            pending.assert_called_once_with(record.session_id)
        assert status == ImHandled(by="commands")
        assert "待投递: 2" in replies[-1]
        assert "会话:" in replies[-1]
        assert record.session_id in replies[-1]
        assert "状态: 运行中" in replies[-1]
        tracker.settle(record.session_id, 1, "completed")
        await commands.handle(make_message(command_name="status"), proceed)
        assert "状态: 空闲" in replies[-1]

        agent.compact_result = CompactionResult("model", count=2, before=100, after=40)
        compact = await commands.handle(make_message(command_name="compact"), proceed)
        assert compact == ImHandled(by="commands")
        assert replies[-1] == "已生成模型摘要, 折叠 2 条历史, 估算 100 → 40 tokens"
        assert agent.compact_calls == 1
        agent.compact_result = CompactionResult("busy")
        await commands.handle(make_message(command_name="compact"), proceed)
        assert replies[-1] == "会话正在运行, 请稍后再压缩"
        agent.compact_error = RuntimeError("摘要失败")
        await commands.handle(make_message(command_name="compact"), proceed)
        assert replies[-1] == "压缩失败: 摘要失败"
        assert agent.compact_calls == 3

        new_message = make_message(command_name="new")
        await commands.handle(new_message, proceed)
        assert replies[-1] == "已开始新会话。"
        updated = sessions.get(dispatcher_session_key("s1", "lark:cli_a|c1"))
        assert updated is not None and updated.generation == 1
        assert record.session_id in agents.disposed
        assert canceled[-1] == "lark:cli_a|c1"

        # 未知命令与普通消息继续往下传.
        unknown = await commands.handle(make_message(text="/help"), proceed)
        assert unknown == ImIgnored(reason="passed")
        plain = await commands.handle(make_message(text="你好"), proceed)
        assert plain == ImIgnored(reason="passed")
        silent = await commands.handle(
            make_message(
                text="/status",
                chat_id="g1",
                chat_type="group",
                addressed=False,
                command_name="status",
            ),
            proceed,
        )
        assert silent == ImIgnored(reason="passed")

        # 没有会话时给出提示.
        missing = make_source("s2")
        missing_event = ImMessageEvent(
            message=make_message(command_name="stop", source_id="s2").message,
            source=missing,
        )
        await commands.handle(missing_event, proceed)
        assert replies[-1] == "当前聊天还没有会话。"
        await sessions.dispose()

    asyncio.run(scenario())


def test_recovery_rechecks_chat_scope_and_source_permissions(tmp_path: Path) -> None:
    from dataclasses import replace

    async def scenario() -> None:
        agents = FakeAgents()
        host = ImHost(tmp_path, agents=agents, clock=Clock())
        source = make_source()
        host.sources.provide(source)
        await host.start()
        await host.sessions.when_recovered()
        dispatcher = ImDispatcher(host.sessions)
        host.intake.on_message(dispatcher.handle)
        await host.intake.receive(inbound())
        await host.intake.idle()
        chat = "lark:cli_a|c1"
        record = host.sessions.get(dispatcher_session_key("s1", chat))
        assert record
        message = host.store.latest(chat)
        assert message
        legacy = await host.sessions.ensure(
            ImSessionSpec(
                key="im:dispatcher:s1",
                owner=record.owner,
                chat=chat,
                composition=record.composition,
                output=record.output,
                meta=record.meta,
            )
        )
        with patch.object(host.sessions, "admit"):
            for session in (legacy, record):
                await host.sessions.deliver(
                    session.session_id, ImDelivery(id="delayed", messages=(message,))
                )
        await host.stop()

        restored = FakeAgents()
        next_host = ImHost(tmp_path, agents=restored, clock=Clock())
        withdraw = next_host.sources.provide(replace(source, users=("ou_other",)))
        await next_host.start()
        await next_host.sessions.when_recovered()
        assert restored.opened == []
        assert next_host.sessions.pending_deliveries() == 2
        withdraw()
        next_host.sources.provide(source)
        next_host.sessions.retry()
        await next_host.sessions.when_recovered()
        assert restored.opened == [record.session_id]
        assert next_host.sessions.pending_deliveries(legacy.session_id) == 1
        await next_host.stop()

    asyncio.run(scenario())


def test_lead_commands_require_explicit_private_sender(tmp_path: Path) -> None:
    from dataclasses import replace

    from agent.lead import LeadStore
    from agent.session import JsonlBackend

    async def scenario() -> None:
        agents = FakeAgents()
        sessions = ImSessionHost(tmp_path / "im", agents=agents, config=ImConfig(source_wait_ms=0))  # type: ignore[arg-type]
        await sessions.start()
        try:
            record = await sessions.ensure(
                ImSessionSpec(
                    key=dispatcher_session_key("s1", "lark:cli_a|c1"),
                    owner="dispatcher",
                    composition=ImComposition(
                        agent_preset="default", cwd=str(tmp_path), provider="p", model="m"
                    ),
                    chat="lark:cli_a|c1",
                    output="lark",
                )
            )
            answers: list[str] = []

            async def reply(event: ImMessageEvent, text: str) -> None:
                answers.append(text)

            async def proceed() -> ImOutcome:
                raise AssertionError("command reached model")

            backend = JsonlBackend(tmp_path / "sessions")
            commands = ImCommands(sessions, reply, backend=backend)
            store = LeadStore(backend.directory)

            async def send(
                text: str, *, allowed: bool = True, group: bool = False, chat: str = "c1"
            ) -> None:
                event = make_message(
                    text=text, chat_id=chat, chat_type="group" if group else "direct"
                )
                if allowed:
                    event = replace(event, source=replace(event.source, lead_users=("ou_1",)))
                await commands.handle(event, proceed)

            await send("/lead promote", allowed=False)
            await send("/lead promote", group=True)
            assert not store.leader_id
            await send("/lead promote")
            assert store.leader_id == record.session_id.removeprefix("im-")
            await send("/lead ungroup", allowed=False)
            await send("/lead ungroup", group=True)
            assert store.snapshot()["group_completed"] is True
            await send("/lead ungroup")
            assert "归纳" in answers[-1]
            ungrouped = store.snapshot()
            assert ungrouped["group_completed"] is False
            await send("/lead ungroup")
            assert store.snapshot()["revision"] == ungrouped["revision"]
            await send("/lead group")
            assert store.snapshot()["group_completed"] is True
            await send("/lead status")
            assert "归纳" in answers[-1]
            await send("/lead notify")
            assert "领队通知为安静" in answers[-1]
            await send("/lead notify standard")
            assert "领队通知为标准" in answers[-1]
            await send("/lead notify quiet", allowed=False)
            assert "没有领队权限" in answers[-1]
            await send("/lead notify quiet", chat="c2")
            assert "已绑定领队" in answers[-1]
            await send("/lead notify unknown")
            assert "用法" in answers[-1]
            writable = commands
            commands = ImCommands(sessions, reply, backend=backend, read_only=True)
            await send("/lead notify quiet")
            assert "只读" in answers[-1]
            await send("/lead notify")
            assert "领队通知为标准" in answers[-1]
            commands = writable
            await send("/lead notify 详细")
            assert "领队通知为详细" in answers[-1]
            await send("/new")
            assert "降格" in answers[-1]
            await send("/lead send 请验证")
            await send("/lead send 请验证")
            item = store.claim("", backend.directory / f"{record.session_id}.jsonl")
            assert item and item.text == "请验证"
            await send("/lead demote")
            assert not store.leader_id
        finally:
            await sessions.dispose()

    asyncio.run(scenario())
