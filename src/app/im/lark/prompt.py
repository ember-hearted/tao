"""把 IM 交互提示发到 Lark 聊天."""

from __future__ import annotations

from typing import Protocol

from ai.message import JsonValue

from ..interaction import PromptChoice, PromptUpdate
from ..model import split_key
from .adapter import LarkSentMessage
from .card import render_prompt_card


class LarkPromptAdapter(Protocol):
    async def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> LarkSentMessage: ...

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, JsonValue],
        *,
        reply_to: str | None = None,
    ) -> LarkSentMessage: ...

    async def patch_card(self, message_id: str, card: dict[str, JsonValue]) -> None: ...


class LarkPromptTransport:
    def __init__(self, adapter: LarkPromptAdapter | None = None) -> None:
        self.adapter = adapter

    async def send_prompt(
        self,
        chat_key: str,
        reply_to: str | None,
        text: str,
        choices: tuple[PromptChoice, ...],
        request_id: str,
        *,
        allow_skip: bool,
    ) -> PromptUpdate | None:
        adapter = self.adapter
        if adapter is None:
            raise RuntimeError("Lark prompt transport has no adapter")
        _, chat_id = split_key(chat_key)
        reply_id = None if reply_to is None else split_key(reply_to)[1]
        if not choices:
            await adapter.send_text(
                chat_id,
                f"{text}\n\n请直接回复本条消息作答, 或发送 /skip 跳过。",
                reply_to=reply_id,
            )
            return None
        card = render_prompt_card(
            text,
            [(choice.value, choice.label, choice.recommended) for choice in choices],
            request_id,
            allow_skip=allow_skip,
        )
        sent = await adapter.send_card(chat_id, card, reply_to=reply_id)

        async def update(receipt: dict[str, JsonValue]) -> None:
            await adapter.patch_card(sent.id, receipt)

        return PromptUpdate(sent.id, update)


__all__ = ("LarkPromptAdapter", "LarkPromptTransport")
