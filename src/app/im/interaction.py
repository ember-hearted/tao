"""IM 内的 ask_user 与工具审批通道."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from agent.ask_user import Question
from agent.permissions import ConfirmationUnavailable
from ai.message import JsonValue

from .intake import ImMessageEvent, ImNext
from .lark.card import render_prompt_receipt
from .lark.decode import LarkCardAction
from .model import ImHandled, ImIgnored, ImOutcome, split_key
from .sources import allows

type PendingKind = Literal["question", "approval"]


@dataclass(frozen=True, slots=True)
class PromptUpdate:
    message_id: str
    update: Callable[[dict[str, JsonValue]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PromptChoice:
    value: str | None
    label: str
    recommended: bool = False


class PromptTransport(Protocol):
    async def send_prompt(
        self,
        chat_key: str,
        reply_to: str | None,
        text: str,
        choices: tuple[PromptChoice, ...],
        request_id: str,
        *,
        allow_skip: bool,
    ) -> PromptUpdate | None: ...


@dataclass(frozen=True, slots=True)
class InteractionContext:
    chat_key: str
    user_id: str
    reply_to: str | None


@dataclass(slots=True)
class _Pending:
    request_id: str
    chat_key: str
    user_id: str
    kind: PendingKind
    text: str
    choices: tuple[PromptChoice, ...]
    future: asyncio.Future[str | None]
    allow_skip: bool
    resolution: Literal["card", "message", "cancelled"] | None = None
    sent: PromptUpdate | None = None

    def receipt(self) -> dict[str, JsonValue]:
        if self.resolution == "cancelled" or self.future.cancelled():
            return render_prompt_receipt(self.text, "已失效")
        answer = self.future.result()
        if self.kind == "approval":
            status = "已允许" if answer == "allow" else "已拒绝"
        elif answer is None:
            status = "已跳过"
        elif any(choice.value == answer for choice in self.choices):
            status = f"已回答 · {answer}"
        else:
            status = "已回答"
        return render_prompt_receipt(self.text, status)


_current: contextvars.ContextVar[InteractionContext | None] = contextvars.ContextVar(
    "tao_im_interaction_context",
    default=None,
)

_YES = frozenset({"y", "yes", "allow", "ok", "allow_once", "允许", "同意", "是"})
_NO = frozenset({"n", "no", "deny", "deny_all", "拒绝", "否", "不同意"})


class ImInteraction:
    def __init__(self, transport: PromptTransport, *, users: tuple[str, ...] = ()) -> None:
        self._users = users
        self._transport = transport
        self._by_chat: dict[str, _Pending] = {}
        self._by_id: dict[str, _Pending] = {}

    def set_users(self, users: tuple[str, ...]) -> None:
        self._users = users

    @property
    def enabled(self) -> bool:
        return True

    def bind(
        self, chat_key: str, reply_to: str | None, *, user_id: str
    ) -> contextvars.Token[InteractionContext | None]:
        return _current.set(
            InteractionContext(chat_key=chat_key, reply_to=reply_to, user_id=user_id)
        )

    def reset(self, token: contextvars.Token[InteractionContext | None]) -> None:
        _current.reset(token)

    async def ask_user(self, question: Question) -> str | None:
        choices = tuple(
            PromptChoice(
                value=option,
                label=option,
                recommended=option == question.recommended,
            )
            for option in question.options
        )
        return await self._request(
            "question",
            question.text,
            choices,
            allow_skip=bool(question.options),
        )

    async def confirm(self, name: str, args: dict[str, JsonValue]) -> bool:
        text = f"工具 {name} 请求执行\n{json.dumps(args, ensure_ascii=False, indent=2)}"
        choices = (
            PromptChoice(value="allow", label="允许"),
            PromptChoice(value="deny", label="拒绝"),
        )
        answer = await self._request(
            "approval",
            text,
            choices,
            allow_skip=False,
        )
        return answer == "allow"

    async def _request(
        self,
        kind: PendingKind,
        text: str,
        choices: tuple[PromptChoice, ...],
        *,
        allow_skip: bool,
    ) -> str | None:
        context = _current.get()
        if context is None:
            raise ConfirmationUnavailable("当前 IM 会话没有交互上下文")
        _, chat_id = split_key(context.chat_key)
        if not chat_id.strip():
            raise ConfirmationUnavailable("无法确认 IM 请求所在聊天")
        if not context.user_id.strip() or not allows(self._users, context.user_id):
            raise ConfirmationUnavailable("无法确认 IM 请求发起人身份")
        existing = self._by_chat.get(context.chat_key)
        if existing is not None and not existing.future.done():
            raise ConfirmationUnavailable("已有等待回答的请求")
        request_id = secrets.token_urlsafe(12)
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        pending = _Pending(
            request_id=request_id,
            chat_key=context.chat_key,
            user_id=context.user_id,
            kind=kind,
            text=text,
            choices=choices,
            future=future,
            allow_skip=allow_skip,
        )
        self._by_chat[context.chat_key] = pending
        self._by_id[request_id] = pending
        try:
            pending.sent = await self._transport.send_prompt(
                context.chat_key,
                context.reply_to,
                text,
                choices,
                request_id,
                allow_skip=allow_skip,
            )
            return await future
        finally:
            self._forget(pending)
            if pending.sent is not None and pending.resolution != "card":
                try:
                    async with asyncio.timeout(2):
                        await pending.sent.update(pending.receipt())
                except Exception:
                    logging.getLogger(__name__).warning("IM 提问卡片更新失败", exc_info=True)

    def _forget(self, pending: _Pending) -> None:
        if self._by_chat.get(pending.chat_key) is pending:
            self._by_chat.pop(pending.chat_key, None)
        if self._by_id.get(pending.request_id) is pending:
            self._by_id.pop(pending.request_id, None)

    def _resolve(
        self,
        pending: _Pending,
        value: str | None,
        resolution: Literal["card", "message", "cancelled"] = "message",
    ) -> None:
        self._forget(pending)
        pending.resolution = resolution
        if not pending.future.done():
            pending.future.set_result(value)

    def cancel_chat(self, chat_key: str) -> None:
        pending = self._by_chat.get(chat_key)
        if pending is not None:
            self._resolve(pending, None, "cancelled")

    def cancel_all(self) -> None:
        for chat_key in list(self._by_chat):
            self.cancel_chat(chat_key)

    async def on_message(self, event: ImMessageEvent, proceed: ImNext) -> ImOutcome:
        if not event.message.addressed:
            return await proceed()
        chat_key = event.message.chat.key
        pending = self._by_chat.get(chat_key)
        if pending is None or pending.future.done():
            return await proceed()
        sender = event.message.sender.id
        if not sender.strip() or not allows(event.source.users, sender):
            return ImIgnored(reason="IM 回答者未获授权")
        if sender != pending.user_id:
            return await proceed()
        command = event.message.command
        if command is not None and command.name in ("stop", "new"):
            return await proceed()
        text = event.message.text.strip()
        if command is not None and command.name == "skip":
            self._resolve(pending, None)
            return ImHandled(by="im-interaction")
        if pending.kind == "approval":
            normalized = text.casefold()
            if normalized in _YES:
                answer: str | None = "allow"
            elif normalized in _NO:
                answer = "deny"
            else:
                answer = "deny"
        else:
            answer = self._question_answer(pending, text)
        self._resolve(pending, answer)
        return ImHandled(by="im-interaction")

    @staticmethod
    def _question_answer(pending: _Pending, text: str) -> str | None:
        if not pending.choices:
            return text
        for choice in pending.choices:
            if text == choice.label or text.casefold() == choice.label.casefold():
                return choice.value
        if text.isdigit():
            index = int(text) - 1
            if 0 <= index < len(pending.choices):
                return pending.choices[index].value
        return text

    async def on_card_action(self, action: LarkCardAction) -> dict[str, JsonValue]:
        data = self._choice_data(action)
        if data is None:
            return _toast("warning", "该操作无法识别")
        request_id, value = data
        pending = self._by_id.get(request_id)
        if pending is None or pending.future.done():
            return _toast("warning", "该操作已失效")
        if (
            not action.user_id
            or action.user_id != pending.user_id
            or not allows(self._users, action.user_id)
        ):
            return _toast("warning", "仅请求发起人可答复")
        # 话题共享父聊天。缺少聊天 ID 时只接受原问题卡片的精确匹配, 不放宽审批。
        _, pending_chat = split_key(pending.chat_key)
        if pending.sent and action.message_id and action.message_id != pending.sent.message_id:
            return _toast("warning", "该操作不属于当前卡片")
        if action.chat_id:
            if action.chat_id != pending_chat.partition("#")[0]:
                return _toast("warning", "该操作不属于当前聊天")
        elif (
            pending.kind != "question"
            or not pending.sent
            or action.message_id != pending.sent.message_id
        ):
            return _toast("warning", "无法确认该操作所属的聊天")
        if value is None and not pending.allow_skip:
            return _toast("warning", "该请求不能跳过")
        if (
            value is not None
            and pending.choices
            and not any(choice.value == value for choice in pending.choices)
        ):
            return _toast("warning", "未知的选项")
        self._resolve(pending, value, "card")
        result = _toast("info", "已收到")
        result["card"] = {"type": "raw", "data": pending.receipt()}
        return result

    @staticmethod
    def _choice_data(action: LarkCardAction) -> tuple[str, str | None] | None:
        value = action.value
        if not isinstance(value, dict):
            return None
        obj = cast(dict[str, JsonValue], value)
        v4 = obj.get("v4")
        if not isinstance(v4, dict):
            return None
        v4_obj = cast(dict[str, JsonValue], v4)
        if v4_obj.get("id") != "im_choice":
            return None
        raw = v4_obj.get("data")
        if not isinstance(raw, str):
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        parsed_obj = cast(dict[str, JsonValue], parsed)
        request_id = parsed_obj.get("request_id")
        choice = parsed_obj.get("value")
        if not isinstance(request_id, str):
            return None
        if choice is not None and not isinstance(choice, str):
            return None
        return request_id, choice


def _toast(kind: str, content: str) -> dict[str, JsonValue]:
    return {
        "toast": {
            "type": kind,
            "content": content,
        }
    }


__all__ = (
    "ImInteraction",
    "InteractionContext",
    "PromptChoice",
    "PromptTransport",
    "PromptUpdate",
)
