"""平台无关 IM host 的类型、来源规则与消息库测试."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Literal

import pytest

from agent.im import ImError
from ai.message import JsonValue
from app.im import (
    ChatRef,
    ImChat,
    ImComposition,
    ImConfig,
    ImDelivery,
    ImHandled,
    ImIgnored,
    ImMessage,
    ImMessageDraft,
    ImQuote,
    ImSourceConfig,
    ImSourceDispatch,
    ImSourceRegistry,
    ImStore,
    ImUser,
    admitting_source,
    allows,
    chat_of,
    input_bytes,
    message_from_draft,
    parse_command,
    split_key,
)
from app.im.model import (
    ChatType,
    ImActivity,
    ImMentions,
    ImReasoningSegment,
    ImReceipt,
    ImSessionRecord,
    ImSessionSpec,
    ImTextSegment,
    ImToolSegment,
    StoredEvent,
    im_chat_key,
    im_message_key,
    outcome_from_payload,
    outcome_to_payload,
)


class Clock:
    def __init__(self, value: int = 1_000_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


def chat_ref(chat_id: str = "c1", kind: ChatType = "direct") -> ChatRef:
    return ChatRef(id=chat_id, type=kind, name="测试 chat")


def source(**overrides: object) -> ImSourceConfig:
    values: dict[str, object] = {
        "id": "s1",
        "bot": "lark:cli_x",
        "writable": True,
    }
    values.update(overrides)
    return ImSourceConfig(**values)  # type: ignore[arg-type]


def draft(
    *,
    bot: str = "lark:cli_x",
    message_id: str = "m1",
    chat: ChatRef | None = None,
    text: str = "你好",
    source_id: str = "s1",
    via: Literal["platform", "self"] = "platform",
    aliases: tuple[str, ...] = (),
    time: int = 10,
) -> ImMessageDraft:
    ref = chat or chat_ref()
    im_chat = ImChat(
        key=im_chat_key(bot, ref.id),
        bot=bot,
        ref=ref,
        source=source_id,
    )
    return ImMessageDraft(
        key=im_message_key(bot, message_id),
        chat=im_chat,
        sender=ImUser(id="u1", name="艾丽斯"),
        text=text,
        time=time,
        via=via,
        aliases=aliases,
    )


def test_model_roundtrip_and_helpers() -> None:
    parent = ChatRef(id="p1", type="group")
    thread = ChatRef(
        id="t1",
        type="thread",
        parent=parent,
        root_message_id="m0",
    )
    assert ChatRef.from_payload(thread.to_payload()) == thread
    user = ImUser(id="u1", name="Alice", is_bot=True, self_=True)
    assert ImUser.from_payload(user.to_payload()) == user
    quote = ImQuote(key="b|q1", sender=user, text="引用")
    assert ImQuote.from_payload(quote.to_payload()) == quote
    mentions = ImMentions(self_=True, all_=False, users=("u1", "u2"))
    assert ImMentions.from_payload(mentions.to_payload()) == mentions
    command = parse_command("  /stop now")
    assert command is not None and command.name == "stop" and command.raw_input == "now"
    assert parse_command("hello") is None
    assert parse_command("/clear()") is None
    assert parse_command("/") is None
    assert split_key("lark:cli_x|c1") == ("lark:cli_x", "c1")
    assert split_key("bare") == ("", "bare")

    spec = ImSessionSpec(
        key="conversation:k",
        owner="dispatcher",
        composition=ImComposition(
            agent_preset="default",
            cwd="/tmp/work",
            provider="faux",
            model="faux-1",
        ),
    )
    record = ImSessionRecord(
        key=spec.key,
        owner=spec.owner,
        composition=spec.composition,
        session_id="im-x",
        generation=0,
        created_at=1,
        last_active_at=2,
    )
    assert ImSessionRecord.from_payload(record.to_payload()) == record

    delivery = ImDelivery(id="d1", messages=())
    assert ImDelivery.from_payload(delivery.to_payload()) == delivery
    receipt = ImReceipt(
        operation_id="op",
        chat="b|c",
        digest="d",
        status="confirmed",
        created_at=3,
        session="im-x",
        message="b|m",
    )
    assert ImReceipt.from_payload("op", receipt.to_payload()) == receipt
    assert outcome_from_payload(
        outcome_to_payload(ImHandled(by="test", sessions=("s",)))
    ) == ImHandled(by="test", sessions=("s",))
    assert outcome_from_payload(outcome_to_payload(ImIgnored(reason="why"))) == ImIgnored(
        reason="why"
    )

    message_draft = ImMessageDraft(
        key="b|m",
        chat=ImChat(key="b|c", bot="b", ref=chat_ref("c"), source="s1"),
        sender=user,
        text="hi",
        time=1,
        via="platform",
        quote=quote,
        mentions=mentions,
        command=command,
        aliases=("alias",),
        content={"type": "text", "text": "hi"},
    )
    message = ImMessage.from_payload(message_from_draft(message_draft, 1).to_payload())
    assert message.key == "b|m"
    assert message.quote == quote
    assert message.command == command
    assert message.mentions == mentions
    assert message.aliases == ("alias",)

    activity = ImActivity(
        session=record,
        turn=1,
        status="running",
        segments=(
            ImTextSegment(text="a"),
            ImReasoningSegment(text="b"),
            ImToolSegment(call_id="c", name="t", args="{}"),
        ),
        started_at=1,
        updated_at=2,
    )
    assert activity.segments[0].kind == "text"


def test_model_rejects_malformed_payloads() -> None:
    with pytest.raises(ImError):
        ChatRef.from_payload(None)
    with pytest.raises(ImError):
        ChatRef.from_payload({"id": "c", "type": "bogus"})
    with pytest.raises(ImError):
        ImChat.from_payload({"key": "k"})
    with pytest.raises(ImError):
        ImUser.from_payload({"id": 1})
    with pytest.raises(ImError):
        ImMessage.from_payload({"key": "k", "seq": "x"})
    with pytest.raises(ImError):
        ImDelivery.from_payload({"id": "d", "mode": "bad"})
    with pytest.raises(ImError):
        ImReceipt.from_payload("op", {"chat": "c", "digest": "d", "status": "bad", "created_at": 1})
    with pytest.raises(ImError):
        outcome_from_payload({"kind": "other"})
    with pytest.raises(ImError):
        ImMessage.from_payload(
            {
                "key": "k",
                "seq": 1,
                "chat": {
                    "key": "b|c",
                    "bot": "b",
                    "ref": {"id": "c", "type": "direct"},
                    "source": "s",
                },
                "sender": {"id": "u"},
                "text": "x",
                "time": 1,
                "via": "bad",
            }
        )


def test_config_validation() -> None:
    assert ImConfig().source_wait_ms == 60_000
    with pytest.raises(ImError):
        ImConfig(retention_ms=10)
    with pytest.raises(ImError):
        ImConfig(max_records=0)
    with pytest.raises(ImError):
        ImConfig(source_wait_ms=-1)


def test_sources_validate_match_and_wait() -> None:
    clock = Clock(5_000)
    changed: list[tuple[str, bool]] = []
    validated: list[str] = []

    class Host:
        def validate_source(self, source: ImSourceConfig) -> None:
            validated.append(source.id)

        def source_changed(self, source: ImSourceConfig, present: bool) -> None:
            changed.append((source.id, present))

    registry = ImSourceRegistry(100, Host())
    assert registry.waiting(clock()) is True
    registry.start(clock())
    assert registry.waiting(clock()) is True
    assert registry.waiting(clock() + 101) is False

    rule = source(chats=("parent",), users=("u1",))
    withdraw = registry.provide(rule)
    assert registry.get("s1") == rule
    assert registry.list() == [rule]
    assert validated == ["s1"]
    assert changed == [("s1", True)]
    with pytest.raises(ImError):
        registry.provide(rule)
    registry.check(rule)
    withdraw()
    withdraw()
    assert registry.list() == []
    assert changed == [("s1", True), ("s1", False)]

    child = ChatRef(
        id="t1",
        type="thread",
        parent=ChatRef(id="parent", type="group"),
        root_message_id="m0",
    )
    assert allows((), "any")
    assert not allows(("u1",), "u2")
    assert admitting_source([source(chats=("parent",))], "lark:cli_x", child) is not None
    assert admitting_source([source(bot="*")], "lark:cli_other", chat_ref()) is not None
    assert admitting_source([source(bot="other")], "lark:cli_x", chat_ref()) is None
    im_chat = chat_of(
        "lark:cli_x",
        child,
        source(chats=("parent",)),
    )
    assert im_chat.parent == "lark:cli_x|parent"
    assert im_chat.root_message == "lark:cli_x|m0"

    for bad in (
        source(id=" "),
        source(bot=" "),
        source(store="bad"),  # type: ignore[arg-type]
        source(
            dispatch=ImSourceDispatch(
                agent_preset="default",
                provider="faux",
                model="faux-1",
                cwd="relative",
            )
        ),
        source(
            dispatch=ImSourceDispatch(
                agent_preset="",
                provider="faux",
                model="faux-1",
                cwd="/tmp",
            )
        ),
    ):
        with pytest.raises(ImError):
            ImSourceRegistry(0).provide(bad)


def test_store_seq_dedupe_promotion_aliases_and_history(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        store = ImStore(tmp_path / "im", max_records=3, retention_ms=3_600_000, clock=clock)
        await store.start()
        first = await store.put(draft(message_id="m1", aliases=("alias1",)), "pending")
        assert first.seq == 1
        again = await store.put(draft(message_id="m1", text="变了"), "pending")
        assert again.seq == 1 and again.text == "你好"
        assert store.get("lark:cli_x|alias1") == first
        second = await store.put(draft(message_id="m2", text="第二"), "done")
        third = await store.put(draft(message_id="m3", text="第三"), "pending")
        assert [second.seq, third.seq] == [2, 3]
        assert store.latest("lark:cli_x|c1") == third
        assert [m.seq for m in store.after("lark:cli_x|c1", 0, 10)] == [1, 2, 3]
        assert [m.seq for m in store.after("lark:cli_x|c1", 1, 1)] == [2]
        assert [m.seq for m in store.before("lark:cli_x|c1", 3, 1)] == [2]
        assert [m.seq for m in store.after("lark:cli_x|c1", 0, 10, lambda m: m.seq != 2)] == [
            1,
            3,
        ]
        assert [m.seq for m in store.before("lark:cli_x|c1", 4, 2, lambda m: m.seq != 2)] == [
            1,
            3,
        ]
        assert store.after("missing", 0, 5) == []
        assert store.before("lark:cli_x|c1", 3, 0) == []

        # 容量只淘汰已结算消息; pending 保留.
        await store.settle(first.key, ImIgnored())
        # 已满, 再放一条会先淘汰 m1.
        fourth = await store.put(draft(message_id="m4", text="第四", via="self"), "none")
        assert store.state(first.key) is None
        assert store.get("lark:cli_x|alias1") is None
        assert store.state(second.key) is not None
        assert fourth.seq == 4

        # 重放已存在 key 不会推进 seq.
        replay = await store.put(draft(message_id="m4", via="self"), "none")
        assert replay.seq == 4
        # own 消息重放为 pending 不提升.
        own = await store.put(draft(message_id="m4", via="self"), "pending")
        own_state = store.state(own.key)
        assert own_state is not None and own_state.dispatch == "none"
        # 非 own 的 none 记录重放为 pending 会提升.
        platform_only = await store.put(draft(message_id="m5"), "none")
        assert store.state(platform_only.key) is not None
        promoted = await store.put(draft(message_id="m5"), "pending")
        promoted_state = store.state(promoted.key)
        assert promoted_state is not None and promoted_state.dispatch == "pending"
        await store.settle(promoted.key, ImIgnored())

        pending = store.pending()
        assert {m.message.key for m in pending} == {"lark:cli_x|m3"}
        await store.settle(third.key, ImHandled(by="test"))
        assert store.recent(10)[0][0] == first.key
        assert store.recent(0) == []
        await store.settle(third.key, ImIgnored(reason="again"))
        assert len(store.recent(10)) == 4

        await store.touch_chat(draft().chat)
        await store.dispose()

    asyncio.run(scenario())


def test_store_persistence_retention_and_capacity(tmp_path: Path) -> None:
    clock = Clock()

    async def scenario() -> None:
        store = ImStore(tmp_path / "im", max_records=1, retention_ms=3_600_000, clock=clock)
        await store.start()
        message = await store.put(draft(message_id="m1"), "pending")
        await store.remember(
            "evt", StoredEvent(digest="d", message=message.key, received_at=clock())
        )
        with pytest.raises(ImError):
            await store.put(draft(message_id="m2"), "pending")
        await store.settle(message.key, ImIgnored(reason="x"))
        second = await store.put(draft(message_id="m2"), "none")
        assert second.seq == 2
        await store.remember("evt2", StoredEvent(digest="d2", received_at=clock()))
        clock.advance(3_600_001)
        pending = await store.put(draft(message_id="m3"), "pending")
        await store.sweep(clock() + 3_600_001)
        assert store.state(second.key) is None
        assert store.state(pending.key) is not None
        assert store.event("evt") is None
        await store.dispose()

        reloaded = ImStore(tmp_path / "im", max_records=10, retention_ms=3_600_000, clock=clock)
        await reloaded.start()
        assert reloaded.chat("lark:cli_x|c1") is not None
        assert reloaded.chat_seq("lark:cli_x|c1") == 3
        restored = reloaded.state(pending.key)
        assert restored is not None and restored.dispatch == "pending"
        assert reloaded.pending()[0].message.key == pending.key
        assert reloaded.all_chats()[0].key == "lark:cli_x|c1"
        # 重启后重放同一消息不再分配 seq.
        assert (await reloaded.put(draft(message_id="m3"), "pending")).seq == 3
        await reloaded.dispose()

    asyncio.run(scenario())


def test_store_input_bytes_and_corrupt_file(tmp_path: Path) -> None:
    assert input_bytes({"a": "中"}) == len('{"a":"中"}'.encode())
    path = tmp_path / "im" / "messages.json"
    path.parent.mkdir(parents=True)
    path.write_text("{bad", encoding="utf-8")

    async def scenario() -> None:
        store = ImStore(tmp_path / "im")
        with pytest.raises(ImError):
            await store.start()

    asyncio.run(scenario())


def test_store_loads_validation_shapes(tmp_path: Path) -> None:
    path = tmp_path / "messages.json"
    payload: dict[str, JsonValue] = {
        "version": 1,
        "chats": {
            "b|c": {
                "chat": {
                    "key": "b|c",
                    "bot": "b",
                    "ref": {"id": "c", "type": "direct"},
                    "source": "s",
                },
                "seq": 2,
            }
        },
        "messages": {},
        "events": {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")

    async def scenario() -> None:
        store = ImStore(tmp_path)
        await store.start()
        assert store.chat_seq("b|c") == 2
        await store.dispose()

    asyncio.run(scenario())
    bad = dict(payload)
    bad["chats"] = {"b|c": {"chat": {"key": "b|c"}, "seq": "x"}}
    path.write_text(json.dumps(bad), encoding="utf-8")

    async def bad_scenario() -> None:
        store = ImStore(tmp_path)
        with pytest.raises(ImError):
            await store.start()

    asyncio.run(bad_scenario())


def test_store_requires_open(tmp_path: Path) -> None:
    store = ImStore(tmp_path)
    with pytest.raises(ImError):
        asyncio.run(store.put(draft(), "pending"))
    with pytest.raises(ImError):
        asyncio.run(store.settle("k", ImIgnored()))
    with pytest.raises(ImError):
        asyncio.run(store.remember("k", StoredEvent(digest="d")))
    with pytest.raises(ImError):
        asyncio.run(store.sweep(0))
