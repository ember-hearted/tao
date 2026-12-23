"""插件层。

每个插件是一个工厂, 返回与循环 transform_context 同形状的钩子:
输入消息列表与中止句柄, 返回新消息列表。插件不修改入参, 只产出新对象。
"""

from .prune_tool_results import prune_tool_results

__all__ = ("prune_tool_results",)
