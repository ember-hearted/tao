"""插件层。

每个插件是一个工厂, 返回与循环 transform_context 同形状的钩子:
输入消息列表与中止句柄, 返回新消息列表。插件不修改入参, 只产出新对象。

图片缩放与卸载不再是插件: 缩放按模型配置收在 `ai/images.py`, 由适配器在拼请求体
时调用; 卸载没有接进 Runtime, 已删除。
"""

from .prune_tool_results import prune_tool_results

__all__ = ("prune_tool_results",)
