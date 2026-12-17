"""Agent 包: 通用 agent 的核心运行时.

只依赖 ai, 不依赖 workspace 与 app. 循环、权限与精简 Agent 在 loop.py、
permissions.py、agent.py, 不碰磁盘; 会话、投影、提示、压缩、扩展、技能、
多代理、任务板、定时任务与 IM 在同包的其余模块. 产品门面是 GeneralAgent.
"""

from .agent import Agent, ManualAbort
from .loop import _Unset as Unset

__all__: tuple[str, ...] = ("Agent", "ManualAbort", "Unset")
