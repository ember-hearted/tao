"""一次派工内的审批请求随宿主退出失效, 不将命令参数写进收件箱。"""

import asyncio
import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ai.message import JsonValue

from .lead import Delivery, LeadStore


@dataclass(frozen=True)
class Review:
    item: Delivery
    tool: str
    args: dict[str, JsonValue]
    answer: asyncio.Future[str | None]
    delegated: bool


_pending: dict[tuple[Path, str], Review] = {}


@contextmanager
def escalate(
    item: Delivery,
    ident: str,
    tool: str,
    args: dict[str, JsonValue],
    answer: asyncio.Future[str | None],
) -> Generator[None]:
    store = LeadStore(item.path.parent)
    key = (store.directory, ident)
    delegated = tool in os.getenv("TAO_LEAD_APPROVAL_TOOLS", "").split(",")
    _pending[key] = Review(item, tool, args, answer, delegated)
    try:
        store.mail(
            item.session_id,
            {
                "to": "@leader",
                "kind": "escalation",
                "priority": "urgent",
                "text": f"任务 {item.key} 等待 {tool} 审批。request_id={ident}。",
            },
            attempt=item.attempt,
        )
        yield
    finally:
        _pending.pop(key, None)


def review(store: LeadStore, actor: str, params: dict[str, JsonValue]) -> dict[str, JsonValue]:
    key = (store.directory, str(params.get("request_id")))
    pending = _pending.get(key)
    if (
        not pending
        or pending.answer.get_loop() != asyncio.get_running_loop()
        or pending.answer.done()
    ):
        raise ValueError("审批已过期或不在当前宿主")
    store.check_review(actor, pending.item)
    decision = params.get("decision", "inspect")
    if decision == "inspect":
        return {
            "tool": pending.tool,
            "task_id": pending.item.key,
            "delegated": pending.delegated,
            "arguments": pending.args if pending.delegated else None,
        }
    if decision == "allow_once" and not pending.delegated:
        raise ValueError("此工具只能由用户批准")
    reason = params.get("reason")
    if (
        decision not in ("deny", "allow_once")
        or not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 500
    ):
        raise ValueError("请给出决定和简短理由")
    pending.answer.set_result("allow_once" if decision == "allow_once" else "deny:" + reason)
    return {"decision": decision, "reason": reason}
