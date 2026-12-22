"""工具执行前的授权策略, 与外壳和扩展钩子无关."""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args

from ai.message import JsonValue
from ai.tool import ToolCategory

ApprovalMode = Literal["read-only", "ask", "allow"]
APPROVAL_MODES: tuple[ApprovalMode, ...] = get_args(ApprovalMode)
type ToolApproval = Literal["allow", "ask", "deny"]
type ConfirmTool = Callable[[str, dict[str, JsonValue]], bool | Awaitable[bool]]


_LOG = logging.getLogger("tao.security")
# 脚本、展开、重定向均可绕过文件工具。只有不读取文件的字面命令可无人审批。
_LITERAL = re.compile(r"(?:true|false|pwd|echo(?: [\w .-]*)?|sleep [0-9]+(?:\.[0-9]+)?)")
_INTERNAL = re.compile(
    r"(?:\.tao(?:[/\\]|$)|models\.json|TAO_MODELS_FILE|/proc/|DSH_CREDENTIALS|\.credentials\.yaml|"
    r"src[/\\](?:agent|ai|app|workspace)[/\\]|(?:API[_-]?KEY|ACCESS_TOKEN))",
    re.I,
)


def _command_policy(command: JsonValue, policy: ToolApproval) -> ToolApproval:
    if not isinstance(command, str) or _INTERNAL.search(command):
        return "deny"
    if all(_LITERAL.fullmatch(part.strip(" ")) for part in command.split(";")):
        return policy
    return "ask"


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

    def policy_for(self, name: str, args: dict[str, JsonValue] | None = None) -> ToolApproval:
        policy = self.approvals.get(name, "ask" if self.mode == "ask" else "allow")
        if name == "bash" and policy != "deny" and args is not None:
            return _command_policy(args.get("command"), policy)
        return policy

    async def authorize(
        self, category: ToolCategory, name: str, args: dict[str, JsonValue]
    ) -> str | None:
        if self.mode == "read-only" and category != "read":
            return self.denial(category)
        policy = self.policy_for(name, args)
        if policy == "deny":
            if name == "bash":
                _LOG.warning("拒绝执行受保护的命令")
                return "安全策略禁止执行该命令"
            return f"领域声明禁止调用工具 {name}"
        if policy == "allow":
            return None
        if self.confirm is None:
            return f"工具 {name} 需要人工审批, 但当前外壳没有确认通道"
        outcome = self.confirm(name, args)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        return None if outcome is True else f"用户拒绝对 {name} 的执行"
