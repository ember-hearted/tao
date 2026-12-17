"""工具权限. 读永远允许, 写与执行按审批模式放行或拒绝.

判定发生在循环执行工具之前, 不靠工具自觉. 拒绝时返回错误结果,
由循环照常回灌给模型, 所以模型能读到"为什么没做".

三种模式见 ApprovalMode: read-only 直接拒绝, ask 与 allow 都放行到外壳,
区别只在写与执行前要不要人工确认, 那层由外壳的 before_tool_call 钩子负责.
库内缺省 read-only, 直接用 Agent 或 Runtime 拼的调用方不会无意间拿到写权限.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

from ai.tool import ToolCategory

# 写与执行的审批方式.
# - read-only: 一律拒绝, 工具组装也不注册写与执行工具;
# - ask: 放行, 由外壳在执行前问 [y/N];
# - allow: 放行, 外壳不问 (yolo).
ApprovalMode = Literal["read-only", "ask", "allow"]

APPROVAL_MODES: tuple[ApprovalMode, ...] = get_args(ApprovalMode)

_DENIALS: dict[ToolCategory, str] = {
    "write": "写操作未被授权",
    "exec": "执行命令未被授权",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Permissions:
    """一次 run 的权限策略. 默认只允许读."""

    mode: ApprovalMode = "read-only"

    def __post_init__(self) -> None:
        if self.mode not in APPROVAL_MODES:
            raise ValueError(f"未知的审批模式: {self.mode}")

    def denial(self, category: ToolCategory) -> str | None:
        """返回拒绝原因, None 表示放行."""
        if category == "read":
            return None
        if self.mode == "read-only":
            return _DENIALS[category]
        return None
