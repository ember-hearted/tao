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

from .review import ReviewResult
from .rules import DEFAULT_RULES, RuleCall, RulePipeline

ApprovalMode = Literal[
    "read-only",
    "workspace-write",
    "bypass",
    "auto-review",
    "ask",
    "allow",
]
PRIMARY_MODES: tuple[ApprovalMode, ...] = (
    "read-only",
    "workspace-write",
    "bypass",
    "auto-review",
)
APPROVAL_MODES: tuple[ApprovalMode, ...] = get_args(ApprovalMode)
_LEGACY_APPROVALS: dict[str, ApprovalMode] = {
    "full-access": "bypass",
    "danger-full-access": "bypass",
}


def normalize_approval(value: object) -> ApprovalMode | None:
    """旧值 full-access 与 danger-full-access 并入 bypass; 未知值返回 None."""
    if value in APPROVAL_MODES:
        return value
    if isinstance(value, str):
        return _LEGACY_APPROVALS.get(value)
    return None


type ToolApproval = Literal["allow", "ask", "deny"]
type ConfirmTool = Callable[[str, dict[str, JsonValue]], bool | Awaitable[bool]]
type ReviewCall = Callable[[], Awaitable[ReviewResult | bool]]


class ConfirmationUnavailable(RuntimeError):
    """外壳当前没有人工确认通道。"""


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
        if category != "read" and self.mode in {"ask", "read-only"}:
            return "写操作未被授权" if category == "write" else "执行命令未被授权"
        return None

    def policy_for(self, name: str, args: dict[str, JsonValue] | None = None) -> ToolApproval:
        named = self.approvals.get(name)
        if named == "deny":
            return "deny"
        if self.mode == "bypass":
            return "allow"
        # 静态查询不能代替带路径或模型审查的实际授权。
        if self.mode in {"workspace-write", "auto-review"}:
            return "ask"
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
        *,
        review: ReviewCall | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> str | None:
        if self.mode == "read-only" and category != "read":
            return self.denial(category)
        policy = self.policy_for(name, args)
        if policy == "deny":
            return f"领域声明禁止调用工具 {name}"
        reason = None
        if path is not None:
            decision, reason = self.rules.decide(
                RuleCall(category=category, name=name, args=args, path=path, mode=self.mode)
            )
            if decision == "deny":
                return reason or "规则拒绝了这次调用"
            if decision == "ask":
                policy = "ask"
            elif self.mode == "workspace-write":
                policy = "allow"
        if self.mode == "workspace-write" and path is None:
            if category == "read":
                return None
            return "工作区放行需要工作区路径才能确认操作范围"
        if self.mode == "auto-review":
            if review is None:
                return f"AUTO_REVIEW_DENIED: 未配置自动审批; 拒绝执行 {name}"
            try:
                verdict: ReviewResult | bool = await review()
            except Exception:
                return f"AUTO_REVIEW_DENIED: 自动审批异常; 拒绝执行 {name}"
            if verdict is True:
                return None
            if verdict is False:
                return f"AUTO_REVIEW_DENIED: 自动审批拒绝; 拒绝执行 {name}"
            if not isinstance(verdict, ReviewResult):
                return f"AUTO_REVIEW_DENIED: 自动审批输出无效; 拒绝执行 {name}"
            if verdict.failed:
                detail = verdict.reason or "自动审批失败"
                return f"AUTO_REVIEW_DENIED: {detail}; 拒绝执行 {name}"
            if verdict.decision == "allow" and verdict.risk in {"low", "medium"}:
                return None
            if verdict.risk == "high" and verdict.decision == "deny":
                reason = verdict.reason or "高危操作需要人工审批"
                policy = "ask"
            else:
                detail = verdict.reason or "自动审批拒绝"
                return f"AUTO_REVIEW_DENIED: {detail}; 拒绝执行 {name}"
        if policy == "allow":
            return None
        if cancelled is not None and cancelled():
            return "操作已中止"
        if self.confirm is not None:
            try:
                outcome = self.confirm(name, args)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except ConfirmationUnavailable:
                if self.mode != "auto-review":
                    raise
            else:
                return None if outcome is True else f"用户拒绝对 {name} 的执行"
        if self.mode == "auto-review":
            detail = reason or "需要人工审批"
            return f"AUTO_REVIEW_DENIED: {detail}, 当前外壳没有确认通道, 拒绝执行 {name}"
        detail = f" ({reason})" if reason else ""
        return f"工具 {name} 需要人工审批, 但当前外壳没有确认通道{detail}"
