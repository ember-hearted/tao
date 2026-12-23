"""工具执行前的授权策略, 与外壳和扩展钩子无关."""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args

from ai.message import JsonValue
from ai.path import PathContext
from ai.tool import ToolCategory

from .rules import DEFAULT_RULES, RuleCall, RulePipeline

ApprovalMode = Literal["read-only", "ask", "allow", "bypass"]
APPROVAL_MODES: tuple[ApprovalMode, ...] = get_args(ApprovalMode)
type ToolApproval = Literal["allow", "ask", "deny"]
type ConfirmTool = Callable[[str, dict[str, JsonValue]], bool | Awaitable[bool]]

# 命令文本点名受保护配置、进程环境或密钥变量时, 在 allow 下仍要确认; bypass 跳过.
_INTERNAL = re.compile(
    r"(?:\.tao(?:[/\\]|$)|TAO_MODELS_FILE|/proc/|DSH_CREDENTIALS|\.credentials\.yaml|"
    r"API[_-]KEY|ACCESS[_-]?TOKEN)",
    re.I,
)


def _command_policy(command: JsonValue, policy: ToolApproval) -> ToolApproval:
    if not isinstance(command, str):
        return "deny"
    if policy == "allow" and _INTERNAL.search(command):
        return "ask"
    return policy


@dataclass(frozen=True, slots=True, kw_only=True)
class Permissions:
    mode: ApprovalMode = "ask"
    approvals: Mapping[str, ToolApproval] = field(default_factory=dict[str, ToolApproval])
    confirm: ConfirmTool | None = None
    rules: RulePipeline = field(default_factory=lambda: DEFAULT_RULES)

    def __post_init__(self) -> None:
        if self.mode not in APPROVAL_MODES:
            raise ValueError(f"未知的审批模式: {self.mode}")

    def denial(self, category: ToolCategory) -> str | None:
        if category != "read" and self.mode not in {"allow", "bypass"}:
            return "写操作未被授权" if category == "write" else "执行命令未被授权"
        return None

    def policy_for(self, name: str, args: dict[str, JsonValue] | None = None) -> ToolApproval:
        named = self.approvals.get(name)
        if named == "deny":
            return "deny"
        if self.mode == "bypass":
            return "allow"
        policy = named if named is not None else ("ask" if self.mode == "ask" else "allow")
        if name == "bash" and args is not None:
            return _command_policy(args.get("command"), policy)
        return policy

    async def authorize(
        self,
        category: ToolCategory,
        name: str,
        args: dict[str, JsonValue],
        path: PathContext | None = None,
    ) -> str | None:
        if self.mode == "read-only" and category != "read":
            return self.denial(category)
        policy = self.policy_for(name, args)
        if policy == "deny":
            return f"领域声明禁止调用工具 {name}"
        if path is not None:
            decision, reason = self.rules.decide(
                RuleCall(category=category, name=name, args=args, path=path, mode=self.mode)
            )
            if decision == "deny":
                return reason
        if policy == "allow":
            return None
        if self.confirm is None:
            return f"工具 {name} 需要人工审批, 但当前外壳没有确认通道"
        outcome = self.confirm(name, args)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        return None if outcome is True else f"用户拒绝对 {name} 的执行"
