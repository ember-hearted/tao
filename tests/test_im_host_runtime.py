"""IM host 运行层测试: intake, sessions, activity, receipts 与组合入口."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent.compaction import CompactionResult
from agent.im import ImError
from ai.message import JsonValue
from app.im import (
    ChatRef,
    ImActivityTracker,
    ImChat,
    ImComposition,
    ImConfig,
    ImDelivery,
    ImHandled,
    ImHost,
    ImIgnored,
    ImInboundEvent,
    ImIntake,
    ImMentions,
    ImMessage,
    ImMessageEvent,
    ImNext,
    ImOutboundEvent,
    ImReceiptStore,
    ImSessionAgent,
    ImSessionFilter,
    ImSessionHost,
    ImSessionRecord,
    ImSessionSpec,
    ImSourceConfig,
    ImSourceRegistry,
    ImStore,
    ImUser,
    delivery_message_id,
    parse_command,
    receipt_operation_id,
    session_id_of,
)
from app.im.model import (
    ImOutcome,
    StoredDelivery,
    StoredReset,
)


class Clock:
    def __init__(self, value: int = 1_000_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


def make_event(
    *,
    bot: str = "lark:cli_x",
    message_id: str = "m1",
    event_id: str | None = "e1",
    chat: ChatRef | None = None,
    sender: str = "u1",
    text: str = "你好",
    time: int = 10,
    mentions_self: bool = False,
) -> ImInboundEvent:
    return ImInboundEvent(
        bot=bot,
        self_id="bot-user",
        event_id=event_id,
        message_id=message_id,
        chat=chat or ChatRef(id="c1", type="direct"),
        sender=ImUser(id=sender),
        text=text,
        time=time,
        mentions=ImMentions(self_=mentions_self),
    )


def make_source(**overrides: object) -> ImSourceConfig:
    values: dict[str, object] = {
        "id": "s1",
        "bot": "lark:cli_x",
        "writable": True,
    }
    values.update(overrides)
    return ImSourceConfig(**values)  # type: ignore[arg-type]


def make_message(
    *,
    bot: str = "lark:cli_x",
    chat_id: str = "c1",
    message_id: str = "m1",
    text: str = "你好",
    seq: int = 1,
    source_id: str = "s1",
) -> ImMessage:
    chat = ImChat(
        key=f"{bot}|{chat_id}",
        bot=bot,
        ref=ChatRef(id=chat_id, type="direct"),
        source=source_id,
    )
    return ImMessage(
        key=f"{bot}|{message_id}",
        seq=seq,
        chat=chat,
        sender=ImUser(id="u1"),
        text=text,
        time=10,
        via="platform",
        mentions=ImMentions(),
    )


class FakeAgent:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.running = False
        self.cancelled = 0
        self.accepted: list[tuple[str, ImDelivery]] = []

    def cancel(self) -> None:
        self.running = False
        self.cancelled += 1

    async def accept(self, message_id: str, delivery: ImDelivery) -> None:
        self.accepted.append((message_id, delivery))

    async def when_idle(self) -> None:
        await asyncio.sleep(0)

    async def compact(self) -> CompactionResult:
        return CompactionResult("empty")


class FakeAgents:
    def __init__(self) -> None:
        self.live_agents: dict[str, FakeAgent] = {}
        self.opened: list[ImSessionRecord] = []
        self.disposed: list[str] = []
        self.existing: set[str] = set()
        self.inserted: set[str] = set()
        self.fail_open: Exception | None = None

    def live(self, session_id: str) -> ImSessionAgent | None:
        return self.live_agents.get(session_id)

    async def open(self, record: ImSessionRecord) -> ImSessionAgent:
        self.opened.append(record)
        if self.fail_open is not None:
            raise self.fail_open
        agent = self.live_agents.get(record.session_id)
        if agent is None:
            agent = FakeAgent(record.session_id)
            self.live_agents[record.session_id] = agent
        return agent

    async def dispose(self, session_id: str) -> None:
        self.disposed.append(session_id)
        self.live_agents.pop(session_id, None)

    async def exists(self, session_id: str) -> bool:
        return session_id in self.existing

    async def has_message(self, session_id: str, message_id: str) -> bool:
        del session_id
        return message_id in self.inserted


def composition() -> ImComposition:
    return ImComposition(
        agent_preset="default",
        cwd="/tmp/work",
        provider="faux",
        model="faux-1",
    )


def session_spec(
    key: str = "conversation:k",
    *,
    owner: str = "im",
    chat: str | None = "lark:cli_x|c1",
    ephemeral: bool = False,
) -> ImSessionSpec:
    return ImSessionSpec(
        key=key,
        owner=owner,
        composition=composition(),
        chat=chat,
        ephemeral=ephemeral,
    )


def test_intake_admission_waterfall_dedupe_and_ignore(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        config = ImConfig(source_wait_ms=0)
        store = ImStore(tmp_path / "im", clock=clock)
        await store.start()
        sources = ImSourceRegistry(config.source_wait_ms)
        intake = ImIntake(config, store, sources, clock=clock)
        sources.provide(make_source())
        order: list[str] = []

        async def first(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del event
            order.append("first")
            return await proceed()

        async def second(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del proceed
            order.append(f"second:{event.message.text}")
            return ImHandled(by="second", sessions=("s1",))

        remove_first = intake.on_message(first, prepend=True)
        intake.on_message(second)
        await intake.receive(make_event())
        await intake.idle()
        assert order == ["first", "second:你好"]
        message = store.latest("lark:cli_x|c1")
        assert message is not None and message.seq == 1
        state = store.state(message.key)
        assert state is not None and state.outcome == ImHandled(by="second", sessions=("s1",))

        # 同一事件重投不新增消息, 即使负载变化.
        await intake.receive(make_event(text="改过"))
        assert len(store.after("lark:cli_x|c1", 0, 10)) == 1

        # 未匹配来源不落消息, 只记事件.
        await intake.receive(
            make_event(bot="lark:other", message_id="m2", event_id="e2", text="忽略")
        )
        assert store.event("lark:other|e2") is not None
        assert store.latest("lark:other|c1") is None

        # 只存 addressed 的来源跳过群聊未提及消息.
        sources.provide(make_source(id="addr", bot="lark:addr", store="addressed"))
        await intake.receive(
            make_event(
                bot="lark:addr",
                message_id="m3",
                event_id="e3",
                chat=ChatRef(id="group", type="group"),
                text="群消息",
            )
        )
        assert store.latest("lark:addr|group") is None
        assert store.event("lark:addr|e3") is not None
        await intake.receive(
            make_event(
                bot="lark:addr",
                message_id="m4",
                event_id="e4",
                chat=ChatRef(id="group", type="group"),
                text="@bot /status",
                mentions_self=True,
            )
        )
        await intake.idle()
        group_message = store.latest("lark:addr|group")
        assert group_message is not None
        assert group_message.addressed
        assert group_message.command is not None
        assert group_message.command.name == "status"
        assert parse_command("/stop 现在") is not None

        remove_first()
        assert store.latest("lark:cli_x|c1") is not None
        await store.dispose()

    asyncio.run(scenario())


def test_intake_failure_blocks_chat_and_source_wait(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        config = ImConfig(source_wait_ms=100)
        store = ImStore(tmp_path / "im", clock=clock)
        await store.start()
        sources = ImSourceRegistry(config.source_wait_ms)
        sources.start(clock())
        intake = ImIntake(config, store, sources, clock=clock)
        withdraw = sources.provide(make_source())
        attempts: list[str] = []
        fail = True

        async def listener(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            nonlocal fail
            del proceed
            attempts.append(event.message.text)
            if fail:
                raise RuntimeError("boom")
            return ImHandled(by="test")

        intake.on_message(listener)
        await intake.receive(make_event(message_id="m1", event_id="e1", text="一"))
        await intake.idle()
        assert attempts == ["一"]
        assert len(store.pending()) == 1
        await intake.receive(make_event(message_id="m2", event_id="e2", text="二"))
        await intake.idle()
        assert attempts == ["一", "一"]
        assert len(store.pending()) == 2
        state = store.state("lark:cli_x|m1")
        assert state is not None and state.dispatch == "pending"

        fail = False
        intake.pump()
        await intake.idle()
        assert attempts == ["一", "一", "一", "二"]
        assert store.pending() == []

        # 来源撤掉后等待窗口内保持 pending, 超时后 ignored.
        intake.hold()
        await intake.receive(make_event(message_id="m3", event_id="e3", text="待定"))
        withdraw()
        intake.release()
        await intake.idle()
        assert len(store.pending()) == 1
        intake.pump()
        await intake.idle()
        assert len(store.pending()) == 1
        clock.advance(101)
        intake.pump()
        await intake.idle()
        state = store.state("lark:cli_x|m3")
        assert state is not None and state.outcome == ImIgnored(reason="source s1 removed")
        await store.dispose()

    asyncio.run(scenario())


def test_intake_hold_oversize_permanent_and_dispose(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        config = ImConfig(max_input_bytes=1000, source_wait_ms=0)
        store = ImStore(tmp_path / "im", max_records=100, clock=clock)
        await store.start()
        sources = ImSourceRegistry(0)
        sources.provide(make_source())
        intake = ImIntake(config, store, sources, clock=clock)
        seen: list[str] = []

        async def listener(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del proceed
            seen.append(event.message.key)
            if "big" in event.message.text:
                raise ImError("capacity", "too big", permanent=True)
            if "bye" in event.message.text:
                raise ImError("unavailable", "later")
            return ImHandled(by="test")

        intake.on_message(listener)
        intake.hold()
        await intake.receive(make_event(message_id="m1", event_id="e1", text="先等"))
        await asyncio.sleep(0)
        assert store.pending() != []
        intake.release()
        await intake.idle()
        assert seen == ["lark:cli_x|m1"]

        await intake.receive(make_event(message_id="m2", event_id="e2", text="big"))
        await intake.idle()
        state = store.state("lark:cli_x|m2")
        assert state is not None and isinstance(state.outcome, ImIgnored)
        await intake.receive(make_event(message_id="m3", event_id="e3", text="bye"))
        await intake.idle()
        state = store.state("lark:cli_x|m3")
        assert state is not None and state.dispatch == "pending"

        too_long = "x" * 300
        await intake.receive(make_event(message_id="m4", event_id="e4", text=too_long))
        assert store.event("lark:cli_x|e4") is not None
        assert store.latest("lark:cli_x|c1") is not None

        own_event = ImOutboundEvent(
            bot="lark:cli_x",
            self_id="bot-user",
            message_id="self1",
            chat=ChatRef(id="c1", type="direct"),
            text="y" * 800,
            time=10,
        )
        stored = await intake.outbound(own_event)
        assert stored is not None
        assert stored.via == "self"
        assert len(stored.text.encode()) <= 1000
        assert stored.text != "y" * 800
        assert (
            await intake.outbound(
                ImOutboundEvent(
                    bot="unadmitted",
                    self_id="bot-user",
                    message_id="x",
                    chat=ChatRef(id="c", type="direct"),
                    text="hi",
                    time=1,
                )
            )
            is None
        )

        # thread 自动登记父 chat.
        sources.provide(make_source(id="thread", chats=("parent",)))
        await intake.receive(
            make_event(
                message_id="m5",
                event_id="e5",
                chat=ChatRef(
                    id="t1",
                    type="thread",
                    parent=ChatRef(id="parent", type="group"),
                    root_message_id="root",
                ),
                text="线程",
            )
        )
        await intake.idle()
        assert store.chat("lark:cli_x|parent") is not None

        await intake.dispose()
        with pytest.raises(ImError):
            await intake.receive(make_event(message_id="late", event_id="late"))
        await store.dispose()

    asyncio.run(scenario())


def test_intake_receive_disposed_and_prepend_order(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = ImConfig(source_wait_ms=0)
        store = ImStore(tmp_path / "im")
        await store.start()
        sources = ImSourceRegistry(0)
        sources.provide(make_source())
        intake = ImIntake(config, store, sources)
        intake.hold()
        calls: list[str] = []

        async def later(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del event
            calls.append("later")
            return await proceed()

        async def earlier(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del event
            calls.append("earlier")
            return await proceed()

        intake.on_message(later)
        intake.on_message(earlier, prepend=True)
        await intake.receive(make_event())
        intake.release()
        await intake.idle()
        assert calls == ["earlier", "later"]
        await intake.dispose()
        await store.dispose()

    asyncio.run(scenario())


def test_sessions_ensure_list_set_chat_and_ownership(tmp_path: Path) -> None:
    async def scenario() -> None:
        agents = FakeAgents()
        config = ImConfig(source_wait_ms=0)
        sessions = ImSessionHost(tmp_path / "im", agents=agents, config=config)
        await sessions.start()
        created: list[str] = []
        sessions.add_created_listener(lambda record: created.append(record.session_id))
        spec = session_spec()
        record = await sessions.ensure(spec)
        assert record.session_id == session_id_of("conversation:k", 0)
        assert record.generation == 0
        assert created == [record.session_id]
        assert sessions.get("conversation:k") == record
        assert sessions.get(record.session_id) == record
        assert sessions.hosted(record.session_id) == record
        assert sessions.list() == [record]
        assert sessions.for_chat("lark:cli_x|c1") == [record]
        assert sessions.list(ImSessionFilter(owner="other")) == []
        assert sessions.of(record.session_id) == record

        changed = session_spec()
        changed = ImSessionSpec(
            key=changed.key,
            owner=changed.owner,
            composition=composition(),
            chat="lark:cli_x|c2",
            output="summary",
        )
        updated = await sessions.ensure(changed)
        assert updated.session_id == record.session_id
        assert updated.chat == "lark:cli_x|c2"
        assert updated.output == "summary"
        assert updated.created_at == record.created_at

        with pytest.raises(ImError):
            await sessions.ensure(session_spec(owner="other"))
        updated = await sessions.set_chat("conversation:k", None)
        assert updated.chat is None
        updated = await sessions.set_chat(record.session_id, "lark:cli_x|c3")
        assert updated.chat == "lark:cli_x|c3"
        with pytest.raises(ImError):
            await sessions.ensure(session_spec(key=" "))
        agents.existing.add(session_id_of("other", 0))
        with pytest.raises(ImError):
            await sessions.ensure(session_spec(key="other"))
        with pytest.raises(ImError):
            await sessions.stop("missing")
        await sessions.dispose()

    asyncio.run(scenario())


def test_sessions_deliver_dedupe_persistence_and_recovery(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        agents = FakeAgents()
        config = ImConfig(source_wait_ms=0, max_input_bytes=4096)
        sessions = ImSessionHost(tmp_path / "im", agents=agents, config=config, clock=clock)
        await sessions.start()
        record = await sessions.ensure(session_spec())
        message = make_message()
        delivery = ImDelivery(id="m1", messages=(message,))
        await sessions.deliver("conversation:k", delivery)
        agent = agents.live_agents[record.session_id]
        assert len(agent.accepted) == 1
        accepted_id, accepted_delivery = agent.accepted[0]
        assert accepted_id == delivery_message_id(record.session_id, "m1")
        assert accepted_delivery == delivery
        assert sessions.trigger(record.session_id) == message
        assert sessions.delivered_to("conversation:k", "m1") == record.session_id
        assert sessions.pending_deliveries() == 0
        await sessions.deliver("conversation:k", delivery)
        assert len(agent.accepted) == 1

        inject = ImDelivery(id="m2", mode="inject", messages=(message,))
        await sessions.deliver(record.session_id, inject)
        assert len(agent.accepted) == 2
        assert sessions.trigger(record.session_id) == message

        with pytest.raises(ImError):
            await sessions.deliver(
                "conversation:k",
                ImDelivery(id="big", content="x" * 5000),
            )

        # 打开 agent 失败时 delivery 保持 pending, 重启恢复只接纳一次.
        agents.fail_open = RuntimeError("open failed")
        with pytest.raises(RuntimeError):
            await sessions.deliver(
                "conversation:k",
                ImDelivery(id="m3", messages=(message,)),
            )
        assert sessions.pending_deliveries() == 1
        agents.fail_open = None
        await sessions.dispose()

        agents2 = FakeAgents()
        recovered = ImSessionHost(
            tmp_path / "im",
            agents=agents2,
            config=config,
            clock=clock,
        )
        await recovered.start()
        await recovered.when_recovered()
        record2 = recovered.get("conversation:k")
        assert record2 is not None and record2.session_id == record.session_id
        agent2 = agents2.live_agents[record.session_id]
        assert [item[0] for item in agent2.accepted] == [
            delivery_message_id(record.session_id, "m3"),
        ]
        assert recovered.pending_deliveries() == 0
        await recovered.dispose()

        # 若日志里已有该消息, 恢复不重复 accept, 只标记 admitted.
        agents3 = FakeAgents()
        message_id = delivery_message_id(record.session_id, "m4")
        agents3.inserted.add(message_id)
        recovered2 = ImSessionHost(
            tmp_path / "im",
            agents=agents3,
            config=config,
            clock=clock,
        )
        # 构造一个未 admitted 的 delivery 记录后启动.
        payload: dict[str, JsonValue] = {
            "version": 1,
            "sessions": {"conversation:k": record.to_payload()},
            "deliveries": {
                f"{record.session_id}|m4": StoredDelivery(
                    session=record.session_id,
                    delivery=ImDelivery(id="m4", messages=(message,)),
                    created_at=clock(),
                    admitted=False,
                ).to_payload()
            },
            "resets": {},
        }
        (tmp_path / "im" / "sessions.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
        await recovered2.start()
        await recovered2.when_recovered()
        assert recovered2.pending_deliveries() == 0
        assert agents3.live_agents[record.session_id].accepted == []
        await recovered2.dispose()

    asyncio.run(scenario())


def test_sessions_reset_generation_receipts_and_ephemeral(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        agents = FakeAgents()
        config = ImConfig(source_wait_ms=0, max_input_bytes=4096)
        sessions = ImSessionHost(tmp_path / "im", agents=agents, config=config, clock=clock)
        await sessions.start()
        reset_events: list[tuple[str, str]] = []
        created_events: list[str] = []
        sessions.add_reset_listener(
            lambda record, reason: reset_events.append((record.session_id, reason))
        )
        sessions.add_created_listener(lambda record: created_events.append(record.session_id))
        record = await sessions.ensure(session_spec())
        agent = await sessions.agent(record.session_id)
        assert isinstance(agent, FakeAgent)
        agent.running = True
        assert await sessions.stop(record.session_id) is True
        assert agent.cancelled == 1
        assert await sessions.stop(record.session_id) is False
        agent.running = True

        replaced = await sessions.reset(
            "conversation:k",
            "user",
            operation_id="op1",
            expected_generation=0,
        )
        assert replaced == record.session_id
        assert agent.cancelled == 2
        assert record.session_id in agents.disposed
        updated = sessions.get("conversation:k")
        assert updated is not None and updated.generation == 1
        assert updated.session_id == session_id_of("conversation:k", 1)
        assert reset_events == [(record.session_id, "user")]
        assert created_events == [record.session_id, updated.session_id]
        with pytest.raises(ImError):
            await sessions.agent(record.session_id)
        new_agent = await sessions.agent("conversation:k")
        assert isinstance(new_agent, FakeAgent)
        assert new_agent.session_id == updated.session_id

        same = await sessions.reset("conversation:k", "again", operation_id="op1")
        assert same == record.session_id
        assert sessions.get("conversation:k") is not None
        assert sessions.get("conversation:k").generation == 1  # type: ignore[union-attr]
        assert await sessions.reset("missing", "x", operation_id="missing") is None
        assert (
            await sessions.reset(
                "conversation:k",
                "stale",
                expected_generation=0,
            )
            is None
        )

        # reset 丢弃旧代际未 admitted 的 delivery.
        agents.fail_open = RuntimeError("open failed")
        with pytest.raises(RuntimeError):
            await sessions.deliver(
                "conversation:k",
                ImDelivery(id="pending", messages=(make_message(),)),
            )
        assert sessions.pending_deliveries() == 1
        agents.fail_open = None
        await sessions.reset(
            "conversation:k",
            "clean",
            expected_generation=1,
        )
        assert sessions.pending_deliveries() == 0
        assert sessions.get("conversation:k").generation == 2  # type: ignore[union-attr]
        await sessions.dispose()

    asyncio.run(scenario())


def test_sessions_ephemeral_and_pending_reset_recovery(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        agents = FakeAgents()
        config = ImConfig(source_wait_ms=0)
        sessions = ImSessionHost(tmp_path / "im", agents=agents, config=config, clock=clock)
        await sessions.start()
        record = await sessions.ensure(session_spec(ephemeral=True))
        await sessions.deliver(
            "conversation:k",
            ImDelivery(id="m1", messages=(make_message(),)),
        )
        for _ in range(3):
            await asyncio.sleep(0)
        assert record.session_id in agents.disposed
        await sessions.dispose()

        payload: dict[str, JsonValue] = {
            "version": 1,
            "sessions": {
                "conversation:r": ImSessionRecord(
                    key="conversation:r",
                    owner="im",
                    composition=composition(),
                    session_id=session_id_of("conversation:r", 0),
                    generation=0,
                    created_at=clock(),
                    last_active_at=clock(),
                ).to_payload()
            },
            "deliveries": {},
            "resets": {
                "conversation:r|op": StoredReset(
                    replaced=session_id_of("conversation:r", 0),
                    from_generation=0,
                    created_at=clock(),
                ).to_payload()
            },
        }
        (tmp_path / "im" / "sessions.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
        agents2 = FakeAgents()
        recovered = ImSessionHost(
            tmp_path / "im",
            agents=agents2,
            config=config,
            clock=clock,
        )
        await recovered.start()
        await recovered.when_recovered()
        updated = recovered.get("conversation:r")
        assert updated is not None and updated.generation == 1
        assert updated.session_id == session_id_of("conversation:r", 1)
        await recovered.dispose()

    asyncio.run(scenario())


def test_sessions_oversized_and_open_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        agents = FakeAgents()
        config = ImConfig(source_wait_ms=0, max_input_bytes=10)
        sessions = ImSessionHost(tmp_path / "im", agents=agents, config=config)
        await sessions.start()
        await sessions.ensure(session_spec())
        with pytest.raises(ImError) as excinfo:
            await sessions.deliver(
                "conversation:k",
                ImDelivery(id="m1", messages=(make_message(),)),
            )
        assert excinfo.value.permanent is True
        await sessions.dispose()

        agents2 = FakeAgents()
        agents2.fail_open = ImError("unavailable", "x")
        sessions2 = ImSessionHost(
            tmp_path / "im2",
            agents=agents2,
            config=ImConfig(source_wait_ms=0),
        )
        await sessions2.start()
        await sessions2.ensure(session_spec())
        with pytest.raises(ImError):
            await sessions2.agent("conversation:k")
        await sessions2.dispose()

    asyncio.run(scenario())


def test_activity_tracker_snapshots_and_settlement() -> None:
    clock = Clock(100)
    record = ImSessionRecord(
        key="conversation:k",
        owner="im",
        composition=composition(),
        session_id="im-x",
        generation=0,
        created_at=1,
        last_active_at=1,
    )
    trigger = make_message()
    deps_map: dict[str, ImSessionRecord] = {"im-x": record}
    triggers: dict[str, ImMessage] = {"im-x": trigger}

    class Deps:
        def hosted(self, session_id: str) -> ImSessionRecord | None:
            return deps_map.get(session_id)

        def trigger(self, session_id: str) -> ImMessage | None:
            return triggers.get(session_id)

    tracker = ImActivityTracker(Deps(), clock=clock)
    events: list[tuple[str, str, tuple[tuple[str, str], ...]]] = []

    def listener(activity: object, change: object) -> None:
        from app.im.model import ImActivity, ImReasoningSegment, ImTextSegment

        assert isinstance(activity, ImActivity)
        assert isinstance(change, str)
        summary: list[tuple[str, str]] = []
        for segment in activity.segments:
            if isinstance(segment, (ImTextSegment, ImReasoningSegment)):
                summary.append((segment.kind, segment.text))
            else:
                summary.append((segment.kind, f"{segment.status}:{segment.result or segment.args}"))
        events.append((change, activity.status, tuple(summary)))

    remove = tracker.on_activity(listener)
    assert tracker.current("missing") is None
    assert not tracker.running("missing")
    tracker.turn_started("missing", 1)
    tracker.turn_started("im-x", 1)
    tracker.text_delta("im-x", "你")
    tracker.text_delta("im-x", "好")
    tracker.reasoning_delta("im-x", "想")
    snapshot = tracker.current("im-x")
    assert snapshot is not None
    assert snapshot.trigger == trigger
    assert snapshot.status == "running"
    assert tracker.running("im-x")
    assert snapshot.segments[0].kind == "text"
    assert snapshot.segments[0].text == "你好"
    assert snapshot.segments[1].kind == "reasoning"

    tracker.tool_call("im-x", 1, "call1", "bash", "x" * 2100)
    tracker.tool_result("im-x", 1, "call1", "y" * 2100, is_error=True)
    tracker.tool_result("im-x", 1, "missing", "ignored")
    clock.advance(5)
    tracker.fail("im-x", 1, "failed")
    assert tracker.current("im-x") is not None
    assert tracker.current("im-x").error == "failed"  # type: ignore[union-attr]
    tracker.settle("missing", 1, "completed")
    tracker.settle("im-x", 1, "aborted", disposed=True, error="stop")
    tracker.settle("im-x", 1, "error")
    assert tracker.current("im-x") is not None
    assert tracker.current("im-x").status == "cancelled"  # type: ignore[union-attr]
    assert tracker.current("im-x").disposed  # type: ignore[union-attr]
    assert tracker.current("im-x").error == "stop"  # type: ignore[union-attr]
    assert events[0][0] == "start"
    assert events[-1][0] == "end"
    removal_events = len(events)
    remove()
    tracker.forget("im-x")
    tracker.idle("missing")
    assert tracker.current("im-x") is None
    assert len(events) == removal_events

    tracker.turn_started("im-x", 1)
    tracker.idle("im-x")
    assert tracker.current("im-x").status == "done"  # type: ignore[union-attr]
    tracker.turn_started("im-x", 2)
    assert tracker.current("im-x").turn == 2  # type: ignore[union-attr]
    tracker.settle("im-x", 2, "error")
    assert tracker.current("im-x").error == "turn failed"  # type: ignore[union-attr]
    tracker.settle("im-x", 2, "completed")
    tracker.settle("im-x", 2, "error", error=None)


def test_receipts_idempotency_conflict_attribution_and_capacity(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        config = ImConfig(max_records=2, retention_ms=3_600_000, source_wait_ms=0)
        receipts = ImReceiptStore(tmp_path / "im", config=config, clock=clock)
        await receipts.start()
        pending = await receipts.begin("op1", chat="b|c", digest="d1", session="s1")
        assert pending.status == "pending"
        again = await receipts.begin("op1", chat="b|c", digest="d1", session="s1")
        assert again == pending
        with pytest.raises(ImError):
            await receipts.begin("op1", chat="b|c", digest="d2", session="s1")
        with pytest.raises(ImError):
            await receipts.begin("op1", chat="b|c", digest="d1", session="s2")
        with pytest.raises(ImError):
            await receipts.complete("missing", "failed")
        with pytest.raises(ImError):
            await receipts.complete("op1", "pending")
        await receipts.begin("op2", chat="b|c", digest="d2", session="s2")
        with pytest.raises(ImError):
            await receipts.begin("op3", chat="b|c", digest="d3")
        confirmed = await receipts.complete("op1", "confirmed", message="b|m1")
        assert confirmed.status == "confirmed"
        attribution = receipts.attribution("b|m1")
        assert attribution is not None
        assert attribution.session == "s1" and attribution.chat == "b|c"
        clock.advance(10)
        await receipts.begin("op3", chat="b|c", digest="d3")
        assert receipts.get("op1") is None
        assert receipts.attribution("b|m1") is None
        await receipts.complete("op2", "partial", message="b|m2", error="partial")
        assert receipts.get("op2") is not None
        assert receipts.get("op2").message == "b|m2"  # type: ignore[union-attr]
        await receipts.dispose()

        reloaded = ImReceiptStore(tmp_path / "im", config=config, clock=clock)
        await reloaded.start()
        assert reloaded.get("op2") is not None
        assert reloaded.attribution("b|m2") is not None
        assert reloaded.get("op1") is None
        assert reloaded.get("op3") is not None
        clock.advance(3_600_001)
        await reloaded.sweep(clock())
        assert reloaded.get("op2") is None
        assert reloaded.attribution("b|m2") is None
        assert reloaded.get("op3") is not None
        await reloaded.dispose()

    asyncio.run(scenario())


def test_receipts_corrupt_and_unopened(tmp_path: Path) -> None:
    assert receipt_operation_id("s", "c") == receipt_operation_id("s", "c")
    assert receipt_operation_id("s", "c") != receipt_operation_id("s", "d")
    receipts = ImReceiptStore(tmp_path / "im", config=ImConfig())
    with pytest.raises(ImError):
        asyncio.run(receipts.begin("op", chat="c", digest="d"))
    with pytest.raises(ImError):
        asyncio.run(receipts.complete("op", "confirmed"))
    with pytest.raises(ImError):
        asyncio.run(receipts.sweep(0))
    path = tmp_path / "bad" / "receipts.json"
    path.parent.mkdir()
    path.write_text("not json", encoding="utf-8")

    async def scenario() -> None:
        bad = ImReceiptStore(tmp_path / "bad", config=ImConfig())
        with pytest.raises(ImError):
            await bad.start()

    asyncio.run(scenario())


def test_host_facade_integration(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        agents = FakeAgents()
        host = ImHost(
            tmp_path / ".tao" / "im",
            agents=agents,
            config=ImConfig(source_wait_ms=0),
            clock=clock,
        )
        assert not host.started
        await host.start()
        assert host.started
        await host.start()
        host.sources.provide(make_source())
        seen: list[str] = []

        async def listener(event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
            del proceed
            seen.append(event.message.key)
            record = await host.sessions.ensure(session_spec())
            await host.sessions.deliver(
                record.session_id,
                ImDelivery(id=event.message.key, messages=(event.message,)),
            )
            return ImHandled(by="dispatcher", sessions=(record.session_id,))

        host.intake.on_message(listener)
        await host.intake.receive(make_event())
        await host.intake.idle()
        assert seen == ["lark:cli_x|m1"]
        record = host.sessions.get("conversation:k")
        assert record is not None
        assert host.sessions.trigger(record.session_id) is not None
        assert host.activity.current(record.session_id) is None
        host.activity.turn_started(record.session_id, 1)
        host.activity.text_delta(record.session_id, "回复")
        assert host.activity.current(record.session_id) is not None
        receipt = await host.receipts.begin("op", chat="lark:cli_x|c1", digest="d")
        assert receipt.status == "pending"
        assert host.sessions.pending_deliveries() == 0
        await host.stop()
        await host.stop()
        assert not host.started

    asyncio.run(scenario())
