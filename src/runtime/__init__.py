"""Runtime 层: 会话, 提示, 压缩, 扩展, 技能, MCP, 上下文插件与多代理工具.

依赖 ai 与 agent, 不依赖 coding. 具体产品皮 (coding agent, knowledge agent)
坐在本层上, 本层不绑定任何领域. MCP 适配, 上下文插件与多代理/任务板工具
都是与产品无关的通用能力, 归本层.
"""

from agent.agent import ManualAbort

from .runtime import Runtime

__all__ = ("ManualAbort", "Runtime")
