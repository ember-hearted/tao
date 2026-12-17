"""Agent 层: 异步循环、权限策略与精简 Agent.

依赖 ai, 不依赖 runtime 与 coding.
"""

from .agent import Agent, ManualAbort
from .loop import _Unset as Unset

__all__: tuple[str, ...] = ("Agent", "ManualAbort", "Unset")
