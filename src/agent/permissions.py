"""工具执行前的授权策略, 与外壳和扩展钩子无关."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args

from ai.message import JsonValue
from ai.tool import ToolCategory

ApprovalMode = Literal["read-only", "ask", "allow"]
APPROVAL_MODES: tuple[ApprovalMode, ...] = get_args(ApprovalMode)
type ToolApproval = Literal["allow", "ask", "deny"]
type ConfirmTool = Callable[[str, dict[str, JsonValue]], bool | Awaitable[bool]]


@dataclass(frozen=True, slots=True, kw_only=True)
class Permissions:
    mode: ApprovalMode = "ask"
    approvals: Mapping[str, ToolApproval] = field(default_factory=dict[str, ToolApproval])
    confirm: ConfirmTool | None = None

    def __post_init__(self) -> None:
        if self.mode not in APPROVAL_MODES:
            raise ValueError(f"未知的审批模式: {self.mode}")

    def denial(self, category: ToolCategory) -> str | None:
        if category != "read" and self.mode != "allow":
            return "写操作未被授权" if category == "write" else "执行命令未被授权"
        return None

    def policy_for(self, name: str) -> ToolApproval:
        return self.approvals.get(name, "ask" if self.mode == "ask" else "allow")

    async def authorize(
        self, category: ToolCategory, name: str, args: dict[str, JsonValue]
    ) -> str | None:
        if self.mode == "read-only" and category != "read":
            return self.denial(category)
        policy = self.policy_for(name)
        if policy == "deny":
            return f"领域声明禁止调用工具 {name}"
        if policy == "allow":
            return None
        if self.confirm is None:
            return f"工具 {name} 需要人工审批, 但当前外壳没有确认通道"
        outcome = self.confirm(name, args)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        return None if outcome is True else f"用户拒绝对 {name} 的执行"
