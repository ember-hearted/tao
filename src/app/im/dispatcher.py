"""把 source.dispatch 接纳的 addressed 消息送入单会话 dispatcher."""

from __future__ import annotations

from .intake import ImMessageEvent, ImNext
from .model import (
    ImComposition,
    ImDelivery,
    ImHandled,
    ImOutcome,
    ImSessionSpec,
    ImSourceConfig,
)
from .sessions import ImSessionHost


def dispatcher_session_key(source_id: str) -> str:
    return f"im:dispatcher:{source_id}"


class ImDispatcher:
    def __init__(self, sessions: ImSessionHost) -> None:
        self._sessions = sessions

    async def handle(self, event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
        dispatch = event.source.dispatch
        if dispatch is None or not event.message.addressed:
            return await proceed()
        key = dispatcher_session_key(event.source.id)
        composition = ImComposition(
            agent_preset=dispatch.agent_preset,
            cwd=dispatch.cwd,
            provider=dispatch.provider,
            model=dispatch.model,
            restrict=dispatch.restrict,
        )
        existing = self._sessions.get(key)
        if existing is not None and (
            existing.composition != composition or existing.output != dispatch.output
        ):
            await self._sessions.reset(
                key,
                "dispatcher:composition",
                expected_generation=existing.generation,
            )
            existing = self._sessions.get(key)
        chat = (
            existing.chat
            if existing is not None and existing.chat is not None
            else event.message.chat.key
        )
        record = await self._sessions.ensure(
            ImSessionSpec(
                key=key,
                owner="dispatcher",
                composition=composition,
                chat=chat,
                output=dispatch.output,
                meta={
                    "prompt": dispatch.prompt,
                    "source": event.source.id,
                },
            )
        )
        header = _chat_header(event.source, event.message.chat.key, event.message.chat.ref.type)
        await self._sessions.deliver(
            record.session_id,
            ImDelivery(
                id=event.message.key,
                mode=dispatch.delivery,
                messages=(event.message,),
                header=header,
            ),
        )
        return ImHandled(by="dispatcher", sessions=(record.session_id,))


def _chat_header(source: ImSourceConfig, chat_key: str, chat_type: str) -> str:
    return f'<im-chat key="{chat_key}" source="{source.id}" type="{chat_type}" />'


__all__ = ("ImDispatcher", "dispatcher_session_key")
