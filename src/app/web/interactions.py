"""Web 前台一轮的待答请求。只在 WebApp 的事件循环上访问。"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass

from agent.ask_user import Question
from agent.lead import dispatch
from agent.lead_review import escalate
from agent.permissions import ConfirmationUnavailable
from ai.message import JsonValue


@dataclass(frozen=True, slots=True)
class Approval:
    tool: str
    arguments: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class Pending:
    id: str
    request: Question | Approval
    answer: asyncio.Future[str | None]

    def payload(self) -> dict[str, JsonValue]:
        req = self.request
        if isinstance(req, Question):
            return {
                "request_id": self.id,
                "kind": "question",
                "question": req.text,
                "options": list(req.options),
                "recommended": req.recommended,
            }
        return {
            "request_id": self.id,
            "kind": "approval",
            "tool": req.tool,
            "arguments": req.arguments,
        }

    def resolve(self, payload: dict[str, JsonValue]) -> None:
        action = payload.get("action")
        extra = payload.keys() - {"session_id", "request_id", "action"}
        if isinstance(self.request, Approval):
            if extra or action not in ("allow_once", "deny"):
                raise ValueError("审批只能选择仅本次允许或拒绝")
            self.answer.set_result("allow_once" if action == "allow_once" else None)
        elif action == "skip" and not extra:
            self.answer.set_result(None)
        else:
            text = payload.get("answer")
            if (
                action != "answer"
                or extra != {"answer"}
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise ValueError("请输入回答或跳过问题")
            self.answer.set_result(text.strip())


class WebInteraction:
    def __init__(self) -> None:
        self.enabled = False
        self.pending: Pending | None = None

    async def _wait(self, request: Question | Approval) -> str | None:
        item = dispatch.get()
        worker = item and not item.report and isinstance(request, Approval)
        if not self.enabled and not worker:
            raise ConfirmationUnavailable("当前外壳没有确认通道")
        if self.pending is not None:
            raise RuntimeError("已有等待回答的请求")
        pending = Pending(
            secrets.token_urlsafe(24), request, asyncio.get_running_loop().create_future()
        )
        self.pending = pending
        try:
            if worker and item and isinstance(request, Approval):
                with escalate(item, pending.id, request.tool, request.arguments, pending.answer):
                    answer = await pending.answer
                    if answer and answer.startswith("deny:"):
                        raise ConfirmationUnavailable("领队拒绝: " + answer[5:])
                    return answer
            return await pending.answer
        finally:
            self.pending = None

    async def ask_user(self, question: Question) -> str | None:
        return await self._wait(question)

    async def confirm(self, name: str, args: dict[str, JsonValue]) -> bool:
        try:
            async with asyncio.timeout(300):
                return await self._wait(Approval(name, args)) == "allow_once"
        except TimeoutError as error:
            raise TimeoutError("审批等待超时, 未执行") from error

    def stop(self) -> None:
        self.enabled = False
        if self.pending is not None and not self.pending.answer.done():
            self.pending.answer.set_result(None)
