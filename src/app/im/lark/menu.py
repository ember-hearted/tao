from __future__ import annotations

from dataclasses import replace
from typing import cast
from weakref import WeakKeyDictionary, WeakValueDictionary

from agent.general import GeneralAgent
from ai.message import JsonValue

from ..agent_runtime import format_message
from ..dispatcher import dispatcher_session_key
from ..host import ImHost
from ..intake import ImMessageEvent, ImNext
from ..model import ChatRef, ImHandled, ImMessage, ImOutcome, im_chat_key
from ..sources import admits_chat, allows
from .adapter import CardActionHandler, LarkAdapter
from .card import render_steer_card
from .decode import LarkCardAction
from .events import BOT_MENU_EVENT


def is_menu(content: JsonValue) -> bool:
    return isinstance(content, dict) and content.get("kind") == BOT_MENU_EVENT


class LarkMenu:
    def __init__(self, host: ImHost, bot: str, source_id: str, fallback: CardActionHandler) -> None:
        self.host = host
        self.bot = bot
        self.source_id = source_id
        self._fallback = fallback
        self.runtimes: WeakValueDictionary[str, GeneralAgent] = WeakValueDictionary()
        self._forms: WeakKeyDictionary[GeneralAgent, tuple[str, ImMessage]] = WeakKeyDictionary()

    def direct_chat(self, user: str) -> ChatRef | None:
        source = self.host.sources.get(self.source_id)
        if source is None or not source.writable or not allows(source.users, user):
            return None
        store = self.host.store
        matches: list[ChatRef] = []
        for chat in store.all_chats():
            if chat.bot != self.bot or chat.source != source.id or chat.ref.type != "direct":
                continue
            if not admits_chat(source, self.bot, chat.ref):
                continue
            recent = store.before(
                chat.key,
                store.chat_seq(chat.key) + 1,
                1,
                lambda m: m.via == "platform" and not m.sender.is_bot and not is_menu(m.content),
            )
            if recent and recent[0].sender.id == user:
                matches.append(chat.ref)
        return matches[0] if len(matches) == 1 else None

    def _active(self, chat_key: str) -> GeneralAgent | None:
        record = self.host.sessions.get(dispatcher_session_key(self.source_id, chat_key))
        runtime = self.runtimes.get(record.session_id) if record else None
        if runtime is None or runtime.aborted or not runtime.is_streaming:
            return None
        return runtime

    async def handle(
        self, adapter: LarkAdapter, event: ImMessageEvent, proceed: ImNext
    ) -> ImOutcome:
        message = event.message
        if not is_menu(message.content) or message.text != "/steer":
            return await proceed()
        chat = message.chat.ref.id
        runtime = self._active(message.chat.key)
        if runtime is None:
            await adapter.send_text(chat, "当前没有运行中的任务。请直接发送消息。")
        elif not adapter.config.callbacks:
            await adapter.send_text(chat, "插队需要开启 lark.callbacks。")
        else:
            sent = await adapter.send_card(chat, render_steer_card())
            self._forms[runtime] = (sent.id, message)
        return ImHandled(by="lark-menu")

    async def on_card_action(self, action: LarkCardAction) -> dict[str, JsonValue]:
        if action.value != {"action": "tao_steer"}:
            return await self._fallback(action)
        runtime = self._active(im_chat_key(self.bot, action.chat_id)) if action.chat_id else None
        form = self._forms.get(runtime) if runtime is not None else None
        if runtime is None or not form or form[0] != action.message_id:
            return {"toast": {"type": "warning", "content": "插队卡片已失效。"}}
        message = form[1]
        if (
            action.user_id != message.sender.id
            or self.direct_chat(message.sender.id) != message.chat.ref
        ):
            return {"toast": {"type": "warning", "content": "仅发起人可在原私聊提交。"}}
        values = action.form_value
        text = (
            cast(dict[str, JsonValue], values).get("message") if isinstance(values, dict) else None
        )
        if not isinstance(text, str) or not text.strip():
            return {"toast": {"type": "warning", "content": "请输入插队内容。"}}
        prompt = format_message(replace(message, text=text.strip()))
        if len(prompt.encode()) > self.host.config.max_input_bytes:
            return {"toast": {"type": "warning", "content": "插队内容过长。"}}
        del self._forms[runtime]
        await runtime.steer(prompt)
        return {"toast": {"type": "success", "content": "已插队。当前请求或工具批次结束后处理。"}}
