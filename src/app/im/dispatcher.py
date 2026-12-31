"""按来源和聊天隔离 source.dispatch 接纳的消息."""

from __future__ import annotations

from urllib.parse import quote

from .intake import ImMessageEvent, ImNext
from .model import (
    ImComposition,
    ImDelivery,
    ImHandled,
    ImOutcome,
    ImSessionRecord,
    ImSessionSpec,
    ImSourceConfig,
    ImSourceDispatch,
)
from .sessions import ImSessionHost
from .sources import ImSourceRegistry, admits_chat, allows


def dispatcher_session_key(source_id: str, chat_key: str) -> str:
    # 独立前缀避免恢复旧版跨聊天的共享历史。编码两段以保留键的唯一性。
    return f"im:chat:{quote(source_id, safe='')}:{quote(chat_key, safe='')}"


def _composition(dispatch: ImSourceDispatch) -> ImComposition:
    return ImComposition(
        agent_preset=dispatch.agent_preset,
        cwd=dispatch.cwd,
        provider=dispatch.provider,
        model=dispatch.model,
        restrict=dispatch.restrict,
    )


def allows_delivery(
    sources: ImSourceRegistry, record: ImSessionRecord, delivery: ImDelivery
) -> bool:
    if record.owner != "dispatcher":
        return True
    # 重启时配置可能已更改。旧版共享历史也不能进入按聊天隔离的运行时。
    source_id = (record.meta or {}).get("source")
    if not isinstance(source_id, str) or not record.chat:
        return False
    source = sources.get(source_id)
    if source is None or source.dispatch is None:
        return False
    dispatch = source.dispatch
    if (
        record.key != dispatcher_session_key(source_id, record.chat)
        or record.composition != _composition(dispatch)
        or record.output != dispatch.output
        or (record.meta or {}).get("prompt") != dispatch.prompt
    ):
        return False
    messages = delivery.messages
    if delivery.trigger is not None:
        messages = (*messages, delivery.trigger)
    return bool(messages) and all(
        message.chat.key == record.chat
        and message.chat.source == source_id
        and admits_chat(source, message.chat.bot, message.chat.ref)
        and allows(source.users, message.sender.id)
        for message in messages
    )


class ImDispatcher:
    def __init__(self, sessions: ImSessionHost) -> None:
        self._sessions = sessions

    async def handle(self, event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
        dispatch = event.source.dispatch
        if dispatch is None or not event.message.addressed:
            return await proceed()
        key = dispatcher_session_key(event.source.id, event.message.chat.key)
        composition = _composition(dispatch)
        existing = self._sessions.get(key)
        if existing is not None and (
            existing.composition != composition or existing.output != dispatch.output
        ):
            await self._sessions.reset(
                key,
                "dispatcher:composition",
                expected_generation=existing.generation,
            )
        record = await self._sessions.ensure(
            ImSessionSpec(
                key=key,
                owner="dispatcher",
                composition=composition,
                chat=event.message.chat.key,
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


__all__ = ("ImDispatcher", "allows_delivery", "dispatcher_session_key")
