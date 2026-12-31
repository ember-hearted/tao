"""IM 审批/提问通道与卡片按钮测试."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from typing import cast

import pytest

from agent.ask_user import Question
from agent.permissions import ConfirmationUnavailable
from ai.message import JsonValue
from app.im import (
    ChatRef,
    ImChat,
    ImCommand,
    ImHandled,
    ImIgnored,
    ImMessage,
    ImMessageEvent,
    ImOutcome,
    ImSourceConfig,
    ImUser,
    im_message_key,
)
from app.im.interaction import ImInteraction, PromptChoice
from app.im.lark.adapter import LarkSentMessage
from app.im.lark.card import render_prompt_card
from app.im.lark.decode import LarkCardAction
from app.im.lark.prompt import LarkPromptTransport
from app.im.model import ChatType, ImMentions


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


def event(
    text: str,
    *,
    chat_id: str = "c1",
    chat_type: str = "direct",
    sender: str = "ou_1",
    mentioned: bool = True,
) -> ImMessageEvent:
    command = None
    if text.startswith("/"):
        name = text[1:].split(maxsplit=1)[0] if len(text) > 1 else ""
        if name:
            command = ImCommand(
                name=name,
                raw_input=text[1 + len(name) :].lstrip(),
            )
    message = ImMessage(
        key=im_message_key("lark:cli_a", "om_1"),
        seq=1,
        chat=ImChat(
            key=f"lark:cli_a|{chat_id}",
            bot="lark:cli_a",
            ref=ChatRef(id=chat_id, type=cast(ChatType, chat_type)),
            source="s1",
        ),
        sender=ImUser(id=sender),
        text=text,
        time=10,
        via="platform",
        mentions=ImMentions(self_=mentioned),
        addressed=chat_type == "direct" or mentioned,
        command=command,
        content=None,
    )
    return ImMessageEvent(
        message=message,
        source=ImSourceConfig(id="s1", bot="lark:cli_a", users=("ou_1",)),
    )


async def proceed() -> ImOutcome:
    return ImIgnored(reason="passed")


async def wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.005)


def action(value: JsonValue, *, chat_id: str = "c1", event_id: str = "card_ev") -> LarkCardAction:
    return LarkCardAction(
        event_id=event_id,
        chat_id=chat_id,
        message_id="om_card",
        user_id="ou_1",
        tag="button",
        value=value,
        form_value=None,
        option=None,
        options=(),
        checked=None,
        raw={},
    )


def choice_action(request_id: str, value: str | None, *, chat_id: str = "c1") -> LarkCardAction:
    data = json.dumps({"request_id": request_id, "value": value})
    return action(
        {"v4": {"id": "im_choice", "data": data}},
        chat_id=chat_id,
    )


def assert_toast(result: dict[str, JsonValue], kind: str) -> None:
    toast = cast(dict[str, JsonValue], result["toast"])
    assert toast["type"] == kind


def test_render_prompt_card_buttons_and_skip() -> None:
    card = render_prompt_card(
        "选择 <一项> & 继续",
        [("A", "选项 A", True), ("B", "选项 B", False)],
        "req-1",
        allow_skip=True,
        title="提问",
        template="blue",
    )
    assert card["schema"] == "2.0"
    assert card["config"] == {"update_multi": True}
    header = cast(dict[str, JsonValue], card["header"])
    assert header["title"] == {"tag": "plain_text", "content": "提问"}
    assert header["template"] == "blue"
    body = cast(dict[str, JsonValue], card["body"])
    elements = cast(list[JsonValue], body["elements"])
    markdown = cast(dict[str, JsonValue], elements[0])
    content = cast(str, markdown["content"])
    assert "选择 &#60;一项> &#38; 继续" in content
    assert "/skip" in content
    buttons = cast(list[dict[str, JsonValue]], elements[1:])
    assert len(buttons) == 3
    assert all(b["tag"] == "button" and b["width"] == "fill" for b in buttons)
    first_button = buttons[0]
    assert first_button["type"] == "primary"
    assert first_button["text"] == {"tag": "plain_text", "content": "选项 A"}
    behaviors = cast(list[JsonValue], first_button["behaviors"])
    value = cast(dict[str, JsonValue], cast(dict[str, JsonValue], behaviors[0])["value"])
    v4 = cast(dict[str, JsonValue], value["v4"])
    assert v4["id"] == "im_choice"
    data = json.loads(cast(str, v4["data"]))
    assert data == {"request_id": "req-1", "value": "A"}
    skip_button = buttons[-1]
    skip_behaviors = cast(list[JsonValue], skip_button["behaviors"])
    skip_value = cast(
        dict[str, JsonValue],
        cast(dict[str, JsonValue], skip_behaviors[0])["value"],
    )
    skip_data = json.loads(cast(str, cast(dict[str, JsonValue], skip_value["v4"])["data"]))
    assert skip_data == {"request_id": "req-1", "value": None}

    no_title = render_prompt_card("x", [], "r")
    assert "header" not in no_title
    no_title_elements = cast(
        list[JsonValue],
        cast(dict[str, JsonValue], no_title["body"])["elements"],
    )
    assert len(no_title_elements) == 1


def test_four_long_options_keep_full_labels_and_separate_buttons() -> None:
    labels = [f"方案 <{n}> " + "同样的前缀" * 8 + str(n) for n in range(4)]
    choices = [(label, label, i == 3) for i, label in enumerate(labels)]
    card = render_prompt_card("选一个", choices, "req", allow_skip=True)
    body = cast(dict[str, JsonValue], card["body"])
    elements = cast(list[dict[str, JsonValue]], body["elements"])
    buttons = [e for e in elements if e["tag"] == "button"]
    assert len(buttons) == 5
    assert all(b["width"] == "fill" for b in buttons)
    for i, label in enumerate(labels):
        assert label.replace("<", "&#60;") in str(elements[0]["content"])
        assert buttons[i]["text"] == {"tag": "plain_text", "content": f"选择 {i + 1}"}
    assert buttons[3]["type"] == "primary"
    assert buttons[4]["text"] == {"tag": "plain_text", "content": "跳过"}


def test_ask_user_options_cards_text_and_skip() -> None:
    async def scenario() -> None:
        transport = FakeTransport()
        interaction = ImInteraction(transport)
        assert interaction.enabled
        with pytest.raises(ConfirmationUnavailable):
            await interaction.ask_user(Question("无上下文"))

        token = interaction.bind("lark:cli_a|c1", "lark:cli_a|om_1", user_id="ou_1")
        try:
            task = asyncio.create_task(
                interaction.ask_user(
                    Question(
                        text="选哪个",
                        options=("A", "B"),
                        recommended="A",
                    )
                )
            )
            await wait_until(lambda: bool(transport.prompts))
            chat_key, reply_to, text, choices, request_id, allow_skip = transport.prompts[-1]
            assert chat_key == "lark:cli_a|c1"
            assert reply_to == "lark:cli_a|om_1"
            assert text == "选哪个"
            assert [(c.value, c.label, c.recommended) for c in choices] == [
                ("A", "A", True),
                ("B", "B", False),
            ]
            assert request_id and allow_skip is True
            result = await interaction.on_message(event("1"), proceed)
            assert result == ImHandled(by="im-interaction")
            assert await task == "A"

            # 标签匹配与自定义文本.
            task = asyncio.create_task(
                interaction.ask_user(Question(text="选哪个", options=("A", "B"), recommended="B"))
            )
            await wait_until(lambda: len(transport.prompts) == 2)
            await interaction.on_message(event("a"), proceed)
            assert await task == "A"

            task = asyncio.create_task(
                interaction.ask_user(Question(text="选哪个", options=("A", "B"), recommended="B"))
            )
            await wait_until(lambda: len(transport.prompts) == 3)
            await interaction.on_message(event("其他答案"), proceed)
            assert await task == "其他答案"

            task = asyncio.create_task(
                interaction.ask_user(Question(text="选哪个", options=("A", "B"), recommended="B"))
            )
            await wait_until(lambda: len(transport.prompts) == 4)
            await interaction.on_message(event("/skip"), proceed)
            assert await task is None

            # 无选项问题走文本回答.
            task = asyncio.create_task(interaction.ask_user(Question("问题")))
            await wait_until(lambda: len(transport.prompts) == 5)
            assert transport.prompts[-1][3] == ()
            assert transport.prompts[-1][5] is False
            await interaction.on_message(event("文本答案"), proceed)
            assert await task == "文本答案"

            # 不能同时挂两个等待.
            held = asyncio.create_task(
                interaction.ask_user(Question("第一问", options=("A", "B"), recommended="A"))
            )
            await wait_until(lambda: len(transport.prompts) == 6)
            with pytest.raises(ConfirmationUnavailable):
                await interaction.ask_user(Question("第二问"))
            # 非 addressed 消息与 stop/new 继续向下传.
            assert await interaction.on_message(
                event("第一问", chat_type="group", mentioned=False),
                proceed,
            ) == ImIgnored(reason="passed")
            assert await interaction.on_message(event("/stop"), proceed) == ImIgnored(
                reason="passed"
            )
            await interaction.on_message(event("/skip"), proceed)
            assert await held is None
            interaction.reset(token)
        finally:
            interaction.cancel_all()

    asyncio.run(scenario())


def test_confirm_text_and_cancel() -> None:
    async def scenario() -> None:
        transport = FakeTransport()
        interaction = ImInteraction(transport)
        token = interaction.bind("lark:cli_a|c1", None, user_id="ou_1")
        try:
            task = asyncio.create_task(interaction.confirm("bash", {"command": "ls"}))
            await wait_until(lambda: bool(transport.prompts))
            _, _, text, choices, _, allow_skip = transport.prompts[-1]
            assert "bash" in text and '"ls"' in text
            assert [(c.value, c.label) for c in choices] == [
                ("allow", "允许"),
                ("deny", "拒绝"),
            ]
            assert allow_skip is False
            await interaction.on_message(event(" YES "), proceed)
            assert await task is True

            task = asyncio.create_task(interaction.confirm("bash", {}))
            await wait_until(lambda: len(transport.prompts) == 2)
            await interaction.on_message(event("拒绝"), proceed)
            assert await task is False

            task = asyncio.create_task(interaction.confirm("bash", {}))
            await wait_until(lambda: len(transport.prompts) == 3)
            await interaction.on_message(event("随便写"), proceed)
            assert await task is False

            task = asyncio.create_task(interaction.confirm("bash", {}))
            await wait_until(lambda: len(transport.prompts) == 4)
            interaction.cancel_chat("lark:cli_a|c1")
            assert await task is False
            assert interaction._by_chat == {}

            task = asyncio.create_task(interaction.confirm("bash", {}))
            await wait_until(lambda: len(transport.prompts) == 5)
            interaction.cancel_all()
            assert await task is False
        finally:
            interaction.reset(token)

    asyncio.run(scenario())


def test_card_actions_resolve_and_validate() -> None:
    async def scenario() -> None:
        transport = FakeTransport()
        interaction = ImInteraction(transport)
        token = interaction.bind("lark:cli_a|c1", "lark:cli_a|om_1", user_id="ou_1")
        try:
            task = asyncio.create_task(
                interaction.ask_user(Question(text="选", options=("A", "B"), recommended="A"))
            )
            await wait_until(lambda: bool(transport.prompts))
            request_id = transport.prompts[-1][4]
            wrong_chat = await interaction.on_card_action(
                choice_action(request_id, "B", chat_id="c2")
            )
            assert_toast(wrong_chat, "warning")
            assert not task.done()
            expired = await interaction.on_card_action(choice_action("missing", "B"))
            assert_toast(expired, "warning")
            malformed = await interaction.on_card_action(action("bad"))
            assert_toast(malformed, "warning")
            bad_id = await interaction.on_card_action(action({"v4": {"id": "other", "data": "{}"}}))
            assert_toast(bad_id, "warning")
            bad_json = await interaction.on_card_action(
                action({"v4": {"id": "im_choice", "data": "{bad"}})
            )
            assert_toast(bad_json, "warning")
            non_str = await interaction.on_card_action(
                action({"v4": {"id": "im_choice", "data": '{"request_id":"x","value":1}'}})
            )
            assert_toast(non_str, "warning")
            unknown_choice = await interaction.on_card_action(choice_action(request_id, "C"))
            assert_toast(unknown_choice, "warning")
            assert "card" not in unknown_choice
            ok = await interaction.on_card_action(choice_action(request_id, "B"))
            assert_toast(ok, "info")
            receipt = cast(dict[str, JsonValue], ok["card"])
            assert receipt["type"] == "raw"
            assert_receipt(receipt["data"], "已回答", "B")
            assert await task == "B"
            again = await interaction.on_card_action(choice_action(request_id, "B"))
            assert_toast(again, "warning")
            assert "card" not in again

            task = asyncio.create_task(
                interaction.ask_user(Question(text="选", options=("A", "B"), recommended="A"))
            )
            await wait_until(lambda: len(transport.prompts) == 2)
            request_id = transport.prompts[-1][4]
            skipped = await interaction.on_card_action(choice_action(request_id, None))
            assert_toast(skipped, "info")
            assert_receipt(skipped["card"], "已跳过")
            assert await task is None

            task = asyncio.create_task(interaction.confirm("bash", {"x": 1}))
            await wait_until(lambda: len(transport.prompts) == 3)
            request_id = transport.prompts[-1][4]
            unknown = await interaction.on_card_action(choice_action(request_id, "wat"))
            assert_toast(unknown, "warning")
            allowed = await interaction.on_card_action(choice_action(request_id, "allow"))
            assert_toast(allowed, "info")
            assert_receipt(allowed["card"], "已允许")
            assert await task is True

            # question 不允许 skip 时 value=None 被拒绝.
            task = asyncio.create_task(interaction.ask_user(Question("无选项")))
            await wait_until(lambda: len(transport.prompts) == 4)
            request_id = transport.prompts[-1][4]
            denied = await interaction.on_card_action(choice_action(request_id, None))
            assert_toast(denied, "warning")
            assert not task.done()
            accepted = await interaction.on_card_action(choice_action(request_id, "A"))
            assert_toast(accepted, "info")
            assert await task == "A"
        finally:
            interaction.reset(token)

    asyncio.run(scenario())


def test_thread_approval_requires_initiator_and_chat() -> None:
    async def scenario() -> None:
        transport = FakeTransport()
        users = ("ou_1", "ou_2")
        interaction = ImInteraction(transport, users=users)
        token = interaction.bind("lark:cli_a|c1#root", None, user_id="ou_1")
        try:
            task = asyncio.create_task(interaction.confirm("bash", {}))
            await wait_until(lambda: bool(transport.prompts))
            request_id = transport.prompts[-1][4]
            valid = choice_action(request_id, "allow")
            for invalid in (
                replace(valid, user_id=None),
                replace(valid, user_id="ou_outside"),
                replace(valid, user_id="ou_2"),
                replace(valid, chat_id=None),
                replace(valid, chat_id="c2"),
            ):
                assert_toast(await interaction.on_card_action(invalid), "warning")
            outsider = event("允许", chat_id="c1#root", chat_type="thread", sender="ou_outside")
            assert await interaction.on_message(outsider, proceed) == ImIgnored(
                reason="IM 回答者未获授权"
            )
            for text in ("允许", "/skip"):
                other = event(text, chat_id="c1#root", chat_type="thread", sender="ou_2")
                other = replace(other, source=replace(other.source, users=users))
                assert await interaction.on_message(other, proceed) == ImIgnored(reason="passed")
            wrong_thread = event("允许", chat_id="c1#other", chat_type="thread")
            assert await interaction.on_message(wrong_thread, proceed) == ImIgnored(reason="passed")
            assert_toast(await interaction.on_card_action(valid), "info")
            assert await task is True
        finally:
            interaction.cancel_all()
            interaction.reset(token)

    asyncio.run(scenario())


def test_prompt_requires_allowed_initiator() -> None:
    async def scenario() -> None:
        transport = FakeTransport()
        for users, user_id, chat in (
            ((), "", "c1"),
            (("ou_1",), "ou_outside", "c1"),
            (("ou_1",), "ou_1", ""),
        ):
            interaction = ImInteraction(transport, users=users)
            token = interaction.bind(f"lark:cli_a|{chat}", None, user_id=user_id)
            try:
                with pytest.raises(ConfirmationUnavailable):
                    await asyncio.wait_for(interaction.ask_user(Question("问题")), timeout=1)
            finally:
                interaction.reset(token)
        assert transport.prompts == []

    asyncio.run(scenario())


class PromptAdapter:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str, str | None]] = []
        self.cards: list[tuple[str, dict[str, JsonValue], str | None]] = []
        self.patches: list[tuple[str, dict[str, JsonValue]]] = []

    async def patch_card(self, message_id: str, card: dict[str, JsonValue]) -> None:
        self.patches.append((message_id, card))

    async def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> LarkSentMessage:
        self.texts.append((chat_id, text, reply_to))
        return LarkSentMessage(id="om", chat_id=chat_id, time=0, raw={})

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, JsonValue],
        *,
        reply_to: str | None = None,
    ) -> LarkSentMessage:
        self.cards.append((chat_id, card, reply_to))
        return LarkSentMessage(id="om_card", chat_id=chat_id, time=0, raw={})


def assert_receipt(card: JsonValue, *expected: str) -> None:
    raw = json.dumps(card, ensure_ascii=False)
    assert all(text in raw for text in expected)
    assert '"button"' not in raw and "behaviors" not in raw and "request_id" not in raw


def test_text_answer_and_cancellation_replace_original_prompt() -> None:
    async def scenario() -> None:
        adapter = PromptAdapter()
        interaction = ImInteraction(LarkPromptTransport(adapter))
        token = interaction.bind("lark:cli_a|c1", None, user_id="ou_1")
        question = Question("请选择", options=("甲", "乙"), recommended="甲")
        try:
            task = asyncio.create_task(interaction.ask_user(question))
            await wait_until(lambda: bool(adapter.cards))
            await interaction.on_message(event("2"), proceed)
            assert await task == "乙"
            assert adapter.patches[0][0] == "om_card"
            assert_receipt(adapter.patches[0][1], "请选择", "已回答", "乙")

            task = asyncio.create_task(interaction.ask_user(question))
            await wait_until(lambda: len(adapter.cards) == 2)
            interaction.cancel_chat("lark:cli_a|c1")
            assert await task is None
            assert_receipt(adapter.patches[1][1], "已失效")

            task = asyncio.create_task(interaction.ask_user(question))
            await wait_until(lambda: len(adapter.cards) == 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert_receipt(adapter.patches[2][1], "已失效")
        finally:
            interaction.reset(token)

    asyncio.run(scenario())


def test_button_replaces_card_once_and_failed_text_patch_does_not_lose_answer() -> None:
    class FailingAdapter(PromptAdapter):
        async def patch_card(self, message_id: str, card: dict[str, JsonValue]) -> None:
            await super().patch_card(message_id, card)
            raise OSError("offline")

    async def scenario() -> None:
        adapter = FailingAdapter()
        interaction = ImInteraction(LarkPromptTransport(adapter))
        token = interaction.bind("lark:cli_a|c1", None, user_id="ou_1")
        long_option = "很长的选项" * 8
        question = Question("请选择", options=("甲", long_option), recommended="甲")
        try:
            task = asyncio.create_task(interaction.ask_user(question))
            await wait_until(lambda: bool(adapter.cards))
            body = cast(dict[str, JsonValue], adapter.cards[0][1]["body"])
            elements = cast(list[dict[str, JsonValue]], body["elements"])
            behaviors = cast(list[dict[str, JsonValue]], elements[2]["behaviors"])
            click = action(behaviors[0]["value"])
            first = await interaction.on_card_action(click)
            repeat = await interaction.on_card_action(click)
            assert_receipt(first["card"], "已回答", long_option)
            assert_toast(repeat, "warning")
            assert "card" not in repeat
            assert await task == long_option
            assert adapter.patches == []

            task = asyncio.create_task(interaction.ask_user(question))
            await wait_until(lambda: len(adapter.cards) == 2)
            await interaction.on_message(event("自定义回复"), proceed)
            assert await task == "自定义回复"
            assert len(adapter.patches) == 1
            assert_receipt(adapter.patches[0][1], "已回答")
            assert "自定义回复" not in str(adapter.patches[0][1])
        finally:
            interaction.reset(token)

    asyncio.run(scenario())


def test_lark_prompt_transport_sends_card_or_text() -> None:
    async def scenario() -> None:
        adapter = PromptAdapter()
        transport = LarkPromptTransport(adapter)
        choices = (PromptChoice("A", "A", True), PromptChoice("B", "B", False))
        await transport.send_prompt(
            "lark:cli_a|oc_1",
            "lark:cli_a|om_1",
            "选一个",
            choices,
            "req-1",
            allow_skip=True,
        )
        assert adapter.texts == []
        assert len(adapter.cards) == 1
        chat_id, card, reply_to = adapter.cards[0]
        assert chat_id == "oc_1"
        assert reply_to == "om_1"
        body = cast(dict[str, JsonValue], card["body"])
        elements = cast(list[JsonValue], body["elements"])
        assert len(elements) == 4

        await transport.send_prompt(
            "lark:cli_a|oc_1",
            None,
            "直接问",
            (),
            "req-2",
            allow_skip=True,
        )
        assert len(adapter.texts) == 1
        chat_id, text, reply_to = adapter.texts[0]
        assert chat_id == "oc_1"
        assert reply_to is None
        assert "直接问" in text and "/skip" in text

        empty = LarkPromptTransport(None)
        with pytest.raises(RuntimeError):
            await empty.send_prompt("b|c", None, "x", (), "r", allow_skip=False)

    asyncio.run(scenario())
